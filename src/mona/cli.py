"""Manage reference genomes, annotations, sequencing reads and project input files."""

import argparse
import os
import stat
import sys
import tempfile
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path
from threading import Lock

import httpx
import tomlkit

from . import fetcher, models, planner, providers
from .http import MetadataClient
from .models import DataError, SpecError

REFERENCE_COLUMNS = ("provider", "species", "taxon", "assembly", "release", "annotation", "format", "file")
READ_COLUMNS = ("accession", "run", "experiment", "sample", "geo_sample", "archive", "format", "file",
                "size_bytes", "checksum", "status")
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
    commands = parser.add_subparsers(dest="command", title="commands", required=True)
    commands.add_parser("init", help="create an empty mona.toml in this directory", allow_abbrev=False)
    for action, description in (("search", "search published catalogs"),
                                ("add", "declare concrete input files without downloading them")):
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
            local = categories.add_parser("local", help="declare independently supplied project files", allow_abbrev=False)
            local.add_argument("paths", nargs="+", metavar="PATH", help="path relative to the project directory")
            for sub in (ref, seq, url):
                sub.add_argument("--name", metavar="NAME", help="name to use in the generated destination directory")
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
        seq.add_argument("--format", choices=models.READ_FORMATS, default="ena_fastq",
                         help="archive distribution (default: ena_fastq)")

    description = "Measure the declared files in place and write mona.lock."
    commands.add_parser("lock", help=description, description=description, allow_abbrev=False)
    description = "Restore locked files and obtain newly declared files."
    install = commands.add_parser("install", help=description, description=description, allow_abbrev=False)
    modes = install.add_mutually_exclusive_group()
    modes.add_argument("--from-manifest", action="append", metavar="OUT",
                       help="use the declaration at this output path regardless of its lock record")
    modes.add_argument("--verify-source", action="store_true", help="retrieve and verify locked remote files without saving them")
    install.add_argument("--only", action="append", metavar="OUT", help="select an output path (repeatable)")
    install.add_argument("--jobs", type=_positive, default=4, metavar="N", help="maximum simultaneous transfers (default: 4)")
    description = "Verify the files in mona.lock offline."
    check = commands.add_parser("check", help=description, description=description, allow_abbrev=False)
    check.add_argument("--only", action="append", metavar="OUT", help="select a locked output path (repeatable)")
    return parser, install


