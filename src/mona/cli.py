"""Manage reference genomes, annotations, sequencing reads and project input files."""

import argparse
import json
import os
import sys
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path

import httpx
import tomlkit

from . import fetcher, models, operations, planner, providers
from .http import MetadataClient
from .models import DataError, SpecError
from .project import commit as _commit
from .project import lock_fingerprint
from .project import snapshot as _snapshot


def _positive(value):
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a positive integer")


def _literal_selectors(argv):
    """Keep a selector value literal even when it starts with a hyphen."""
    tokens = iter(sys.argv[1:] if argv is None else argv)
    for token in tokens:
        if token == "--":
            yield token
            yield from tokens
            return
        if token in ("--file", "--glob") and (value := next(tokens, None)) is not None:
            token = f"{token}={value}"
        yield token


def _parse_args(argv):
    project_option = argparse.ArgumentParser(prog="mona", add_help=False, allow_abbrev=False)
    project_option.add_argument("--project", metavar="DIR", type=Path, help="use DIR as the project root")
    parser = argparse.ArgumentParser(prog="mona", description=__doc__, allow_abbrev=False, parents=[project_option])
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {version('mona-biodata')}")
    commands = parser.add_subparsers(dest="command", title="commands", required=True)

    def add_command(action, description):
        return commands.add_parser(action, help=description, description=description, allow_abbrev=False,
                                   parents=[project_option])

    add_command("init", "Create an empty mona.toml in the project root.")
    search = add_command("search", "List files from a published archive.")
    search.add_argument("source", metavar="ARCHIVE", help="archive source such as zenodo:1256591 or gencode:46")
    add = add_command("add", "Declare new input files without downloading them.")
    add.add_argument("sources", metavar="SOURCE", nargs="+", help="local path, direct URL, or archive source")
    placement = add.add_mutually_exclusive_group()
    placement.add_argument("--out", metavar="PATH", help="exact output path for a one-file selection")
    placement.add_argument("--out-dir", metavar="DIR", help="output directory retaining relative member paths")
    replace = add_command("replace", "Change the source of an existing input.")
    replace.add_argument("out", metavar="OUT", help="existing project-relative destination path")
    replace.add_argument("source", metavar="SOURCE", help="local, the output path, a direct URL, or an archive source")
    replace.add_argument("--verify", action="store_true", help="verify source bytes against mona.lock before editing")
    replace.set_defaults(out_dir=None)
    for command in (search, add, replace):
        repeatable = " (repeatable)" if command is not replace else ""
        command.add_argument("--file", dest="files", action="append", default=[], metavar="PATH",
                             help="select an exact archive file path" + repeatable)
        command.add_argument("--glob", dest="globs", action="append", default=[], metavar="PATTERN",
                             help="match an archive path or basename with a case-sensitive glob" + repeatable)
    for command in (add, replace):
        command.add_argument("--checksum", metavar="ALGO:HEX", help="expected MD5 or SHA-256 for one direct URL")
        command.add_argument("--dry-run", action="store_true", help="report changes without writing mona.toml")

    sync = add_command("sync", "Acquire missing inputs and verify or record their digests.")
    mode = sync.add_mutually_exclusive_group()
    mode.add_argument("--locked", dest="mode", action="store_const", const="locked",
                      help="require matching lock records for the selected inputs")
    mode.add_argument("--update", dest="mode", action="store_const", const="update",
                      help="measure selected inputs and update their lock records")
    mode.add_argument("--prune", dest="mode", action="store_const", const="prune",
                      help="drop undeclared lock records without reading data files")
    sync.add_argument("--from", dest="from_dir", type=Path, metavar="DIR",
                      help="restore missing files from DIR with --locked")
    sync.add_argument("--jobs", type=_positive, metavar="N", help="maximum simultaneous transfers (default: 4)")
    check = add_command("check", "Verify the local files in mona.lock offline.")
    check.add_argument("--manifest", action="store_true",
                       help="compare mona.toml and mona.lock paths without opening data files")
    for command in (sync, check):
        command.add_argument("outputs", nargs="*", metavar="OUT",
                             help="project-relative output paths or directory prefixes ending in /")

    # Extract the global option without splitting a command's variadic operands.
    project_args, command_args = project_option.parse_known_args(_literal_selectors(argv))
    args = parser.parse_args(command_args)
    args.project = project_args.project
    if args.command == "sync":
        if args.from_dir is not None:
            if args.mode != "locked":
                raise SpecError("sync --from requires --locked")
            args.from_dir = args.from_dir.absolute()
        if args.mode == "prune" and (args.outputs or args.jobs is not None):
            parser.error("sync --prune does not accept output paths or --jobs")
    return args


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
    if args.project is not None:
        _find_project(args)
    source = planner.parse_source(args.source)
    if source.kind in ("local", "url"):
        raise SpecError("search requires an archive source")
    with MetadataClient() as metadata:
        client = providers.ProviderClient(metadata)
        columns, rows, incomplete = planner.search_archive(
            source, client=client, files=args.files, globs=args.globs, diagnostic=_diagnostic,
        )
    _write_tsv(columns, rows)
    return 2 if incomplete else 0


