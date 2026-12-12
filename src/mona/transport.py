"""Checked network connections and retry timing for anonymous requests."""

import http.client
import ipaddress
import math
import socket
import ssl
import time
from email.utils import parsedate_to_datetime
from threading import Event, Lock

import certifi
import httpx

from .contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from .core.canonical import ValidationError
from .core.errors import DataError
from .core.models import source_url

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


class UnsafeDestination(ValueError):
    """The destination violates the public network location rules."""


def _literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _public_ip(address: str) -> None:
    host = f"[{address}]" if ":" in address else address
    try:
        source_url(f"http://{host}/")
    except ValidationError:
        raise UnsafeDestination() from None


def resolve_addresses(url: httpx.URL, *, local_origin: httpx.URL | None = None) -> tuple[str, ...]:
    host = url.raw_host.decode("ascii")
    if local_origin is not None and (url.scheme, host, url.port) == (
        local_origin.scheme, local_origin.raw_host.decode("ascii"), local_origin.port,
    ):
        return ("127.0.0.1" if host == "localhost" else host,)
    if _literal(host) is not None:
        _public_ip(host)
        return (host,)
    try:
        # Apply the same rules as portable Source hostnames before making DNS calls.
        source_url(f"http://{host}/")
        records = socket.getaddrinfo(host, url.port or (443 if url.scheme == "https" else 80),
                                     type=socket.SOCK_STREAM)
    except ValidationError:
        raise UnsafeDestination() from None
    addresses = tuple(dict.fromkeys(record[4][0] for record in records))
    if not addresses:
        raise OSError("HTTP host has no addresses")
    for address in addresses:
        _public_ip(address)
    return addresses


def explicit_local_origin(url: httpx.URL) -> bool:
    host = url.raw_host.decode("ascii")
    address = _literal(host)
    if address is None:
        return host == "localhost"
    return (address.is_private or address.is_loopback) and not (
        address.is_link_local or address.is_unspecified or address.is_multicast
        or (address.is_reserved and not address.is_loopback)
    )


def _anonymous_tls() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=certifi.where())
    return context


class PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self, url: httpx.URL, addresses: tuple[str, ...], timeout: httpx.Timeout, *, tls: ssl.SSLContext | None = None,
    ) -> None:
        self.default_port = 443 if url.scheme == "https" else 80
        super().__init__(url.raw_host.decode("ascii"), url.port or self.default_port, timeout=timeout.connect)
        self.set_debuglevel(0)
        self._addresses = addresses
        self._read_timeout = timeout.read
        self._write_timeout = timeout.write
        self._tls = tls

    def connect(self) -> None:
        for address in self._addresses:
            try:
                # The address was checked above. Connect to the numeric address,
                # and retain the requested hostname for Host, SNI and TLS checks.
                stream = socket.create_connection((address, self.port), self.timeout)
            except OSError:
                continue
            try:
                self.sock = self._tls.wrap_socket(stream, server_hostname=self.host) if self._tls else stream
                self.sock.settimeout(self._write_timeout)
            except OSError:
                stream.close()
                raise
            return
        raise OSError("Cannot connect to a checked network address")

    def read_response(self) -> http.client.HTTPResponse:
        if self.sock is not None:
            self.sock.settimeout(self._read_timeout)
        return self.getresponse()


def connect_http(
    url: httpx.URL, timeout: httpx.Timeout, *, public_only: bool, local_origin: httpx.URL | None = None,
) -> PinnedHTTPConnection:
    """Resolve and pin the connection without consulting proxy settings."""
    if url.scheme not in {"http", "https"}:
        raise UnsafeDestination()
    addresses = resolve_addresses(url, local_origin=local_origin)
    tls_context = _anonymous_tls if public_only else ssl.create_default_context
    tls = tls_context() if url.scheme == "https" else None
    return PinnedHTTPConnection(url, addresses, timeout, tls=tls)


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, connection: PinnedHTTPConnection, response: http.client.HTTPResponse) -> None:
        self.connection = connection
        self.response = response

    def __iter__(self):
        try:
            while chunk := self.response.read(128 * 1024):
                yield chunk
        except (OSError, http.client.HTTPException) as exc:
            raise httpx.ReadError("Public HTTP connection was interrupted") from exc

    def close(self) -> None:
        self.response.close()
        self.connection.close()


class AnonymousHTTPTransport(httpx.BaseTransport):
    """Connect only to validated numeric IPs while keeping the original TLS hostname."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            connection = connect_http(request.url, HTTP_TIMEOUT, public_only=True)
        except OSError as exc:
            raise httpx.ConnectError("Cannot reach public HTTP host") from exc
        except UnsafeDestination:
            raise OperationError(Diagnostic(
                ErrorCode.PRIVACY_RESTRICTION, "A public HTTP endpoint is required.",
            )) from None
        try:
            headers = {key: value for key, value in request.headers.items()
                       if key not in {"authorization", "proxy-authorization", "cookie", "api-key"}}
            connection.request(request.method, request.url.raw_path.decode("ascii"),
                               body=request.content or None, headers=headers)
            response = connection.read_response()
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            raise httpx.ConnectError("Public HTTP communication failed") from exc
        return httpx.Response(response.status, headers=response.getheaders(), stream=_ResponseStream(connection, response))
