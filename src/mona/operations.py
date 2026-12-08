"""Synchronize data and check file or manifest identity for a locked project."""

from contextlib import ExitStack, contextmanager, nullcontext
from threading import Lock

from . import fetcher, models, providers
from .http import MetadataClient, RetryPolicy
from .models import DataError, SpecError
from .project import commit, lock_fingerprint, snapshot

_STATUS_COLUMNS = ("out", "status")
_CHECK_COLUMNS = ("out", "status", "sha256")
_DIGEST_COLUMNS = ("out", "size_bytes", "sha256")


def _scope(outputs, paths):
    if not outputs:
        return sorted(paths)
    selected, unknown = set(), set()
    for out in set(outputs):
        if out.endswith("/"):
            matches = {path for path in paths if path.startswith(out)}
            if matches:
                selected.update(matches)
                continue
        elif out in paths:
            selected.add(out)
            continue
        unknown.add(out)
    if unknown:
        raise SpecError(f"unknown output path: {', '.join(map(repr, sorted(unknown)))}")
    return sorted(selected)


def _manifest(path):
    if (content := snapshot(path)) is None:
        raise SpecError(f"missing {path}; run mona init")
    try:
        return content, models.loads_manifest(content)
    except SpecError as exc:
        raise SpecError(f"cannot read mona.toml: {exc}") from exc


def _lock(path, *, required=False):
    try:
        content = snapshot(path)
        if content is not None:
            return content, models.loads_lock(content)
    except (SpecError, OSError) as exc:
        raise SpecError(f"cannot read mona.lock: {exc}") from exc
    if required:
        raise SpecError("missing mona.lock; run mona sync")
    return None, {}


def _manifest_rows(scope, entries, records):
    for out in scope:
        if out not in entries:
            status = "removed"
        elif out not in records:
            status = "unlocked"
        else:
            status = "locked"
        yield {"out": out, "status": status}


def _require_matching_records(scope, entries, records):
    errors = []
    for row in _manifest_rows(scope, entries, records):
        out, status = row["out"], row["status"]
        if status == "removed":
            errors.append(f"{out}: removed from mona.toml")
        elif status == "unlocked":
            errors.append(f"{out}: no locked digest; run mona sync")
    if errors:
        raise DataError("mona.lock differs from mona.toml:\n  " + "\n  ".join(errors))


@contextmanager
def _locator():
    with ExitStack() as stack:
        client = None
        location_lock = Lock()
        retry = RetryPolicy()

        def locate(source):
            nonlocal client
            with location_lock:
                if client is None:
                    client = providers.ProviderClient(stack.enter_context(MetadataClient(retry=retry)))
            return client.locate_source(source)

        yield locate, retry


def sync(project, outputs, *, mode=None, jobs=None, from_dir=None):
    """Apply the selected sync mode and return TSV columns, rows and exit code."""
    if from_dir is not None and mode != "locked":
        raise SpecError("sync --from requires --locked")
    if mode == "prune" and (outputs or jobs is not None):
        raise SpecError("sync --prune does not accept output paths or --jobs")
    manifest_path, lock_path = project / "mona.toml", project / "mona.lock"
    manifest_bytes, entries = _manifest(manifest_path)
    scope = _scope(outputs, entries.keys())
    try:
        lock_before = lock_fingerprint(lock_path)
    except OSError as exc:
        raise SpecError(f"cannot read mona.lock: {exc}") from exc
    lock_bytes, records = _lock(lock_path, required=mode == "locked")

    def unchanged():
        return snapshot(manifest_path) == manifest_bytes and lock_fingerprint(lock_path) == lock_before

    def write_lock(updated):
        content = models.serialize_lock(updated)
        if content.encode("utf-8") != lock_bytes:
            commit(lock_path, content, unchanged=unchanged)
        elif not unchanged():
            raise DataError("project files changed during the command; retry")

    if mode == "prune":
        removed = records.keys() - entries.keys()
        if removed:
            write_lock({out: records[out] for out in records.keys() & entries.keys()})
        return ("out",), [{"out": out} for out in sorted(removed)], 0

    if mode == "locked":
        locked_scope = scope if outputs else sorted(entries.keys() | records.keys())
        _require_matching_records(locked_scope, entries, records)

    selected = {out: entries[out] for out in scope}
    carried = {out: records[out] for out in records.keys() - selected.keys()} if outputs else {}
    expected = {out: records[out] for out in scope if out in records} if mode != "update" else {}
    locator = _locator() if from_dir is None else nullcontext((None, None))
    with locator as (locate, retry):
        measured, rows = fetcher.sync(
            project, selected, locate=locate, jobs=4 if jobs is None else jobs,
            retry=retry, expected=expected, carried=carried, from_dir=from_dir,
        )

    if mode == "locked":
        if not unchanged():
            raise DataError("project files changed during the command; retry")
        return _STATUS_COLUMNS, rows, 0
    write_lock(carried | measured)
    return _DIGEST_COLUMNS, [{"out": out, **record} for out, record in measured.items()], 0


def check(project, outputs, *, manifest=False):
    """Return offline TSV results for data integrity or manifest path agreement."""
    lock_bytes, records = _lock(project / "mona.lock", required=not manifest)
    if manifest:
        _, entries = _manifest(project / "mona.toml")
        scope = _scope(outputs, entries.keys() | records.keys())
        rows = list(_manifest_rows(scope, entries, records))
        return _STATUS_COLUMNS, rows, int(lock_bytes is None or any(row["status"] != "locked" for row in rows))
    scope = _scope(outputs, records.keys())
    rows = fetcher.check(project, {out: records[out] for out in scope})
    return _CHECK_COLUMNS, rows, int(any(row["status"] != "ok" for row in rows))
