"""Bounded HTTP and FTP readers with a checked network location at every hop."""

from __future__ import annotations

import ftplib
import hashlib
import http.client
import re
import socket
import ssl
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.sources import TransportLocation
from mona.core.canonical import ValidationError
from mona.core.models import source_url
from mona.transport import (
    RETRYABLE_STATUS,
    RetryPolicy,
    UnsafeDestination,
    connect_http,
    explicit_local_origin,
    resolve_addresses,
)

_REDIRECTS = {301, 302, 303, 307, 308}
_STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"')
_RANGE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)")


class _TransportError(OperationError):
    def __init__(
        self, code: ErrorCode, message: str, *, retryable: bool = False, delay: float | None = None,
    ) -> None:
        self.delay = delay
        super().__init__(Diagnostic(code, message, retryable=retryable))


def _interrupted() -> _TransportError:
    return _TransportError(ErrorCode.TRANSFER_INTERRUPTED, "Download connection ended early", retryable=True)


def _changed() -> _TransportError:
    return _TransportError(
        ErrorCode.TRANSFER_REPRESENTATION_CHANGED, "Download representation changed", retryable=True,
    )


def _unsafe() -> _TransportError:
    return _TransportError(ErrorCode.SOURCE_UNAVAILABLE, "Download destination is invalid or disallowed")


def _checked_addresses(url: httpx.URL, local_origin: httpx.URL | None) -> tuple[str, ...]:
    try:
        return resolve_addresses(url, local_origin=local_origin)
    except UnsafeDestination:
        raise _unsafe() from None
    except OSError:
        raise _interrupted() from None


def _bad_length() -> _TransportError:
    return _TransportError(ErrorCode.CONTENT_MISMATCH, "Download length does not match the expected representation")


def strong_etag(value: str | None) -> str | None:
    return value if value is not None and _STRONG_ETAG.fullmatch(value) else None


@dataclass(frozen=True, slots=True)
class Representation:
    url_sha256: str
    etag: str = field(repr=False)
    size: int | None

    def matches_url(self, url: httpx.URL) -> bool:
        return self.url_sha256 == _url_identity(url)


def _url_identity(url: httpx.URL) -> str:
    return hashlib.sha256(str(url).encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class Body:
    read: Callable[[int], bytes]
    offset: int
    length: int | None
    representation: Representation | None


def _url(value: str, *, public_only: bool, redirect: bool = False) -> httpx.URL:
    try:
        address = urlsplit(value)
        if (
            address.scheme not in ({"http", "https"} if redirect else {"http", "https", "ftp"})
            or not address.hostname
            or "@" in address.netloc
            or address.port == 0
            or "#" in value
            or "\\" in value
            or "%" in address.hostname
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
            or any(ord(c) < 32 or ord(c) == 127 for c in unquote(value, errors="strict"))
        ):
            raise _unsafe()
        if public_only:
            source_url(value)
        url = httpx.URL(value)
        if not url.host or len(url.raw_host) > 253:
            raise _unsafe()
        return url
    except (ValueError, UnicodeError, httpx.InvalidURL, ValidationError):
        raise _unsafe() from None


def _http_read(response: http.client.HTTPResponse, size: int) -> bytes:
    try:
        return response.read1(size)
    except (OSError, http.client.HTTPException, ValueError):
        raise _interrupted() from None


def _length(response: http.client.HTTPResponse) -> int | None:
    lengths = response.headers.get_all("Content-Length", ())
    encodings = response.headers.get_all("Transfer-Encoding", ())
    if (encodings and (len(encodings) != 1 or encodings[0].strip().lower() != "chunked" or lengths)
            or len(lengths) > 1):
        raise _bad_length()
    if not lengths:
        return None
    try:
        value = lengths[0].strip()
        if re.fullmatch(r"[0-9]+", value) is not None:
            return int(value)
    except ValueError:
        pass
    raise _bad_length()


def _http_body(
    response: http.client.HTTPResponse, url: httpx.URL, *, validator: str | None,
    offset: int, representation: Representation | None, expected_size: int | None,
) -> Body:
    length = _length(response)
    tags = response.headers.get_all("ETag", ())
    tag = strong_etag(tags[0].strip()) if len(tags) == 1 else None
    encoding = response.headers.get_all("Content-Encoding", ())
    if encoding and (len(encoding) != 1 or encoding[0].strip().lower() != "identity"):
        raise _TransportError(ErrorCode.TRANSFER_FAILED, "Download returned an unsupported content encoding")
    if validator is not None and tag != validator:
        raise _changed()
    if response.status == 206:
        ranges = response.headers.get_all("Content-Range", ())
        match = _RANGE.fullmatch(ranges[0]) if len(ranges) == 1 else None
        if not match or representation is None or not offset or tag != representation.etag:
            raise _changed()
        try:
            start, end, total = map(int, match.groups())
        except ValueError:
            raise _changed() from None
        if (start != offset or not start <= end < total
                or (length is not None and length != end - start + 1)
                or representation.size not in {None, total} or expected_size not in {None, total}):
            raise _changed()
        return Body(lambda count: _http_read(response, count), offset, end - start + 1,
                    Representation(_url_identity(url), tag, total))

    if response.headers.get_all("Content-Range"):
        raise _changed()
    if expected_size is not None and length not in {None, expected_size}:
        raise _bad_length()
    total = expected_size if length is None else length
    new_representation = Representation(_url_identity(url), tag, total) if tag is not None else None
    return Body(lambda count: _http_read(response, count), 0, total, new_representation)


@contextmanager
def _open_http(
    url: httpx.URL, *, offset: int, representation: Representation | None, validator: str | None,
    expected_size: int | None, public_only: bool, timeout: httpx.Timeout, retry: RetryPolicy, attempt: int,
    http_connection: Callable,
) -> Iterator[Body]:
    local_origin = url if not public_only and explicit_local_origin(url) else None
    for hop in range(11):
        retry.wait(url.host)
        try:
            connection = http_connection(url, timeout, public_only=public_only, local_origin=local_origin)
        except UnsafeDestination:
            raise _unsafe() from None
        except OSError:
            raise _interrupted() from None
        try:
            headers = {"Accept-Encoding": "identity", "User-Agent": "mona"}
            can_resume = bool(offset and representation is not None and representation.matches_url(url))
            if can_resume:
                headers.update(Range=f"bytes={offset}-", **{"If-Range": representation.etag})
            try:
                connection.request("GET", url.raw_path.decode("ascii"), headers=headers)
                response = connection.read_response()
            except ssl.SSLCertVerificationError:
                raise _unsafe() from None
            except (OSError, http.client.HTTPException, UnicodeError, ValueError):
                raise _interrupted() from None
            with response:
                status = response.status
                if status in _REDIRECTS:
                    locations = response.headers.get_all("Location", ())
                    if len(locations) != 1 or not locations[0] or hop == 10:
                        raise _unsafe()
                    # urljoin can discard control characters before validating.
                    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in locations[0]):
                        raise _unsafe()
                    try:
                        destination = _url(urljoin(str(url), locations[0]),
                                           public_only=public_only and url.scheme != "https", redirect=True)
                    except ValueError:
                        raise _unsafe() from None
                    if url.scheme == "https" and destination.scheme != "https":
                        raise _unsafe()
                    # A public HTTPS endpoint can issue a signed temporary URL.
                    # Each hop uses a new connection and freshly generated headers.
                    url = destination
                    continue
                if status in RETRYABLE_STATUS or status in {408, 500}:
                    retry_response = httpx.Response(status, headers={"Retry-After": response.getheader("Retry-After", "")},
                                                    request=httpx.Request("GET", url))
                    raise _TransportError(ErrorCode.TRANSFER_INTERRUPTED, "Download server is temporarily unavailable",
                                          retryable=True, delay=retry.delay(attempt, retry_response))
                if status == 416 and can_resume:
                    raise _changed()
                if status not in {200, 206}:
                    raise _TransportError(ErrorCode.SOURCE_UNAVAILABLE, f"Download server returned HTTP {status}")
                yield _http_body(response, url, validator=validator, offset=offset if can_resume else 0,
                                 representation=representation, expected_size=expected_size)
                return
        finally:
            connection.close()


