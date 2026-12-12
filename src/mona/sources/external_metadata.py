"""Metadata evidence for whole, identity-encoded HTTP representations."""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

import httpx

from mona.core.canonical import MAX_SAFE_INTEGER
from mona.core.models import CHECKSUM_LENGTHS

_STRONG_ETAG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"')
_DIGEST_NAMES = {"md5": "md5", "sha": "sha1", "sha-1": "sha1", "sha-256": "sha256", "sha-512": "sha512"}


@dataclass(frozen=True, slots=True)
class HttpMetadata:
    size: int | None = None
    checksums: tuple[tuple[str, str], ...] = ()
    validator: str | None = None


def _digest_field(value: str, *, structured: bool) -> dict[str, set[str]]:
    values: dict[str, set[str]] = {}
    for item in value.split(","):
        name, equals, wire = item.strip().partition("=")
        algorithm = _DIGEST_NAMES.get(name.strip().lower())
        if not equals or algorithm is None:
            continue
        if structured:
            match = re.fullmatch(r":([A-Za-z0-9+/]+={0,2}):(?:;.*)?", wire.strip())
            if match is None:
                continue
            wire = match[1]
        try:
            checksum = base64.b64decode(wire.strip(), validate=True).hex()
        except (ValueError, binascii.Error):
            continue
        if len(checksum) == CHECKSUM_LENGTHS[algorithm]:
            values.setdefault(algorithm, set()).add(checksum)
    return values


def read_head(response: httpx.Response) -> HttpMetadata:
    """Extract evidence for the bytes requested with Accept-Encoding: identity."""
    if (
        response.status_code != 200
        or "Content-Range" in response.headers
        or response.headers.get("Content-Encoding", "identity").strip().lower() != "identity"
    ):
        return HttpMetadata()
    length = response.headers.get("Content-Length", "").strip()
    # Repeated equal lengths are permitted by HTTP. Conflicting values remain unknown.
    lengths = {part.strip() for part in length.split(",")}
    size = None
    if len(lengths) == 1 and "Transfer-Encoding" not in response.headers:
        value = next(iter(lengths)).lstrip("0") or ("0" if length else "")
        if len(value) <= 16 and re.fullmatch(r"[0-9]+", value) and int(value) <= MAX_SAFE_INTEGER:
            size = int(value)
    digests = _digest_field(response.headers.get("Repr-Digest", ""), structured=True)
    for algorithm, values in _digest_field(response.headers.get("Digest", ""), structured=False).items():
        digests.setdefault(algorithm, set()).update(values)
    # HEAD Content-Digest can describe the empty response content.
    checksums = tuple(sorted((name, next(iter(values))) for name, values in digests.items() if len(values) == 1))
    etag = response.headers.get("ETag", "").strip()
    return HttpMetadata(size, checksums, etag if _STRONG_ETAG.fullmatch(etag) else None)
