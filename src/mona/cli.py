"""Command-line interface for managing a Mona project."""

import argparse
import hashlib
import json
from contextlib import ExitStack, contextmanager
from json import JSONDecodeError
import os
import re
from pathlib import Path
import sqlite3
import sys
import tempfile

import httpx
import tomlkit

from . import fetcher, models, planner, providers
from .http import MetadataClient
from .models import DataError, SpecError
from .providers import reads


REFERENCE_COLUMNS = ("provider", "release", "taxon", "species", "assembly", "annotation", "format", "filename", "url")
READ_COLUMNS = ("run", "archive", "format", "files", "size_bytes")


def _positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def _parser():
    parser = argparse.ArgumentParser(prog="mona", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="create mona.toml", allow_abbrev=False)
    init.add_argument("--directory", default="data")
    for action, description in (("search", "search published data"), ("add", "resolve and add a declaration")):
        command = commands.add_parser(action, help=description, allow_abbrev=False)
        categories = command.add_subparsers(dest="category", required=True)
        ref = categories.add_parser("reference", help="reference files", allow_abbrev=False)
        seq = categories.add_parser("reads", help="sequencing reads", allow_abbrev=False)
        if action == "search":
            ref.add_argument("query", nargs="?")
            for sub in (ref, seq):
                mode = sub.add_mutually_exclusive_group()
                mode.add_argument("--offline", action="store_true")
                mode.add_argument("--refresh", action="store_true")
        else:
            for sub in (ref, seq):
                sub.add_argument("name")
                sub.add_argument("--extract", action="store_true", default=None)
        ref.add_argument("--provider", choices=models.REFERENCE_PROVIDERS)
        for key in ("release", "species", "assembly", "annotation", "format"):
            ref.add_argument("--" + key)
        ref.add_argument("--taxon", type=_positive)
        files = ref.add_mutually_exclusive_group()
        files.add_argument("--file")
        if action == "add":
            files.add_argument("--files", nargs="+")
        seq.add_argument("accession")
        seq.add_argument("--format", choices=models.READ_FORMATS, required=action == "add")
    lock = commands.add_parser("lock", help="resolve declarations into mona.lock", allow_abbrev=False)
    lock.add_argument("--refresh", nargs="+", metavar="NAME", default=[])
    lock.add_argument("--offline", action="store_true")
    install = commands.add_parser("install", help="install locked files", allow_abbrev=False)
    mode = install.add_mutually_exclusive_group()
    mode.add_argument("--locked", action="store_true")
    mode.add_argument("--frozen", action="store_true")
    install.add_argument("--only", metavar="NAME,...")
    install.add_argument("--jobs", type=_positive, default=4)
    return parser


def _spec(args):
    fields = (*REFERENCE_COLUMNS[:7], "file", "files") if args.category == "reference" else ("accession", "format")
    return {key: getattr(args, key) for key in (*fields, "extract") if getattr(args, key, None) is not None}


