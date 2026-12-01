"""Read explicitly published metadata for a direct URL without fetching its body."""

import base64
import binascii
import re
from urllib.parse import urlsplit

import httpx

from ..models import DataError, normalize_checksum
from . import private_head


_ALGORITHMS = {"sha-256": ("sha256", 32), "sha256": ("sha256", 32), "md5": ("md5", 16)}
_HEAD_UNAVAILABLE = {403, 405, 501}


def _binary_digest(value, length):
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return None
    return raw.hex() if len(raw) == length else None


def _digests(headers):
    for field in ("repr-digest", "digest"):
        for item in headers.get(field, "").split(","):
            algorithm, sep, rest = item.partition("=")
            params = _ALGORITHMS.get(algorithm.strip().lower())
            if not sep or params is None:
                continue
            name, length = params
            value = rest.partition(";")[0].strip()
            if field == "repr-digest":
                if not (value.startswith(":") and value.endswith(":")):
                    continue
                value = value[1:-1]
            digest = _binary_digest(value.strip('"') if field == "digest" else value, length)
            if digest is not None:
                yield name, digest
    if "content-md5" in headers:
        digest = _binary_digest(headers["content-md5"].strip(), 16)
        if digest is not None:
            yield "md5", digest
    for name, length in (("sha256", 64), ("md5", 32)):
        value = headers.get(f"x-checksum-{name}", "").strip()
        if re.fullmatch(rf"[0-9a-fA-F]{{{length}}}", value):
            yield name, value.lower()


def _length(headers):
    if "transfer-encoding" in headers:
        return None
    values = [part.strip() for part in headers.get("content-length", "").split(",")]
    if len(set(values)) == 1 and re.fullmatch(r"[0-9]{1,20}", values[0]):
        return int(values[0])
    return None


def resolve_url(client, name, spec):
    """Return one file with available size and representation digest metadata."""
    url = spec["url"]
    entry = {}
    declared = None
    if "checksum" in spec:
        declared = normalize_checksum(spec["checksum"])
        entry["checksum"] = declared
    result = {"files": [entry]}
    if urlsplit(url).scheme == "ftp":
        return result
    try:
        response = private_head(client, url).raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in _HEAD_UNAVAILABLE:
            return result
        raise DataError(f"{name}: direct URL metadata request failed (HTTP {exc.response.status_code})") from exc
    except httpx.RequestError as exc:
        raise DataError(f"{name}: direct URL metadata request failed") from exc

    headers = response.headers
    if (response.status_code != 200 or "content-range" in headers
            or headers.get("content-encoding", "identity").strip().lower() != "identity"):
        return result
    if (size := _length(headers)) is not None:
        entry["size_bytes"] = size
    # Content-Digest describes the message body, which an HTTP HEAD omits.
    # ETag is a validator, not a content digest.
    digests = {}
    for algorithm, value in _digests(headers):
        published = f"{algorithm}:{value}"
        if declared is not None and declared.startswith(f"{algorithm}:") and declared != published:
            raise DataError(f"{name}: declared checksum {declared} disagrees with the published checksum {published}")
        if digests.setdefault(algorithm, value) != value:
            raise DataError(f"{name}: conflicting published {algorithm} representation digests")
    if declared is None:
        for algorithm in ("sha256", "md5"):
            if algorithm in digests:
                entry["checksum"] = f"{algorithm}:{digests[algorithm]}"
                break
    return result
