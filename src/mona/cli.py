"""Command-line interface for managing a Mona project."""

import argparse
from contextlib import ExitStack, contextmanager
from json import JSONDecodeError
import os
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


REFERENCE_COLUMNS = ("provider", "release", "taxon", "species", "assembly", "annotation", "format", "filename", "relative_path", "url")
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
    description = "Install files from mona.lock after checking the entire manifest. Run mona lock after edits."
    install = commands.add_parser("install", help=description, description=description, allow_abbrev=False)
    install.add_argument("--only", metavar="NAME,...", help="download only these locked packages")
    install.add_argument("--jobs", type=_positive, default=4, help="maximum simultaneous transfers (default: 4)")
    return parser


def _spec(args):
    fields = (*REFERENCE_COLUMNS[:7], "file", "files") if args.category == "reference" else ("accession", "format")
    return {key: getattr(args, key) for key in (*fields, "extract") if getattr(args, key, None) is not None}


def _search(args):
    diagnostics = []
    incomplete = False
    with MetadataClient(offline=args.offline, refresh=args.refresh) as client:
        if args.category == "reference":
            rows = providers.search_reference(client, _spec(args), args.query)
            columns = REFERENCE_COLUMNS
        else:
            rows, diagnostics, incomplete = reads.search_reads(client, args.accession, args.format)
            columns = READ_COLUMNS
    print("\t".join(columns))
    for row in rows:
        cells = []
        for column in columns:
            value = row.get(column)
            cell = "" if value is None else str(value)
            cells.append(cell.replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n"))
        print("\t".join(cells))
    for message in diagnostics:
        print(message, file=sys.stderr)
    return 2 if incomplete else 0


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


def _commit(before, new):
    # Stage all writes first. For add, the manifest goes first so lock can recover.
    with ExitStack() as stack:
        pending = []
        for path, content in new.items():
            data = content.encode("utf-8")
            if data != before[path]:
                pending.append((path, _stage(path, data, stack)))
        if any(_snapshot(path) != previous for path, previous in before.items()):
            raise DataError("project changed while resolving; retry the command")
        for path, staged in pending:
            try:
                os.replace(staged, path)
            except OSError as exc:
                if len(pending) == 2 and path.name == "mona.lock":
                    raise DataError(f"mona.toml saved, lock update failed: {exc}. Run mona lock") from exc
                raise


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
        if args.command == "init":
            if manifest_file.exists():
                raise SpecError("mona.toml already exists")
            doc = tomlkit.document().add("version", 1).add("directory", args.directory)
            models.normalize_manifest(doc.unwrap())
            _commit({manifest_file: None}, {manifest_file: tomlkit.dumps(doc)})
            return

        if args.command == "install":
            if not manifest_file.is_file():
                raise SpecError("missing mona.toml")
            if not lock_file.is_file():
                raise SpecError("missing mona.lock; run mona lock")
            manifest = models.read_manifest(manifest_file)
            lock = models.read_lock(lock_file)
            if not planner.locked_matches(manifest, lock):
                raise SpecError("mona.lock differs from mona.toml; run mona lock")
            only = _install_selection(args, lock)
            fetcher.install(lock, project / lock["directory"], only=only, jobs=args.jobs)
            return
        _sync_project(args, manifest_file, lock_file)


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
    lock = _resolve(manifest, old, getattr(args, "refresh", ()), getattr(args, "offline", False))
    updates[lock_file] = models.dump_lock(lock)
    _commit(before, updates)
    if args.command == "add":
        package = next(p for p in lock["packages"] if p["name"] == args.name)
        files = package["files"]
        counts = []
        if args.category == "reads":
            counts.append(f"{len({f['run'] for f in files})} run(s)")
        counts.append(f"{len(files)} file(s)")
        counts.append(f"{sum(f.get('size_bytes', 0) for f in files)} known bytes")
        unknown = sum("size_bytes" not in f for f in files)
        if unknown:
            counts.append(f"{unknown} file(s) of unknown size")
        print(f"{args.name}: " + ", ".join(counts))
    else:
        files = [f for p in lock["packages"] for f in p["files"]]
    size_only = sum("checksum" not in f for f in files)
    if size_only:
        print(f"mona: {size_only} file(s) verified by size alone", file=sys.stderr)


def main(argv=None):
    try:
        args = _parser().parse_args(argv)
        if args.command == "search":
            return _search(args)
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
