"""HTTP retries and archive metadata scoped to a single command invocation."""

import math
import os
import time
from concurrent.futures import Future
from email.utils import parsedate_to_datetime
from threading import Event, Lock

import httpx

from .models import DataError

HTTP_TIMEOUT = httpx.Timeout(connect=30.0, read=60.0, write=60.0, pool=30.0)
RETRIES = 3
RETRYABLE_STATUS = {429, 502, 503, 504}
TRANSIENT_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


def _retry_after(response):
    value = response.headers.get("Retry-After", "").strip()
    try:
        if value.isascii() and value.isdecimal():
            delay = float(value)
        else:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                return 0.0
            delay = date.timestamp() - time.time()
    except (ValueError, OverflowError, OSError):
        return 0.0
    return max(0.0, delay) if math.isfinite(delay) else 0.0


class RetryPolicy:
    def __init__(self):
        self._deadlines = {}
        self._lock = Lock()
        self._cancelled = Event()

    def cancel(self):
        self._cancelled.set()

    def wait(self, host):
        while not self._cancelled.is_set():
            with self._lock:
                delay = self._deadlines.get(host, 0.0) - time.monotonic()
            if delay <= 0:
                return
            self.pause(delay)
        raise DataError("HTTP retry interrupted")

    def delay(self, attempt, response=None):
        delay = 0.25 * 2 ** attempt
        if response is not None:
            delay = max(delay, _retry_after(response))
            if response.status_code == 429:
                host = response.request.url.host
                with self._lock:
                    deadline = time.monotonic() + delay
                    self._deadlines[host] = max(deadline, self._deadlines.get(host, 0.0))
        return delay

    def pause(self, delay):
        deadline = time.monotonic() + delay
        while (remaining := deadline - time.monotonic()) > 0:
            # Long Retry-After values must fit the platform's wait clock.
            if self._cancelled.wait(min(remaining, 60.0)):
                raise DataError("HTTP retry interrupted")


def _without_api_key(url):
    return url.copy_remove_param("api_key") if "api_key" in url.params else url


def _ncbi_credentials(request):
    # HTTPX carries custom headers across redirects. Scope the key anew at each hop.
    key = os.environ.get("NCBI_API_KEY")
    request.headers.pop("api-key", None)
    request.url = _without_api_key(request.url)
    if key and request.url.scheme == "https":
        if request.url.host == "api.ncbi.nlm.nih.gov" and request.url.path.startswith("/datasets/"):
            request.headers["api-key"] = key
        elif request.url.host == "eutils.ncbi.nlm.nih.gov" and request.url.path.startswith("/entrez/eutils/"):
            request.url = request.url.copy_set_param("api_key", key)


class MetadataClient:
    def __init__(self, *, transport=None, retry=None):
        self._responses = {}
        self._response_lock = Lock()
        self.retry = retry if retry is not None else RetryPolicy()
        self.http = httpx.Client(
            transport=transport,
            follow_redirects=True,
            timeout=HTTP_TIMEOUT,
            event_hooks={"request": [self._prepare_request]},
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._responses.clear()
        self.http.close()

    def get(self, url, params=None):
        return self._request("GET", url, params)

    def get_private(self, url, params=None, *, fresh=False):
        return self._request("GET", url, params, fresh=fresh)

    def head(self, url, params=None):
        return self._request("HEAD", url, params)

    def head_private(self, url, *, fresh=False):
        return self._request("HEAD", url, fresh=fresh)

    def _prepare_request(self, request):
        self.retry.wait(request.url.host)
        _ncbi_credentials(request)

    def _request(self, method, url, params=None, *, fresh=False):
        headers = {"Accept-Encoding": "identity"} if method == "HEAD" else None
        try:
            request = self.http.build_request(method, url, params=params, headers=headers)
        except httpx.InvalidURL:
            raise DataError("Archive metadata request failed: invalid URL") from None
        if fresh:
            return self._send(request).raise_for_status()

        key = (method, str(_without_api_key(request.url)))
        pending = Future()
        with self._response_lock:
            shared = self._responses.setdefault(key, pending)
        if shared is not pending:
            return shared.result().raise_for_status()

        retain = False
        try:
            response = self._send(request)
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        else:
            retain = response.is_success or response.status_code in (404, 410)
            pending.set_result(response)
        finally:
            if not retain:
                with self._response_lock:
                    del self._responses[key]
        return response.raise_for_status()

    def _send(self, request):
        # Metadata requests can redirect through signed paths as well as queries.
        diagnostic_url = httpx.URL(scheme=request.url.scheme, host=request.url.host, port=request.url.port)
        for attempt in range(RETRIES + 1):
            try:
                response = self.http.send(request, stream=True)
                try:
                    if response.status_code in RETRYABLE_STATUS:
                        delay = self.retry.delay(attempt, response)
                    elif response.is_success:
                        response.read()
                finally:
                    response.close()
            except TRANSIENT_ERRORS:
                if attempt == RETRIES:
                    break
                delay = self.retry.delay(attempt)
            except (httpx.RequestError, httpx.InvalidURL):
                break
            else:
                if response.status_code not in RETRYABLE_STATUS or attempt == RETRIES:
                    # Catalogue readers resolve relative member URLs against the final URL.
                    location = _without_api_key(response.url) if response.is_success else diagnostic_url
                    if not response.is_success:
                        response.headers.pop("Location", None)
                    response.request = httpx.Request(request.method, location)
                    return response
            self.retry.pause(delay)

        raise DataError(f"Archive metadata request failed: {request.method} {diagnostic_url}") from None
