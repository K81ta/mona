"""Manage reference genomes, annotations, sequencing reads and project input files."""

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Lock
from urllib.parse import urlsplit

import httpx
import tomlkit

from . import fetcher, models, planner, providers
from .http import MetadataClient
from .models import DataError, SpecError
from .providers import direct


REFERENCE_COLUMNS = ("provider", "species", "taxon", "assembly", "release", "annotation", "format", "file")
READ_COLUMNS = ("accession", "run", "experiment", "sample", "geo_sample", "archive", "format", "file",
                "size_bytes", "checksum", "status")
SUMMARY_COLUMNS = ("name", "runs", "files", "known_bytes", "unknown_size_files", "unpinned_files", "destination")
CHECK_COLUMNS = ("name", "path", "status", "checksum")
INSTALL_EXAMPLES = """\
List planned file paths without downloading the dataset:
  jq -r '.datasets["rnaseq"].files[].path' mona.lock

Verify installed bytes for one dataset offline:
  mona install --check --only rnaseq"""


def _positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def _parser():
    parser = argparse.ArgumentParser(prog="mona", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", title="commands", required=True)
    init = commands.add_parser("init", help="create mona.toml in this directory", allow_abbrev=False)
    init.add_argument("--directory", metavar="DIR", help="default dataset directory (default: data)")
    for action, description in (("search", "search published catalogs"),
                                ("add", "register a dataset without downloading files")):
        command = commands.add_parser(action, help=description, description=description, allow_abbrev=False)
        categories = command.add_subparsers(dest="category", required=True)
        ref = categories.add_parser("reference", help="reference distributions", allow_abbrev=False)
        seq = categories.add_parser("reads", help="sequencing read distributions", allow_abbrev=False)
        if action == "search":
            ref.add_argument("query", nargs="?", help="catalog query")
        else:
            url = categories.add_parser("url", help="register one directly retrievable remote file", allow_abbrev=False)
            url.add_argument("url", help="shareable source URL")
            url.add_argument("--checksum", metavar="ALGORITHM:HEX", help="expected MD5 or SHA-256 of the downloaded bytes")
            local = categories.add_parser("local", help="register existing project files", allow_abbrev=False)
            local.add_argument("paths", nargs="+", metavar="PATH", help="path relative to the project directory")
            for sub in (ref, seq, url, local):
                sub.add_argument("--name", required=True, metavar="NAME", help="unique dataset name")
                if sub is not local:
                    placement = sub.add_mutually_exclusive_group()
                    placement.add_argument("--out", metavar="PATH", help="exact output path for a one-file selection")
                    placement.add_argument("--out-dir", metavar="DIR", help="dataset directory retaining member paths")
        ref.add_argument("--provider", choices=models.REFERENCE_PROVIDERS)
        for key in ("assembly", "species", "release", "annotation", "format"):
            ref.add_argument("--" + key)
        ref.add_argument("--taxon", type=_positive)
        ref.add_argument("--file", dest="files", action="append", metavar="GLOB",
                         help="match a distribution-relative member path (repeatable)")
        seq.add_argument("accession")
        seq.add_argument("--format", choices=models.READ_FORMATS, default="ena_fastq",
                         help="archive distribution (default: ena_fastq)")

    description = "Register additions and removals in mona.lock, or refresh named locked datasets."
    lock = commands.add_parser("lock", help=description, description=description, allow_abbrev=False)
    lock.add_argument("--refresh", action="append", metavar="NAME", default=[],
                      help="resolve this previously locked dataset using its current declaration (repeatable)")
    description = "Restore files from mona.lock, reuse matching bytes and verify local inputs in place."
    install = commands.add_parser("install", help=description, description=description, allow_abbrev=False,
                                  epilog=INSTALL_EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = install.add_mutually_exclusive_group()
    modes.add_argument("--pin", action="store_true", help="record missing source digests before publishing files")
    modes.add_argument("--check", action="store_true", help="verify installed files offline without writing anything")
    install.add_argument("--only", action="append", metavar="NAME", help="select this dataset (repeatable)")
    install.add_argument("--jobs", type=_positive, metavar="N", help="maximum simultaneous transfers (default: 4)")
    return parser, install


def _spec(args):
    if args.category == "local":
        return {"path": args.paths[0]} if len(args.paths) == 1 else {"paths": args.paths}
    fields = {
        "reference": ("provider", "assembly", "species", "taxon", "release", "annotation", "format", "files"),
        "reads": ("accession", "format"),
        "url": ("url", "checksum"),
    }[args.category]
    return {key: value for key in (*fields, "out", "out_dir") if (value := getattr(args, key, None)) is not None}


def _diagnostic(message):
    print(f"mona: {message}", file=sys.stderr)


def _write_tsv(columns, rows):
    def cell(value):
        if value is None:
            return ""
        return str(value).replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")

    def write(line):
        if (buffer := getattr(sys.stdout, "buffer", None)) is None:
            sys.stdout.write(line)
        else:
            buffer.write(line.encode("utf-8"))

    write("\t".join(columns) + "\n")
    for row in rows:
        write("\t".join(cell(row.get(column)) for column in columns) + "\n")


def _search(args):
    with MetadataClient() as metadata:
        client = providers.ProviderClient(metadata)
        if args.category == "reference":
            rows = client.search_reference(_spec(args), args.query)
            columns, diagnostics = REFERENCE_COLUMNS, ()
        else:
            rows, diagnostics, _ = client.search_reads(args.accession, args.format)
            columns = READ_COLUMNS
    _write_tsv(columns, rows)
    for message in diagnostics:
        _diagnostic(message)
    return 0


def _find_project():
    cwd = Path.cwd()
    for candidate in (cwd, *cwd.parents):
        if (candidate / "mona.toml").is_file():
            return candidate
    raise SpecError("no mona.toml in this directory or its parents; run mona init")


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
    # Stage every replacement before touching the project files. When both
    # change, publish the editable declaration first, then its generated lock.
    with ExitStack() as stack:
        pending = []
        for path, content in new.items():
            data = content.encode("utf-8")
            if data != before[path]:
                pending.append((path, _stage(path, data, stack)))
        if any(_snapshot(path) != previous for path, previous in before.items()):
            raise DataError("project files changed during the command; retry")
        saved_manifest = False
        for path, staged in pending:
            try:
                os.replace(staged, path)
            except OSError as exc:
                if saved_manifest:
                    raise DataError(f"mona.toml saved, lock update failed: {exc}. Run mona lock.") from exc
                raise
            saved_manifest = path.name == "mona.toml"


def _init(args):
    project = Path.cwd()
    manifest_file = project / "mona.toml"
    with fetcher.project_lock(project):
        if os.path.lexists(manifest_file):
            _diagnostic(f"{manifest_file} already exists")
            return 0
        doc = tomlkit.document().add("version", models.VERSION)
        if args.directory is not None:
            doc.add("directory", args.directory)
        models.normalize_manifest(doc.unwrap(), project=project)
        _commit({manifest_file: None}, {manifest_file: tomlkit.dumps(doc)})
    _diagnostic(f"created {manifest_file}")
    return 0


def _read_lock(before):
    if before is None:
        return None
    try:
        return models.loads_lock(before)
    except SpecError as exc:
        raise SpecError(f"Cannot read mona.lock: {exc}\nRestore a valid v3 copy of mona.lock.") from exc


def _require_consistent(manifest, lock, project, *, allow_first=False):
    if lock is None and allow_first and not planner.declarations(manifest):
        return
    differences, hints = planner.lock_reconciliation(manifest, lock, project=project)
    if differences:
        raise SpecError("mona.lock differs from mona.toml:\n  " + "\n  ".join(differences) + "\n"
                        + "\n".join(hints))


def _resolve(manifest, old, project, *, refresh=(), report=None):
    with ExitStack() as stack:
        metadata_clients = {}
        catalog_clients = {}

        def resolve(category, name, spec):
            if category == "local":
                return {"files": [fetcher.local_identity(project, path) for path in models.local_paths(spec)]}
            if category == "url" and urlsplit(spec["url"]).scheme == "ftp":
                return direct.resolve_url(None, name, spec)
            renew = name in refresh
            if renew not in metadata_clients:
                metadata_clients[renew] = stack.enter_context(MetadataClient(refresh=renew))
            metadata = metadata_clients[renew]
            if category == "url":
                return direct.resolve_url(metadata, name, spec)
            if renew not in catalog_clients:
                catalog_clients[renew] = providers.ProviderClient(metadata)
            return catalog_clients[renew].resolve(category, name, spec)

        return planner.plan(manifest, old, resolve, refresh, project=project, report=report)


def _report_lock(lock, only=None):
    rows = planner.summarize(lock, only=only)
    _write_tsv(SUMMARY_COLUMNS, rows)
    if any(row["unpinned_files"] for row in rows):
        _diagnostic("Run mona install --pin to record pending content digests.")


def _add(args, project, manifest_file, lock_file, before, manifest):
    old = _read_lock(before[lock_file])
    _require_consistent(manifest, old, project, allow_first=True)
    spec = _spec(args)
    declaration = args.category, models.normalize_spec(args.category, args.name, spec)
    existing = planner.declarations(manifest).get(args.name)
    if existing is not None:
        differences = planner.declaration_differences(*existing, *declaration)
        if differences:
            raise SpecError(f"dataset {args.name!r} has a different declaration:\n  " + "\n  ".join(differences)
                            + f"\nEdit mona.toml and run {planner.refresh_command([args.name])} to change it.")
        _report_lock(old, [args.name])
        return 0

    try:
        doc = tomlkit.parse(before[manifest_file].decode("utf-8"))
    except tomlkit.exceptions.ParseError as exc:
        raise SpecError(f"cannot edit mona.toml: {exc}") from exc
    if args.category not in doc:
        doc.add(args.category, tomlkit.table())
    doc[args.category][args.name] = spec
    proposed = models.normalize_manifest(doc.unwrap(), project=project)
    lock = _resolve(proposed, old, project)
    _commit(before, {manifest_file: tomlkit.dumps(doc), lock_file: models.dump_lock(lock, project=project)})
    _report_lock(lock, [args.name])
    return 0


def _lock(args, project, lock_file, before, manifest):
    old = _read_lock(before[lock_file])
    messages = []
    lock = _resolve(manifest, old, project, refresh=args.refresh, report=messages.append)
    _commit(before, {lock_file: models.dump_lock(lock, project=project)})
    _report_lock(lock)
    for message in messages:
        _diagnostic(message)
    return 0


def _unpinned(lock, only=None):
    return [f"{name}: {file['path']}"
            for name, dataset in lock["datasets"].items() if only is None or name in only
            for file in dataset["files"] if "checksum" not in file]


def _install(args, project, lock_file, before, manifest):
    lock = _read_lock(before[lock_file])
    _require_consistent(manifest, lock, project)
    only = None if args.only is None else tuple(dict.fromkeys(args.only))
    if only is not None:
        missing = set(only) - lock["datasets"].keys()
        if missing:
            raise SpecError("unknown dataset: " + ", ".join(sorted(missing)))
    if args.check:
        rows = fetcher.check(lock, project, only=only)
        _write_tsv(CHECK_COLUMNS, rows)
        return int(any(row["status"] != "ok" for row in rows))
    if not args.pin and (pending := _unpinned(lock, only)):
        raise SpecError("unpinned files:\n  " + "\n  ".join(pending) + "\nRun mona install --pin.")

    with ExitStack() as stack:
        provider = None
        location_lock = Lock()

        def locate(resolved, spec, file):
            nonlocal provider
            with location_lock:
                if provider is None:
                    provider = providers.ProviderClient(stack.enter_context(MetadataClient(refresh=True)))
            return provider.locate(resolved, spec, file)

        def commit(updated):
            data = models.dump_lock(updated, project=project)
            _commit(before, {lock_file: data})
            before[lock_file] = data.encode("utf-8")

        try:
            fetcher.install(lock, project, only=only, jobs=args.jobs or 4, pin=args.pin, locate=locate,
                            commit=commit if args.pin else None)
        finally:
            if args.pin and (pending := _unpinned(lock)):
                _diagnostic("remaining unpinned files:\n  " + "\n  ".join(pending))
    return 0


def _project(args):
    project = _find_project()
    manifest_file, lock_file = project / "mona.toml", project / "mona.lock"
    with fetcher.project_lock(project, write=not getattr(args, "check", False)):
        before = {path: _snapshot(path) for path in (manifest_file, lock_file)}
        if before[manifest_file] is None:
            raise SpecError(f"missing {manifest_file}; run mona init")
        manifest = models.loads_manifest(before[manifest_file], project=project, check_placements=args.command != "lock")
        if args.command == "add":
            return _add(args, project, manifest_file, lock_file, before, manifest)
        if args.command == "lock":
            return _lock(args, project, lock_file, before, manifest)
        return _install(args, project, lock_file, before, manifest)


def main(argv=None):
    try:
        parser, install = _parser()
        args = parser.parse_args(argv)
        if args.command == "search":
            return _search(args)
        if args.command == "init":
            return _init(args)
        if args.command == "install" and args.check and args.jobs is not None:
            install.error("--check cannot be used with --jobs")
        return _project(args)
    except KeyboardInterrupt as exc:
        if exc.args:
            _diagnostic(exc)
        return 130
    except SpecError as exc:
        _diagnostic(exc)
        return 2
    except (DataError, OSError, sqlite3.Error, httpx.HTTPError) as exc:
        _diagnostic(exc)
        return 1
