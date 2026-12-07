"""Manage reference genomes, annotations, sequencing reads and project input files."""

import argparse
import os
import stat
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from importlib.metadata import version
from pathlib import Path
from threading import Lock

import httpx
import tomlkit

from . import fetcher, models, planner, providers
from .http import MetadataClient, RetryPolicy
from .models import DataError, SpecError

REFERENCE_COLUMNS = ("provider", "species", "taxon", "assembly", "release", "annotation", "format", "file")
READ_COLUMNS = ("accession", "run", "experiment", "sample", "geo_sample", "archive", "distribution", "file",
                "size_bytes", "checksum", "status")
ZENODO_COLUMNS = ("record", "doi", "file", "size_bytes", "checksum", "status")
STATUS_COLUMNS = ("out", "status")
CHECK_COLUMNS = ("out", "status", "sha256")


def _positive(value):
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a positive integer")


def _parser():
    parser = argparse.ArgumentParser(prog="mona", description=__doc__, allow_abbrev=False)
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {version('mona-biodata')}")
    parser.add_argument("--project", metavar="DIR", type=Path, help="use DIR as the project root")
    commands = parser.add_subparsers(dest="command", title="commands", required=True)
    commands.add_parser("init", help="create an empty mona.toml in the project root", allow_abbrev=False)
    for action, description in (("search", "search published catalogs"),
                                ("add", "declare concrete input files without downloading them")):
        command = commands.add_parser(action, help=description, description=description, allow_abbrev=False)
        if action == "add":
            command.add_argument("--dry-run", action="store_true", help="report planned declarations without writing files")
            command.add_argument("--replace", action="store_true", help="allow changing the source at an existing output path")
        categories = command.add_subparsers(dest="category", required=True)
        ref = categories.add_parser("reference", help="reference distributions", allow_abbrev=False)
        seq = categories.add_parser("reads", help="sequencing read distributions", allow_abbrev=False)
        zen = categories.add_parser("zenodo", help="published Zenodo files", allow_abbrev=False)
        if action == "search":
            ref.add_argument("query", nargs="?", help="catalog query")
        else:
            url = categories.add_parser("url", help="register one directly retrievable remote file", allow_abbrev=False)
            url.add_argument("url", help="shareable source URL")
            url.add_argument("--checksum", metavar="ALGORITHM:HEX", help="expected MD5 or SHA-256 of the downloaded bytes")
            local = categories.add_parser("local", help="declare independently supplied project files", allow_abbrev=False)
            local.add_argument("paths", nargs="+", metavar="PATH", help="path relative to the project directory")
            for sub in (ref, seq, zen, url):
                placement = sub.add_mutually_exclusive_group()
                placement.add_argument("--out", metavar="PATH", help="exact output path for a one-file selection")
                placement.add_argument("--out-dir", metavar="DIR", help="directory retaining member paths")
        ref.add_argument("--provider", choices=models.REFERENCE_PROVIDERS)
        for key in ("assembly", "species", "release", "annotation", "format"):
            ref.add_argument("--" + key)
        ref.add_argument("--taxon", type=_positive)
        ref.add_argument("--file", dest="files", action="append", metavar="GLOB",
                         help="match a distribution-relative member path (repeatable)")
        seq.add_argument("accession")
        seq.add_argument("--distribution", choices=models.READ_DISTRIBUTIONS, default="ena_fastq",
                         help="archive distribution (default: ena_fastq)")
        zen.add_argument("target", metavar="TARGET", help="Zenodo record ID, DOI or URL")
        zen.add_argument("--file", dest="files", action="append", metavar="GLOB",
                         help="match a record-relative member path (repeatable)")
    descriptions = {
        "fetch": "Acquire missing files declared in mona.toml.",
        "lock": "Record declared files in mona.lock, optionally fetching missing files, or prune old records.",
        "restore": "Restore files from matching declarations and lock records.",
        "status": "Compare declarations with lock records without reading data files.",
        "check": "Verify the local files in mona.lock offline.",
    }
    for action, description in descriptions.items():
        command = commands.add_parser(action, help=description, description=description, allow_abbrev=False)
        if action in ("fetch", "lock", "restore"):
            command.add_argument("--jobs", type=_positive, default=None if action == "lock" else 4, metavar="N",
                                 help="maximum simultaneous transfers (default: 4)")
        if action == "lock":
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--prune", action="store_true", help="drop undeclared lock records without reading data files")
            mode.add_argument("--fetch", action="store_true", help="acquire missing remote files while recording their digests")
        if action == "status":
            command.add_argument("--check", action="store_true", help="exit 1 if the lock is missing or the selection has differences")
        command.add_argument("outputs", nargs="*", metavar="OUT", help="exact project-relative destination paths")
    return parser


