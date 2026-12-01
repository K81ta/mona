"""Manage reference genomes, annotations, sequencing reads and project input files."""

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

from . import fetcher, migration, models, planner, providers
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
    commands = parser.add_subparsers(dest="command", title="commands", required=True)
    init = commands.add_parser("init", help="create mona.toml", allow_abbrev=False)
    init.add_argument("--directory", default="data", help="installation directory (default: data)")
    for action, description in (("search", "search published data"), ("add", "declare an input in mona.toml without downloading it")):
        command = commands.add_parser(action, help=description, description=description, allow_abbrev=False)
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
                sub.add_argument("name", help="unique package name")
            local = categories.add_parser("local", help="verify an existing project file", allow_abbrev=False)
            local.add_argument("name")
            local.add_argument("path", help="path relative to the project directory")
            url = categories.add_parser("url", help="fetch a file over HTTP, HTTPS or FTP", allow_abbrev=False)
            url.add_argument("name")
            url.add_argument("url", help="stable download URL without credentials")
            url.add_argument("--filename", help="installed basename (default: URL basename)")
        ref.add_argument("--provider", choices=models.REFERENCE_PROVIDERS)
        for key in ("release", "species", "assembly", "annotation", "format"):
            ref.add_argument("--" + key)
        ref.add_argument("--taxon", type=_positive)
        files = ref.add_mutually_exclusive_group()
        files.add_argument("--file", metavar="GLOB", help="match one distribution-relative path; quote the glob")
        if action == "add":
            files.add_argument("--files", nargs="+", metavar="GLOB", help="select all matches; each quoted glob must match")
        seq.add_argument("accession")
        seq.add_argument("--format", choices=models.READ_FORMATS, required=action == "add")
    description = "Lock all file hashes. Downloads files whose source supplies no MD5 or SHA-256."
    lock = commands.add_parser("lock", help=description, description=description, allow_abbrev=False)
    migration_help = "Upgrade v1 selections and pin archive hashes. May download files."
    commands.add_parser("migrate", help=migration_help, description=migration_help, allow_abbrev=False)
    lock.add_argument("--refresh", nargs="+", metavar="NAME", default=[], help="resolve these packages again; accept new local hashes")
    lock.add_argument("--offline", action="store_true", help="use cached metadata and prohibit archive transfers")
    description = "Install files from mona.lock after checking the entire manifest. Verify local files in place and reuse matching archives."
    install = commands.add_parser("install", help=description, description=description, allow_abbrev=False)
    install.add_argument("--only", metavar="NAME,...", help="verify and install only these comma-separated packages")
    install.add_argument("--jobs", type=_positive, default=4, help="maximum simultaneous transfers (default: 4)")
    return parser


def _spec(args):
    fields = {
        "reference": (*REFERENCE_COLUMNS[:7], "file", "files"),
        "reads": ("accession", "format"),
        "local": ("path",),
        "url": ("url", "filename"),
    }[args.category]
    return {key: getattr(args, key) for key in fields if getattr(args, key, None) is not None}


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
            if category in ("local", "url"):
                if category == "local":
                    file = fetcher.local_identity(Path.cwd(), spec["path"])
                else:
                    filename = models.url_filename(spec)
                    file = {"url": spec["url"], "filename": filename, "path": f"{name}/{filename}"}
                return {"category": category, "name": name, "spec": spec, "files": [file]}
            renew = name in refresh
            if renew not in clients:
                clients[renew] = stack.enter_context(MetadataClient(offline=offline, refresh=renew))
            resolver = providers.resolve_reference if category == "reference" else reads.resolve_reads
            return resolver(clients[renew], name, spec)

        lock = planner.plan(manifest, old, resolve, refresh=refresh)
    fetcher.pin_missing(lock, Path.cwd() / manifest["directory"], offline)
    return lock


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
    # Stage all writes first. For migration, publish the manifest first so migrate can resume.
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
                    raise DataError(f"mona.toml saved, lock update failed: {exc}. Run mona migrate") from exc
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
            doc = tomlkit.document().add("version", 2).add("directory", args.directory)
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
    paths = (manifest_file,) if args.command == "add" else (manifest_file, lock_file)
    before = {p: _snapshot(p) for p in paths}
    if before[manifest_file] is None:
        raise SpecError("missing mona.toml")
    doc = _document(before[manifest_file])
    updates = {}
    if args.command == "migrate":
        # A v2 manifest beside a v1 lock can result from interruption between
        # the two atomic replacements. Resume with the original selections.
        old = models._read(lock_file) if before[lock_file] is not None else None
        if doc.get("version") == 2 and (old is None or old.get("lock_version") == 1):
            manifest = models.normalize_manifest(doc.unwrap())
        else:
            manifest = migration.upgrade_manifest(doc)
        if old is not None:
            old = migration.upgrade_lock(old)
        updates[manifest_file] = tomlkit.dumps(doc)
    else:
        manifest = models.normalize_manifest(doc.unwrap())
        if args.command == "add":
            if any(args.name in manifest[category] for category in models.CATEGORIES):
                raise SpecError(f"package already declared: {args.name}")
            if args.category not in doc:
                doc.add(args.category, tomlkit.table())
            doc[args.category][args.name] = _spec(args)
            models.normalize_manifest(doc.unwrap())
            _commit(before, {manifest_file: tomlkit.dumps(doc)})
            return
        old = models.read_lock(lock_file) if before[lock_file] is not None else None
    lock = _resolve(manifest, old, getattr(args, "refresh", ()), getattr(args, "offline", False))
    updates[lock_file] = models.dump_lock(lock)
    _commit(before, updates)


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