def _search(args):
    with MetadataClient(offline=args.offline, refresh=args.refresh) as client:
        if args.category == "reference":
            rows = providers.search_reference(client, _spec(args), args.query)
            columns = REFERENCE_COLUMNS
        else:
            rows = reads.search_reads(client, args.accession, args.format)
            columns = READ_COLUMNS
    print("\t".join(columns))
    for row in rows:
        cells = []
        for column in columns:
            value = row.get(column)
            cell = "" if value is None else str(value)
            cells.append(cell.replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n"))
        print("\t".join(cells))


def _resolve(manifest, old, refresh=(), offline=False):
    with ExitStack() as stack:
        clients = {}

        def resolve(category, name, spec):
            renew = name in refresh
            if renew not in clients:
                clients[renew] = stack.enter_context(MetadataClient(offline=offline, refresh=renew))
            resolver = providers.resolve_reference if category == "reference" else reads.resolve_reads
            return resolver(clients[renew], name, spec)

        return planner.plan(manifest, old, resolve, refresh=refresh)


@contextmanager
def _project_lock(project):
    # Lock a stable inode, never a file that is being atomically replaced.
    if os.name == "nt":
        with fetcher.exclusive_lock(project / ".mona-project.lock"):
            yield
        return
    import fcntl

    fd = os.open(project, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _snapshot(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _stage(path, content, stack):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as temp:
        staged = Path(temp.name)
        stack.callback(staged.unlink, missing_ok=True)
        temp.write(content)
        temp.flush()
        os.fsync(temp.fileno())
    if path.exists():
        staged.chmod(path.stat().st_mode & 0o777)
    return staged


def _digest(content):
    return None if content is None else hashlib.sha256(content).hexdigest()


def _recover_add(project):
    marker = project / ".mona-add-transaction"
    record = _snapshot(marker)
    if record is None:
        return
    journal = json.loads(record)
    if (not isinstance(journal, dict)
            or not isinstance(journal.get("old_manifest"), str)
            or not isinstance(journal.get("temporary"), list)
            or not re.fullmatch("[0-9a-f]{64}", str(journal.get("new_manifest")))
            or "old_lock" not in journal
            or (journal["old_lock"] is not None and not re.fullmatch("[0-9a-f]{64}", str(journal["old_lock"])))):
        raise DataError(f"invalid add transaction in {marker}")
    temporary = journal["temporary"]
    if not all(isinstance(name, str) and re.fullmatch(r"\.mona\.(?:lock|toml)\.[a-zA-Z0-9_-]+", name)
               for name in temporary):
        raise DataError(f"invalid temporary file in {marker}")
    manifest = project / "mona.toml"
    # The lock rename commits the pair. Roll the manifest back only when
    # both files match the interrupted state, preserving later manual edits.
    if (_digest(_snapshot(project / "mona.lock")) == journal["old_lock"]
            and _digest(_snapshot(manifest)) == journal["new_manifest"]):
        with ExitStack() as stack:
            saved = _stage(manifest, journal["old_manifest"].encode("utf-8"), stack)
            os.replace(saved, manifest)
    for name in temporary:
        (project / name).unlink(missing_ok=True)
    marker.unlink()


def _commit(before, new):
    # Stage both replacements and rollback files before changing either target.
    with ExitStack() as stack:
        pending = []
        for path, content in new.items():
            data = content.encode("utf-8")
            if data != before[path]:
                saved = _stage(path, before[path], stack) if before[path] is not None else None
                pending.append((path, _stage(path, data, stack), saved))
        if any(_snapshot(path) != previous for path, previous in before.items()):
            raise DataError("project changed while resolving; retry the command")
        marker = None
        if len(pending) == 2:
            manifest, lock = (item[0] for item in pending)
            marker = manifest.parent / ".mona-add-transaction"
            journal = {
                "old_manifest": before[manifest].decode("utf-8"),
                "new_manifest": _digest(new[manifest].encode("utf-8")),
                "old_lock": _digest(before[lock]),
                "temporary": [tmp.name for _, staged, saved in pending for tmp in (staged, saved) if tmp],
            }
            staged_marker = _stage(marker, json.dumps(journal).encode("utf-8"), stack)
            os.replace(staged_marker, marker)
        try:
            for path, staged, saved in pending:
                os.replace(staged, path)
        except BaseException:
            for path, staged, saved in reversed(pending):
                if staged.exists():
                    continue
                if saved is None:
                    path.unlink()
                else:
                    os.replace(saved, path)
            if marker:
                marker.unlink()
            raise
        if marker:
            marker.unlink()

def _document(before):
    try:
        return tomlkit.parse(before.decode("utf-8"))
    except (UnicodeDecodeError, tomlkit.exceptions.ParseError) as exc:
        raise SpecError(f"invalid mona.toml: {exc}") from exc


def _install_selection(args, lock):
    if args.only is None:
        return None
    names = args.only.split(",")
    if any(not name for name in names):
        raise SpecError("--only expects comma-separated names")
    missing = set(names) - {package["name"] for package in lock["packages"]}
    if missing:
        raise SpecError("unknown package: " + ", ".join(sorted(missing)))
    return names


def _project(args):
    project = Path.cwd()
    manifest_file, lock_file = project / "mona.toml", project / "mona.lock"
    with _project_lock(project):
        if args.command != "install" or not args.frozen:
            _recover_add(project)
        if args.command == "init":
            if manifest_file.exists():
                raise SpecError("mona.toml already exists")
            doc = tomlkit.document().add("version", 1).add("directory", args.directory)
            models.normalize_manifest(doc.unwrap())
            _commit({manifest_file: None}, {manifest_file: tomlkit.dumps(doc)})
            return

        if args.command == "install" and args.frozen:
            if not lock_file.is_file():
                raise SpecError("missing mona.lock")
            lock = models.read_lock(lock_file)
            only = _install_selection(args, lock)
        else:
            lock, only = _sync_project(args, manifest_file, lock_file)
        if args.command == "install":
            fetcher.install(lock, project / lock["directory"], only=only, jobs=args.jobs)


def _sync_project(args, manifest_file, lock_file):
    before = {p: _snapshot(p) for p in (manifest_file, lock_file)}
    if before[manifest_file] is None:
        raise SpecError("missing mona.toml")
    doc = _document(before[manifest_file])
    manifest = models.normalize_manifest(doc.unwrap())
    old = models.read_lock(lock_file) if before[lock_file] is not None else None
    updates = {}
    if args.command == "add":
        if args.name in manifest["reference"] or args.name in manifest["reads"]:
            raise SpecError(f"package already declared: {args.name}")
        if args.category not in doc:
            doc.add(args.category, tomlkit.table())
        doc[args.category][args.name] = _spec(args)
        manifest = models.normalize_manifest(doc.unwrap())
        updates[manifest_file] = tomlkit.dumps(doc)
    if args.command == "install" and args.locked:
        if old is None or not planner.locked_matches(manifest, old):
            raise SpecError("mona.lock differs from mona.toml; run mona lock")
        lock = old
    else:
        lock = _resolve(manifest, old, getattr(args, "refresh", ()), getattr(args, "offline", False))
        updates[lock_file] = models.dump_lock(lock)
    only = _install_selection(args, lock) if args.command == "install" else None
    _commit(before, updates)
    return lock, only


def main(argv=None):
    try:
        args = _parser().parse_args(argv)
        if args.command == "search":
            _search(args)
        else:
            _project(args)
        return 0
    except KeyboardInterrupt:
        return 130
    except SpecError as exc:
        print(f"mona: {exc}", file=sys.stderr)
        return 2
    except (DataError, OSError, JSONDecodeError, sqlite3.Error, httpx.HTTPError) as exc:
        print(f"mona: {exc}", file=sys.stderr)
        return 1