def _ftp_path(url: httpx.URL) -> str:
    path = unquote(url.raw_path.partition(b"?")[0].decode("ascii"), errors="strict")
    if not path or path.endswith("/") or url.query or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise _unsafe()
    return path


def _ftp_read(connection: socket.socket, size: int) -> bytes:
    try:
        return connection.recv(size)
    except OSError:
        raise _interrupted() from None


@contextmanager
def _open_ftp(url: httpx.URL, *, expected_size: int | None, public_only: bool,
              timeout: httpx.Timeout) -> Iterator[Body]:
    path = _ftp_path(url)
    origin = url if not public_only and explicit_local_origin(url) else None
    addresses = _checked_addresses(url, origin)
    connection = ftplib.FTP(timeout=timeout.connect)
    connection.set_debuglevel(0)
    try:
        for address in addresses:
            try:
                connection.connect(address, url.port or 21)
                break
            except OSError:
                connection.close()
        else:
            raise _interrupted()
        if connection.sock is not None:
            connection.sock.settimeout(timeout.read)
        connection.login()
        connection.voidcmd("TYPE I")
        try:
            length = connection.size(path)
        except ftplib.error_perm:
            length = None
        if length is not None and (length < 0 or expected_size not in {None, length}):
            raise _bad_length()
        # In passive mode ftplib uses the control peer's address and ignores
        # untrusted IPv4 addresses in PASV responses.
        connection.trust_server_pasv_ipv4_address = False
        with ExitStack() as data:
            body = None

            def read(size: int) -> bytes:
                nonlocal body
                # Reserve the body budget before asking the server to send it.
                if body is None:
                    body = data.enter_context(connection.transfercmd(f"RETR {path}"))
                    body.settimeout(timeout.read)
                return _ftp_read(body, size)

            yield Body(read, 0, expected_size if length is None else length, None)
        if body is not None:
            connection.voidresp()
    except ftplib.error_perm:
        raise _TransportError(ErrorCode.SOURCE_UNAVAILABLE, "FTP server rejected the download") from None
    except (OSError, EOFError, ValueError, ftplib.Error):
        raise _interrupted() from None
    finally:
        connection.close()


@contextmanager
def open_body(
    location: TransportLocation, *, offset: int, representation: Representation | None,
    expected_size: int | None, public_only: bool, timeout: httpx.Timeout, retry: RetryPolicy, attempt: int,
    http_connection: Callable = connect_http,
) -> Iterator[Body]:
    if public_only and not location.anonymous:
        raise _unsafe()
    url = _url(location.url, public_only=public_only)
    if url.scheme == "ftp":
        with _open_ftp(url, expected_size=expected_size, public_only=public_only, timeout=timeout) as body:
            yield body
    else:
        with _open_http(url, offset=offset, representation=representation,
                        validator=strong_etag(location.representation_validator), expected_size=expected_size,
                        public_only=public_only, timeout=timeout, retry=retry, attempt=attempt,
                        http_connection=http_connection) as body:
            yield body
