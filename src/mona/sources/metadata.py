"""Anonymous, fresh HTTP requests for archive metadata."""

from __future__ import annotations

from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import Self
from urllib.parse import unquote, urlsplit

import httpx

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.core.canonical import ValidationError
from mona.core.models import source_url
from mona.transport import (
    HTTP_TIMEOUT,
    RETRIES,
    RETRYABLE_STATUS,
    TRANSIENT_ERRORS,
    AnonymousHTTPTransport,
    RetryPolicy,
)


def valid_transport_url(url: str) -> bool:
    """Check locator syntax and public host eligibility, allowing runtime signatures."""
    if not isinstance(url, str) or "\\" in url or "#" in url or any(c.isspace() for c in url):
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in unquote(url)):
        return False
    try:
        parsed = urlsplit(url)
        # The shared host rules apply independently of the short-lived path or query.
        source_url(f"{parsed.scheme}://{parsed.netloc}")
    except (ValueError, UnicodeError):
        return False
    return True


class _MetadataOperation:
    """Share each metadata response and in-flight request inside one plan."""

    def __init__(self):
        self._lock = Lock()
        self._requests: dict[tuple[str, str], Future[httpx.Response]] = {}

    def request(self, key, fetch):
        with self._lock:
            pending = self._requests.get(key)
            if pending is None:
                self._requests[key] = future = Future()
        if pending is not None:
            return pending.result()
        try:
            result = fetch()
        except BaseException as exc:
            future.set_exception(exc)
            if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in {404, 410}:
                with self._lock:
                    self._requests.pop(key)
            raise
        future.set_result(result)
        return result


class MetadataClient:
    """An anonymous client for public metadata with no catalogue response cache.

    Use GET only for metadata and use HEAD for distribution files. The shared
    Transfer port owns body downloads and must enforce its own connection and
    redirect policy. An explicitly injected HTTPX transport can exercise these
    operations with recorded responses or an isolated local server.
    """

    def __init__(
        self, *, transport: httpx.BaseTransport | None = None, retry: RetryPolicy | None = None,
        public_only: bool = False,
    ) -> None:
        self.retry = retry if retry is not None else RetryPolicy()
        self.public_only = public_only
        self._operation: ContextVar[_MetadataOperation | None] = ContextVar(
            "metadata_operation", default=None,
        )
        self._http = httpx.Client(
            transport=transport if transport is not None else AnonymousHTTPTransport(),
            timeout=HTTP_TIMEOUT,
            trust_env=False,
            follow_redirects=True,
            event_hooks={"request": [self._prepare_request]},
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def get(self, url, params=None) -> httpx.Response:
        return self._request("GET", url, params=params)

    def head(self, url, params=None) -> httpx.Response:
        return self._request("HEAD", url, params=params)

    def get_private(self, url, params=None, *, fresh=False) -> httpx.Response:
        """Support the existing archive parsers' metadata client interface."""
        return self.get(url, params=params)

    def head_private(self, url, *, fresh=False) -> httpx.Response:
        return self.head(url)

    @contextmanager
    def operation(self):
        """Read a fresh, consistent set of metadata for one planning operation."""
        token = self._operation.set(_MetadataOperation())
        try:
            yield
        finally:
            self._operation.reset(token)

    def _prepare_request(self, request: httpx.Request) -> None:
        if request.url.scheme not in {"https", "http"} or not valid_transport_url(str(request.url)):
            raise OperationError(Diagnostic(
                ErrorCode.PRIVACY_RESTRICTION, "Archive metadata requires a public HTTP endpoint.",
            ))
        if self.public_only:
            try:
                source_url(str(request.url))
            except ValidationError:
                raise OperationError(Diagnostic(
                    ErrorCode.PRIVACY_RESTRICTION, "Independent verification requires an anonymous archive endpoint.",
                )) from None
        for header in ("Authorization", "Proxy-Authorization", "Cookie", "Api-Key"):
            request.headers.pop(header, None)
        self.retry.wait(request.url.host)

    def _request(self, method: str, url, *, params) -> httpx.Response:
        headers = {"Accept-Encoding": "identity"} if method == "HEAD" else None

        def fetch():
            return self._fetch(method, url, params=params, headers=headers)

        operation = self._operation.get()
        if operation is None:
            return fetch()
        try:
            key = method, str(self._http.build_request(method, url, params=params).url)
        except httpx.InvalidURL:
            raise ValidationError("Invalid archive metadata endpoint.") from None
        return operation.request(key, fetch)

    def _fetch(self, method, url, *, params, headers):
        for attempt in range(RETRIES + 1):
            try:
                request = self._http.build_request(method, url, params=params, headers=headers)
                response = self._http.send(request, stream=True)
                retryable = response.status_code in RETRYABLE_STATUS
                try:
                    if retryable:
                        delay = self.retry.delay(attempt, response)
                    if not retryable or attempt == RETRIES:
                        response.raise_for_status()
                        response.read()
                        return response
                finally:
                    response.close()
            except TRANSIENT_ERRORS:
                if attempt == RETRIES:
                    raise
                delay = self.retry.delay(attempt)
            except httpx.InvalidURL:
                raise ValidationError("Invalid archive metadata endpoint.") from None
            self.retry.pause(delay)
        raise AssertionError("Metadata request exceeded retry loop.")