def _spec(args):
    if args.category == "local":
        return {"paths": args.paths}
    fields = {
        "reference": ("provider", "assembly", "species", "taxon", "release", "annotation", "format", "files"),
        "reads": ("accession", "distribution"),
        "zenodo": ("target", "files"),
        "url": ("url", "checksum"),
    }[args.category]
    return {key: value for key in fields if (value := getattr(args, key, None)) is not None}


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
        elif args.category == "zenodo":
            rows = client.search_zenodo(_spec(args))
            columns, diagnostics = ZENODO_COLUMNS, ()
        else:
            rows, diagnostics, _ = client.search_reads(args.accession, args.distribution)
            columns = READ_COLUMNS
    _write_tsv(columns, rows)
    for message in diagnostics:
        _diagnostic(message)
    return 0


def _find_project(args):
    if args.project is not None:
        project = args.project.resolve()
        if not project.is_dir():
            raise SpecError(f"project directory does not exist or is not a directory: {args.project}")
        return project
    cwd = Path.cwd()
    if args.command == "init":
        return cwd
    for candidate in (cwd, *cwd.parents):
        if os.path.lexists(candidate / "mona.toml"):
            return candidate
        if os.path.lexists(candidate / "mona.lock"):
            return cwd if args.command == "add" else candidate
    if args.command == "add":
        return cwd
    filename = "mona.lock" if args.command == "check" else "mona.toml"
    command = "mona lock" if filename == "mona.lock" else "mona init"
    raise SpecError(f"no {filename} in this directory or its parents; run {command}")


