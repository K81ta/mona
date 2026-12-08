"""Resolve version-pinned records and their literal file keys from Zenodo."""

import re
from concurrent.futures import Future
from threading import Lock
from urllib.parse import urlsplit

import httpx

from ..models import (
    ZENODO_RECORD,
    DataError,
    SpecError,
    normalize_checksum,
    normalize_source,
)
from . import LocatedSource, _matches_pattern

_RECORDS = "https://zenodo.org/api/records"
_DOI = re.compile(r"10\.5281/zenodo\.([1-9][0-9]*)", re.IGNORECASE)
_RECORD_PATH = re.compile(r"/records?/([1-9][0-9]*)/?")
_COMPLETED = "completed"


class ZenodoError(DataError):
    """A Zenodo error safe to report without exposing transfer URLs."""


class _Unavailable(ZenodoError):
    """The record or its contents are unavailable to public callers."""


def _target_id(target):
    if isinstance(target, str) and not any(char.isspace() or ord(char) < 32 for char in target):
        if ZENODO_RECORD.fullmatch(target):
            return target
        doi = target[4:] if target[:4].casefold() == "doi:" else target
        if match := _DOI.fullmatch(doi):
            return match[1]
        try:
            url = urlsplit(target)
        except ValueError:
            url = None
        if url and url.scheme in ("http", "https") and not (url.query or url.fragment):
            if url.netloc.lower() == "doi.org" and (match := _DOI.fullmatch(url.path[1:])):
                return match[1]
            if url.netloc.lower() == "zenodo.org" and (match := _RECORD_PATH.fullmatch(url.path)):
                return match[1]
    raise SpecError("Zenodo target must be a numeric record ID, a Zenodo DOI or a Zenodo record URL")


def _get(client, record, *, files=False):
    label = f"Zenodo record {record}"
    url = f"{_RECORDS}/{record}"
    if files:
        label += " files"
        url += "/files"
    try:
        payload = client.get(url).json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        error = _Unavailable if status in (401, 403, 404, 410) else ZenodoError
        raise error(f"{label} request failed: HTTP {status}") from None
    except (DataError, httpx.HTTPError, httpx.InvalidURL):
        raise ZenodoError(f"{label} request failed") from None
    except (ValueError, RecursionError):
        raise ZenodoError(f"{label}: invalid JSON response") from None
    if not isinstance(payload, dict):
        raise ZenodoError(f"{label}: expected an object in the response")
    return payload


def _record(client, requested, *, pinned=False):
    data = _get(client, requested)
    identity = data.get("id")
    if type(identity) is int:
        identity = str(identity)
    if not isinstance(identity, str) or not ZENODO_RECORD.fullmatch(identity):
        raise ZenodoError(f"Zenodo record {requested}: response has no valid record ID")
    if pinned and identity != requested:
        raise ZenodoError(f"Zenodo record {requested} resolved to {identity}; declare a version-specific record ID")

    access = data.get("access") or {}
    metadata = data.get("metadata") or {}
    if not isinstance(access, dict) or not isinstance(metadata, dict):
        raise ZenodoError(f"Zenodo record {identity}: invalid access metadata")
    embargo = access.get("embargo") or {}
    if not isinstance(embargo, dict):
        raise ZenodoError(f"Zenodo record {identity}: invalid access metadata")
    if (access.get("record") not in (None, "public") or access.get("files") not in (None, "public")
            or access.get("status") not in (None, "open") or embargo.get("active") is True
            or metadata.get("access_right") not in (None, "open")):
        raise _Unavailable(f"Zenodo record {identity}: files are not publicly accessible")

    doi = data.get("doi") or metadata.get("doi")
    if not doi and isinstance(data.get("pids"), dict):
        pid = data["pids"].get("doi")
        if isinstance(pid, dict):
            doi = pid.get("identifier")
    return identity, doi if isinstance(doi, str) and re.fullmatch(r"10\.[0-9]{4,}/\S+", doi) else None