def _spec(args):
    if args.category == "local":
        return {"paths": args.paths}
    fields = {
        "reference": ("provider", "assembly", "species", "taxon", "release", "annotation", "format", "files"),
        "reads": ("accession", "format"),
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
        else:
            rows, diagnostics, _ = client.search_reads(args.accession, args.format)
            columns = READ_COLUMNS
    _write_tsv(columns, rows)
    for message in diagnostics:
        _diagnostic(message)
    return 0


def _find_project(filename, *, create=False, also=()):
    cwd = Path.cwd()
    for candidate in (cwd, *cwd.parents):
        if any(os.path.lexists(candidate / marker) for marker in (filename, *also)):
            return candidate
    if create:
        return cwd
    command = "mona lock" if filename == "mona.lock" else "mona init"
    raise SpecError(f"no {filename} in this directory or its parents; run {command}")


def _snapshot(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        if os.path.lexists(path):
            raise
        return None


def _fingerprint(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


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


def _init():
    project = Path.cwd()
    path = project / "mona.toml"
    with fetcher.project_lock(project, write=True):
        if os.path.lexists(path):
            _diagnostic(f"{path} already exists")
            return 0
        doc = _new_manifest(tomlkit.array())
        _commit(path, tomlkit.dumps(doc), unchanged=lambda: not os.path.lexists(path))
    _diagnostic(f"created {path}")
    return 0


def _rows(entries):
    return ({"out": out, "source": source} for out, source in entries.items())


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


def _append_entries(content, entries):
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
    for out, source in entries.items():
        entry = tomlkit.inline_table() if inline else tomlkit.table()
        source_table = tomlkit.inline_table()
        source_table.update(source)
        entry.add("out", out)
        entry.add("source", source_table)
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
            out=getattr(args, "out", None), out_dir=getattr(args, "out_dir", None), name=getattr(args, "name", None),
        )
    requested = models.validate_entries(expanded, project=project)
    additions = {}
    for out, source in requested.items():
        if out in existing:
            if existing[out] != source:
                changes = _field_changes(existing[out], source)
                raise SpecError(f"{out}: an input already declares a different source ({changes}); edit mona.toml to change it")
        else:
            additions[out] = source
    def unchanged():
        return _snapshot(path) == before

    if additions:
        models.validate_entries(_rows(existing | additions), project=project)
        content = _append_entries(before, additions)
        models.loads_manifest(content)
        _commit(path, content, unchanged=unchanged)
    elif not unchanged():
        raise DataError("project files changed during the command; retry")
    _write_tsv(("out",), _rows(requested))
    return 0


def _lock(project, manifest_path, manifest_bytes, entries):
    path = project / "mona.lock"
    before = _fingerprint(path)
    records = {}
    for out in sorted(entries):
        try:
            size, digest = fetcher.measure(project, out)
        except FileNotFoundError as exc:
            raise DataError(f"{out}: missing input file") from exc
        except OSError as exc:
            raise DataError(f"{out}: cannot read input file: {exc}") from exc
        records[out] = {"source": entries[out], "size_bytes": size, "sha256": digest}
    _commit(path, models.serialize_lock(records),
            unchanged=lambda: _snapshot(manifest_path) == manifest_bytes and _fingerprint(path) == before)
    _write_tsv(("out", "size_bytes", "sha256"), (dict(out=out, **record) for out, record in records.items()))
    return 0


def _selected(entries, only, filename):
    if only is None:
        return entries
    unknown = sorted(set(only) - entries.keys())
    if unknown:
        raise SpecError(f"not declared in {filename}: {', '.join(map(repr, unknown))}")
    return {out: entries[out] for out in sorted(set(only))}


def _read_lock(project, *, required=False):
    if (content := _snapshot(project / "mona.lock")) is None:
        if required:
            raise SpecError("missing mona.lock; run mona lock")
        return {}
    try:
        # Only validate the recorded paths lexically. In particular, an offline
        # check must not inspect files excluded by --only.
        return models.loads_lock(content)
    except SpecError as exc:
        raise SpecError(f"cannot read mona.lock: {exc}") from exc


def _install(args, project, entries):
    if args.from_manifest:
        selected = _selected(entries, args.from_manifest, "mona.toml")
        locked = {}
        _diagnostic(f"{args.from_manifest[0]}: using mona.toml without consulting mona.lock")
    else:
        selected = _selected(entries, args.only, "mona.toml")
        locked = _read_lock(project)
        if args.verify_source:
            errors = []
            for out, source in sorted(selected.items()):
                record = locked.get(out)
                if source["kind"] == "local":
                    errors.append(f"{out}: local input has no remote source to verify")
                elif record is None:
                    errors.append(f"{out}: no locked digest; run mona lock before verifying the source")
                elif record["source"] != source:
                    errors.append(f"{out}: locked source differs ({_field_changes(record['source'], source)})")
            if errors:
                raise DataError("cannot verify selected sources:\n  " + "\n  ".join(errors))
        else:
            stale = []
            for out, record in sorted(locked.items()):
                if out not in entries:
                    stale.append(f"{out}: removed from mona.toml")
                elif record["source"] != entries[out]:
                    stale.append(f"{out}: locked source differs ({_field_changes(record['source'], entries[out])})")
            if stale:
                raise DataError("mona.lock differs from mona.toml:\n  " + "\n  ".join(stale)
                                + "\nRun mona lock with the desired files in place. If a changed file is missing, "
                                "use mona install --from-manifest OUT first.")
            for out in sorted(selected.keys() - locked.keys()):
                _diagnostic(f"{out}: no locked digest; using mona.toml")
    with ExitStack() as stack:
        client = None
        location_lock = Lock()

        def locate(source):
            nonlocal client
            if "url" in source:
                return source["url"]
            with location_lock:
                if client is None:
                    client = providers.ProviderClient(stack.enter_context(MetadataClient()))
            return client.locate_source(source)

        fetcher.install(project, selected, {out: locked[out] for out in selected if out in locked},
                        locate=locate, verify_source=args.verify_source, jobs=args.jobs)
    return 0


def _check(args):
    project = _find_project("mona.lock", also=("mona.toml",))
    selected = _selected(_read_lock(project, required=True), args.only, "mona.lock")
    rows = list(fetcher.check(project, selected))
    _write_tsv(CHECK_COLUMNS, rows)
    return int(any(row["status"] != "ok" for row in rows))


def _project(args):
    project = _find_project("mona.toml", create=args.command == "add")
    path = project / "mona.toml"
    verify_source = getattr(args, "verify_source", False)
    with fetcher.project_lock(project, write=not verify_source):
        before = _snapshot(path)
        if before is None:
            if args.command != "add":
                raise SpecError(f"missing {path}; run mona init")
            entries = {}
        else:
            entries = models.loads_manifest(before, project=None if verify_source else project)
        if args.command == "add":
            return _add(args, project, path, before, entries)
        if args.command == "lock":
            return _lock(project, path, before, entries)
        return _install(args, project, entries)


def main(argv=None):
    try:
        parser, install = _parser()
        args = parser.parse_args(argv)
        if args.command == "search":
            return _search(args)
        if args.command == "init":
            return _init()
        if args.command == "check":
            return _check(args)
        if args.command == "install" and args.from_manifest:
            if len(args.from_manifest) != 1:
                install.error("--from-manifest requires exactly one output path")
            if args.only is not None:
                install.error("--from-manifest cannot be used with --only")
        return _project(args)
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