def _snapshot(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        if os.path.lexists(path):
            raise
        return None


def _fingerprint(path, *, follow_symlinks=False):
    try:
        info = path.stat(follow_symlinks=follow_symlinks)
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _lock_fingerprint(path):
    link = _fingerprint(path)
    target = None
    if link is not None and stat.S_ISLNK(link[2]):
        try:
            target = _fingerprint(path, follow_symlinks=True)
        except OSError as exc:
            # A full lock can rebuild even when the previous target is inaccessible.
            target = exc.errno
    return link, target


def _commit(path, content, *, unchanged):
    with ExitStack() as stack:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as temp:
            staged = Path(temp.name)
            stack.callback(staged.unlink, missing_ok=True)
            temp.write(content.encode("utf-8"))
            temp.flush()
            os.fsync(temp.fileno())
        if (info := _fingerprint(path)) is not None and stat.S_ISREG(info[2]):
            staged.chmod(stat.S_IMODE(info[2]))
        if not unchanged():
            raise DataError("project files changed during the command; retry")
        os.replace(staged, path)


def _init(project):
    path = project / "mona.toml"
    with fetcher.project_lock(project, write=True):
        if os.path.lexists(path):
            _diagnostic(f"{path} already exists")
            return 0
        doc = _new_manifest(tomlkit.array())
        _commit(path, tomlkit.dumps(doc), unchanged=lambda: not os.path.lexists(path))
    _diagnostic(f"created {path}")
    return 0


def _field_changes(old, new):
    def display(source, key):
        return repr(source[key]) if key in source else "(not declared)"

    return ", ".join(
        f"{key}: {display(old, key)} -> {display(new, key)}"
        for key in sorted(old.keys() | new.keys())
        if old.get(key) != new.get(key)
    )


def _new_manifest(inputs):
    return tomlkit.document().add("version", models.SCHEMA_VERSION).add("input", inputs)


def _inline_source(source):
    table = tomlkit.inline_table()
    table.update(source)
    return table


def _edit_manifest(content, additions, replacements):
    if content is None:
        doc = _new_manifest(tomlkit.aot())
    else:
        try:
            doc = tomlkit.parse(content.decode("utf-8"))
        except tomlkit.exceptions.TOMLKitError as exc:
            raise SpecError(f"cannot edit mona.toml: {exc}") from exc

    inputs = doc["input"]
    inline = isinstance(inputs, tomlkit.items.Array)
    if inline and not inputs and not inputs.trivia.comment and "#" not in inputs.as_string():
        doc["input"] = inputs = tomlkit.aot()
        inline = False
    for entry in inputs:
        if (replacement := replacements.get(entry["out"])) is None:
            continue
        source = entry["source"]
        if isinstance(source, tomlkit.items.InlineTable):
            # Older tomlkit versions may leave a dangling comma when deleting
            # an inline key. Reassigning the whole value preserves its trivia.
            entry["source"] = _inline_source(replacement)
            continue
        for key in list(source):
            if key not in replacement:
                del source[key]
        for key, value in replacement.items():
            if source.get(key) != value:
                source[key] = value
        if replacement["kind"] == "zenodo":
            # Moving the existing TOML items keeps their comments with the values.
            for key in replacement:
                item = source[key]
                del source[key]
                source[key] = item
    for out, source in additions.items():
        entry = tomlkit.inline_table() if inline else tomlkit.table()
        entry.add("out", out)
        entry.add("source", _inline_source(source))
        inputs.append(entry)
    return tomlkit.dumps(doc)


def _add(args, project, path, before, existing):
    with ExitStack() as stack:
        client = None

        def resolve(category, name, spec):
            nonlocal client
            if client is None:
                client = providers.ProviderClient(stack.enter_context(MetadataClient()))
            return client.resolve(category, name, spec)

        expanded = planner.expand(
            args.category, _spec(args), resolve=resolve,
            out=getattr(args, "out", None), out_dir=getattr(args, "out_dir", None),
        )
    requested = models.validate_entries(expanded)
    additions, replacements, preview = {}, {}, []
    for out, source in requested.items():
        changes = ""
        if out not in existing:
            additions[out] = source
            action = "add"
        elif existing[out] == source:
            action = "reuse"
        else:
            changes = _field_changes(existing[out], source)
            if not args.replace:
                raise SpecError(f"{out}: an input already declares a different source ({changes}); use add --replace to change it")
            replacements[out] = source
            action = "replace"
        preview.append({"out": out, "action": action, "changes": changes})

    merged = existing | requested
    models.validate_destinations(merged, project=project)
    for out in requested:
        models.validate_placement(project, out)

    def unchanged():
        return _snapshot(path) == before

    if additions or replacements:
        content = _edit_manifest(before, additions, replacements)
        if models.loads_manifest(content) != merged:
            raise DataError("edited mona.toml does not match the intended declarations")
        if not args.dry_run:
            _commit(path, content, unchanged=unchanged)
    if (args.dry_run or not (additions or replacements)) and not unchanged():
        raise DataError("project files changed during the command; retry")
    if args.dry_run:
        _write_tsv(("out", "action", "changes"), preview)
    else:
        _write_tsv(("out",), preview)
    return 0


def _measure_local_files(project, entries):
    measured = {}
    for out, source in sorted(entries.items()):
        try:
            size, digest = fetcher.measure(project, out, checksum=source.get("checksum"))
        except FileNotFoundError as exc:
            raise DataError(f"{out}: missing input file") from exc
        except OSError as exc:
            raise DataError(f"{out}: cannot read input file: {exc}") from exc
        except DataError as exc:
            raise DataError(f"{out}: {exc}") from exc
        measured[out] = {"size_bytes": size, "sha256": digest}
    return measured


def _lock(args, project, manifest_path, manifest_bytes, entries):
    scope = set(_scope(args.outputs, entries.keys())) if args.outputs else None
    path = project / "mona.lock"
    before = _lock_fingerprint(path)

    def commit(records):
        _commit(path, models.serialize_lock(records),
                unchanged=lambda: _snapshot(manifest_path) == manifest_bytes and _lock_fingerprint(path) == before)

    if args.prune:
        records = _lock_records(_snapshot(path))
        removed = records.keys() - entries.keys()
        if removed:
            commit({out: record for out, record in records.items() if out not in removed})
        _write_tsv(("out",), ({"out": out} for out in sorted(removed)))
        return 0

    if scope is not None:
        records = _lock_records(_snapshot(path))
        changes = {out: entries[out] for out in scope}
        records = {out: record for out, record in records.items() if out not in scope}
    else:
        records, changes = {}, entries
    # A carried record can collide with a newly selected declaration even
    # when the two project files are valid separately.
    models.validate_destinations(sorted(records.keys() | changes.keys()), project=project)
    if args.fetch:
        with _locator() as (locate, retry):
            measured = fetcher.lock_fetch(project, changes, locate=locate, jobs=args.jobs or 4, retry=retry)
    else:
        measured = _measure_local_files(project, changes)
    commit(records | measured)
    _write_tsv(("out", "size_bytes", "sha256"), (dict(out=out, **measured[out]) for out in sorted(measured)))
    return 0


def _scope(outputs, paths):
    if not outputs:
        return sorted(paths)
    requested = set(outputs)
    unknown = sorted(requested - paths)
    if unknown:
        raise SpecError(f"unknown output path: {', '.join(map(repr, unknown))}")
    return sorted(requested)


def _lock_records(content, *, required=False):
    if content is None:
        if required:
            raise SpecError("missing mona.lock; run mona lock")
        return {}
    try:
        return models.loads_lock(content)
    except SpecError as exc:
        raise SpecError(f"cannot read mona.lock: {exc}") from exc


def _status_rows(scope, entries, records):
    for out in scope:
        if out not in entries:
            status = "removed"
        elif out not in records:
            status = "unlocked"
        else:
            status = "locked"
        yield {"out": out, "status": status}


def _matching_records(scope, entries, records):
    errors = []
    for row in _status_rows(scope, entries, records):
        out, status = row["out"], row["status"]
        if status == "removed":
            errors.append(f"{out}: removed from mona.toml")
        elif status == "unlocked":
            errors.append(f"{out}: no locked digest; run mona lock")
    if errors:
        raise DataError("mona.lock differs from mona.toml:\n  " + "\n  ".join(errors))
    return {out: {"source": entries[out], **records[out]} for out in scope}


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


def _check(args, project, records):
    scope = _scope(args.outputs, records.keys())
    rows = fetcher.check(project, {out: records[out] for out in scope})
    _write_tsv(CHECK_COLUMNS, rows)
    return int(any(row["status"] != "ok" for row in rows))


def _project(args, project):
    lock_path = project / "mona.lock"
    action = args.command
    if action == "check":
        return _check(args, project, _lock_records(_snapshot(lock_path), required=True))

    path = project / "mona.toml"
    before = _snapshot(path)
    if before is None:
        if action != "add":
            raise SpecError(f"missing {path}; run mona init")
        entries = {}
    else:
        try:
            entries = models.loads_manifest(before)
        except SpecError as exc:
            raise SpecError(f"cannot read mona.toml: {exc}") from exc
    if action == "add":
        return _add(args, project, path, before, entries)
    if action == "lock":
        return _lock(args, project, path, before, entries)
    if action == "fetch":
        scope = _scope(args.outputs, entries.keys())
        with _locator() as (locate, retry):
            rows = fetcher.fetch(project, {out: entries[out] for out in scope}, locate=locate, jobs=args.jobs, retry=retry)
        _write_tsv(STATUS_COLUMNS, rows)
        return 0

    scope = _scope(args.outputs, entries.keys()) if action == "restore" and args.outputs else None
    content = _snapshot(lock_path)
    records = _lock_records(content, required=action != "status")
    if scope is None:
        scope = _scope(args.outputs, entries.keys() | records.keys())
    if action == "status":
        rows = list(_status_rows(scope, entries, records))
        _write_tsv(STATUS_COLUMNS, rows)
        return int(args.check and (content is None or any(row["status"] != "locked" for row in rows)))

    selected = _matching_records(scope, entries, records)
    with _locator() as (locate, retry):
        rows = fetcher.restore(project, selected, locate=locate, jobs=args.jobs, retry=retry)
    _write_tsv(STATUS_COLUMNS, rows)
    return 0


def main(argv=None):
    try:
        parser = _parser()
        args = parser.parse_args(argv)
        if args.command == "lock":
            if args.prune and args.outputs:
                parser.error("lock --prune does not accept output paths")
            if args.jobs is not None and not args.fetch:
                parser.error("lock --jobs requires --fetch")
        if args.command == "search":
            return _search(args)
        project = _find_project(args)
        if args.command == "init":
            return _init(project)
        write = args.command in ("fetch", "lock", "restore") or (args.command == "add" and not args.dry_run)
        with fetcher.project_lock(project, write=write):
            return _project(args, project)
    except KeyboardInterrupt as exc:
        if exc.args:
            _diagnostic(exc)
        return 130
    except SpecError as exc:
        _diagnostic(exc)
        return 2
    except (DataError, OSError, httpx.HTTPError) as exc:
        _diagnostic(exc)
        return 1