def _files(client, record, *, diagnostic=None, skip_invalid_keys=False):
    label = f"Zenodo record {record}"
    entries = _get(client, record, files=True).get("entries")
    if not entries:
        raise _Unavailable(f"{label}: no files are available")
    if not isinstance(entries, list):
        raise ZenodoError(f"{label}: invalid file list")
    files = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ZenodoError(f"{label}: invalid file entry")
        member = entry.get("key")
        try:
            normalize_source({"kind": "zenodo", "record": record, "member": member})
        except SpecError:
            if not isinstance(member, str) or (diagnostic is None and not skip_invalid_keys):
                raise ZenodoError(f"{label}: invalid file key") from None
            if diagnostic is not None:
                detail = "" if "://" in member else f" {member!r}"
                diagnostic(f"{label}: ignoring unregistrable file key{detail}")
            continue
        if member in files:
            raise ZenodoError(f"{label}: duplicate file key {member!r}")
        if entry.get("status") != _COMPLETED:
            raise _Unavailable(f"{label}: file {member!r} is incomplete")
        links = entry.get("links")
        url = links.get("content") if isinstance(links, dict) else None
        if not isinstance(url, str) or not url.strip():
            raise _Unavailable(f"{label}: file {member!r} has no content link")
        size = entry.get("size")
        if size is not None and (type(size) is not int or size < 0):
            raise ZenodoError(f"{label}: file {member!r} has an invalid size")
        checksum = entry.get("checksum")
        if checksum is not None:
            try:
                checksum = normalize_checksum(checksum)
            except SpecError:
                raise ZenodoError(f"{label}: file {member!r} has an invalid MD5 checksum") from None
            if not checksum.startswith("md5:"):
                raise ZenodoError(f"{label}: file {member!r} has an invalid MD5 checksum")
        files[member] = LocatedSource(url, size, checksum)
    return files


def _select(spec, client, *, require_matches=False, diagnostic=None):
    record, doi = _record(client, _target_id(spec.get("target")))
    patterns = spec.get("files", ())
    rows = []
    matched = set()
    for member, located in sorted(_files(client, record, diagnostic=diagnostic).items()):
        path = {"relative_path": member, "filename": member.rsplit("/", 1)[-1]}
        matches = {pattern for pattern in patterns if _matches_pattern(path, pattern)}
        matched.update(matches)
        if matches or not patterns:
            rows.append({"record": record, "doi": doi, "file": member, "size_bytes": located.size_bytes,
                         "checksum": located.checksum, "status": _COMPLETED})
    if require_matches and (missing := [pattern for pattern in patterns if pattern not in matched]):
        raise SpecError(f"Zenodo record {record}: no file matches {', '.join(map(repr, missing))}")
    return rows


def search(client, spec, *, diagnostic=None):
    try:
        return _select(spec, client, diagnostic=diagnostic)
    except _Unavailable as exc:
        if diagnostic is None:
            raise
        raise SpecError(str(exc)) from None


def resolve(client, spec):
    try:
        rows = _select(spec, client, require_matches=True)
    except _Unavailable as exc:
        raise SpecError(str(exc)) from None
    return {"files": [{"kind": "zenodo", "record": row["record"], "member": row["file"]} for row in rows]}


class PinnedRecords:
    """Share parsed file inventories for the lifetime of one provider client."""

    def __init__(self, client):
        self._client = client
        self._records = {}
        self._lock = Lock()

    def _load(self, record):
        with self._lock:
            shared = self._records.get(record)
            if shared is not None:
                return shared
            self._records[record] = pending = Future()
        try:
            pinned, _ = _record(self._client, record, pinned=True)
            files = _files(self._client, pinned, skip_invalid_keys=True)
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        pending.set_result(files)
        return pending

    def locate(self, source):
        record = source["record"]
        member = source["member"]
        shared = self._records.get(record)
        if shared is None:
            shared = self._load(record)
        files = shared.result()
        if member not in files:
            raise ZenodoError(f"Zenodo record {record}: file {member!r} is missing")
        return files[member]