def _find_project(args):
    if args.project is not None:
        error = f"project directory does not exist or is not a directory: {args.project}"
        try:
            project = args.project.resolve()
            if project.is_dir():
                return project
        except (OSError, RuntimeError) as exc:
            raise SpecError(error) from exc
        raise SpecError(error)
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
    filename = "mona.lock" if args.command == "check" and not args.manifest else "mona.toml"
    command = "mona sync" if filename == "mona.lock" else "mona init"
    raise SpecError(f"no {filename} in this directory or its parents; run {command}")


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


def _validate_author_options(args, sources):
    if (args.files or args.globs) and (len(sources) != 1 or sources[0].kind in ("local", "url")):
        raise SpecError("--file and --glob require a single archive source")
    if args.checksum is not None and (len(sources) != 1 or sources[0].kind != "url"):
        raise SpecError("--checksum requires a single direct URL")
    if args.command == "replace":
        if len(args.files) > 1 or len(args.globs) > 1:
            raise SpecError("replace accepts at most one --file and one --glob")
    else:
        if (args.out is not None or args.out_dir is not None) and any(source.kind == "local" for source in sources):
            raise SpecError("local inputs use their supplied paths, without --out or --out-dir")
        if args.out is not None and len(sources) != 1:
            raise SpecError("--out requires a one-file selection")


def _expand_inputs(args, sources):
    with ExitStack() as stack:
        client = None
        expanded = []
        for source in sources:
            if source.kind not in ("local", "url") and client is None:
                client = providers.ProviderClient(stack.enter_context(MetadataClient()))
            expanded.extend(planner.expand_source(
                source, client=client, files=args.files, globs=args.globs, out=args.out,
                out_dir=args.out_dir, checksum=args.checksum, diagnostic=_diagnostic,
            ))
    return models.validate_entries(expanded)


def _add(args, project, existing):
    sources = [planner.parse_source(value) for value in args.sources]
    _validate_author_options(args, sources)
    requested = _expand_inputs(args, sources)
    if duplicate := existing.keys() & requested.keys():
        out = min(duplicate)
        raise SpecError(f"{out}: an input already declares this destination; use mona replace to change its source")
    models.validate_destinations(existing | requested, project=project)
    for out in requested:
        models.validate_placement(project, out)
    return requested


def _replace(args, existing, lock_path):
    if args.out not in existing:
        raise SpecError(f"unknown output path: {args.out!r}")
    source = planner.parse_source(args.source)
    _validate_author_options(args, [source])
    if source.kind == "local":
        if args.verify:
            raise SpecError("replace --verify requires a remote source")
        if source.value not in ("local", args.out):
            raise SpecError(f"{args.out}: a local replacement must be 'local' or the output path itself")
        return {args.out: {"kind": "local"}}, None
    if not args.verify:
        return _expand_inputs(args, [source]), None

    try:
        lock_before = lock_fingerprint(lock_path)
    except OSError as exc:
        raise SpecError(f"cannot read mona.lock: {exc}") from exc
    _, records = operations._lock(lock_path, required=True)
    operations._require_matching_records((args.out,), existing, records)
    requested = _expand_inputs(args, [source])
    with operations._locator() as (locate, retry):
        fetcher.verify(requested[args.out], records[args.out], locate=locate, retry=retry)
    return requested, lock_before


def _author(args, project):
    path = project / "mona.toml"
    lock_path = project / "mona.lock"
    before = _snapshot(path)
    if before is None:
        if args.command == "replace":
            raise SpecError(f"missing {path}; run mona init")
        existing = {}
    else:
        try:
            existing = models.loads_manifest(before)
        except SpecError as exc:
            raise SpecError(f"cannot read mona.toml: {exc}") from exc

    lock_before = None
    if args.command == "replace":
        requested, lock_before = _replace(args, existing, lock_path)
        additions = {}
        replacements = {out: source for out, source in requested.items() if existing[out] != source}
    else:
        requested = additions = _add(args, project, existing)
        replacements = {}

    def unchanged():
        return _snapshot(path) == before and (lock_before is None or lock_fingerprint(lock_path) == lock_before)

    if additions or replacements:
        content = _edit_manifest(before, additions, replacements)
        if models.loads_manifest(content) != existing | requested:
            raise DataError("edited mona.toml does not match the intended declarations")
        if not args.dry_run:
            _commit(path, content, unchanged=unchanged)
    if (args.dry_run or not (additions or replacements)) and not unchanged():
        raise DataError("project files changed during the command; retry")

    if args.dry_run:
        _write_tsv(("out", "action", "source", "changes"), (
            {"out": out, "action": args.command, "source": json.dumps(requested[out], ensure_ascii=False),
             "changes": _field_changes(existing[out], requested[out]) if out in existing else ""}
            for out in sorted(requested)
        ))
    else:
        _write_tsv(("out",), ({"out": out} for out in sorted(requested)))
    return 0


def main(argv=None):
    try:
        args = _parse_args(argv)
        if args.command == "search":
            return _search(args)
        project = _find_project(args)
        if args.command == "init":
            return _init(project)
        if args.command in ("add", "replace"):
            with fetcher.project_lock(project, write=not args.dry_run):
                return _author(args, project)
        if args.command == "sync":
            with fetcher.project_lock(project, write=True):
                columns, rows, code = operations.sync(
                    project, args.outputs, mode=args.mode, jobs=args.jobs, from_dir=args.from_dir,
                )
        else:
            with fetcher.project_lock(project, write=False):
                columns, rows, code = operations.check(project, args.outputs, manifest=args.manifest)
        _write_tsv(columns, rows)
        return code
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
