"""Command grammar. Ordinary commands use the same adapters as detailed reports."""

from __future__ import annotations

import argparse
import re

from mona.contracts.diagnostics import ErrorCode
from mona.contracts.resolution import PlanOperation
from mona.core.state import PlacementMethod

from .result import error


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse may quote unrecognized user input, including private URLs.
        raise error(
            ErrorCode.INVALID_ARGUMENT,
            "Invalid command arguments. Run mona help or mona help COMMAND.",
        )


def _nonnegative(value: str) -> int:
    result = int(value)
    if not 0 <= result <= 2**53 - 1:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return result


def _positive(value: str) -> int:
    result = _nonnegative(value)
    if result == 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return result


def _append(parser, *flags, **kwargs):
    parser.add_argument(*flags, action="append", default=[], **kwargs)


def _flags(parser, *flags):
    for flag in flags:
        parser.add_argument(f"--{flag}", action="store_true")


def _details(parser):
    parser.add_argument(
        "--details", action="store_true", help="include per-item results"
    )
    parser.add_argument(
        "--limit", type=_positive, help="maximum number of detail rows (default: 100)"
    )
    parser.add_argument(
        "--cursor", help="continue a read-only query or a saved report"
    )


def _scope(parser):
    _append(parser, "--selection", metavar="NAME", help="include a named Selection")
    _append(parser, "--input", metavar="ID|PATH|RUN|REQUEST", help="include an input")
    _append(parser, "--request", metavar="KEY", help="include a declared request")
    _append(parser, "--path", metavar="PATH", help="include a project-relative path")
    _append(parser, "--run", metavar="RUN", help="include an archive Run")
    _append(
        parser,
        "--sample",
        metavar="SAMPLE",
        help="include a logical Sample key or archive Sample",
    )
    _append(
        parser, "--reference-set", metavar="NAME", help="include a ReferenceSet binding"
    )
    _append(
        parser,
        "--exclude-input",
        metavar="ID|PATH|RUN|REQUEST",
        help="exclude an input",
    )
    _append(
        parser, "--exclude-selection", metavar="NAME", help="exclude a named Selection"
    )


def _policy(parser):
    parser.add_argument(
        "--offline", action="store_true", help="forbid external connections"
    )
    parser.add_argument(
        "--max-download-bytes",
        type=_nonnegative,
        metavar="BYTES",
        help="set the payload transfer budget",
    )
    parser.add_argument(
        "--concurrency",
        "--jobs",
        type=_positive,
        default=4,
        help="simultaneous transfers",
    )
    _flags(
        parser,
        "no-download",
        "no-cache",
        "no-cache-write",
        "no-pools",
        "no-copy",
        "allow-content-change",
        "allow-unknown-size",
    )


def _placement(parser):
    parser.add_argument(
        "--target", metavar="DIRECTORY", help="place data under this directory"
    )
    parser.add_argument(
        "--method", choices=tuple(method.value for method in PlacementMethod)
    )
    parser.add_argument(
        "--exact",
        action="store_true",
        help="require the specified paths and verify byte equality",
    )


def _source(parser):
    parser.add_argument("--provider", metavar="NAME")
    parser.add_argument("--distribution", metavar="NAME")
    parser.add_argument("--release", metavar="NAME")
    parser.add_argument("--assembly", metavar="ACCESSION")
    _append(parser, "--member", "--file")
    _append(parser, "--run")
    _append(parser, "--sample")
    _append(parser, "--include", "--glob")
    _append(parser, "--exclude")


def _expected_snapshot(parser, *, multiple=False):
    options = {"action": "append"} if multiple else {}
    parser.add_argument(
        "--expected-snapshot-id", metavar="ID",
        help="require the external Snapshot ID" + (" for each Snapshot in argument order" if multiple else ""),
        **options,
    )


def _snapshot(parser, *, required=False):
    parser.add_argument("snapshot", nargs=None if required else "?", metavar="SNAPSHOT")
    _expected_snapshot(parser)


def _execution(parser, *, snapshot=True, required=False):
    if snapshot:
        _snapshot(parser, required=required)
    _policy(parser)
    _scope(parser)
    _placement(parser)
    _details(parser)
    parser.add_argument(
        "--approval", metavar="ID", help="execute under a saved strict approval"
    )


def _leaf(group, name, description, *, aliases=()):
    parser = group.add_parser(
        name, aliases=aliases, description=description, allow_abbrev=False
    )
    parser.set_defaults(action=name)
    return parser


def _group(parser):
    return parser.add_subparsers(dest="action", metavar="ACTION", required=True)


def make_parser():
    parser = Parser(
        prog="mona",
        allow_abbrev=False,
        description="Acquire, pin and restore research inputs.",
        epilog=(
            "Daily commands: search, plan, resolve, pending, resume, update, selection, adopt, "
            "rediscover, release, remove. Research commands: bind, export, capture, snapshot, diff, "
            "upstream, import, publish, verify-public, catalog. Storage commands: "
            "inventory, register, rebuild, cache, pool. Use report for saved results. "
            "Run mona help COMMAND for options."
        ),
    )
    parser.add_argument(
        "--json", action="store_true", help="emit one mona.cli/1 result"
    )
    parser.add_argument(
        "--save-report", metavar="FILE", help="save the complete operation result"
    )
    parser.add_argument(
        "--project", metavar="DIRECTORY", help="use this project directory"
    )
    parser.add_argument(
        "--version", "-V", action="store_true", help="show the installed version"
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    def cmd(name, description, *, basic=False, aliases=()):
        options = {"help": description} if basic else {}
        result = commands.add_parser(
            name,
            aliases=aliases,
            description=description,
            allow_abbrev=False,
            **options,
        )
        result.set_defaults(command=name)
        return result

    init = cmd("init", "Start a research data project.", basic=True)
    init.add_argument("directory", nargs="?", metavar="DIRECTORY")
    help_command = cmd("help", "Show command help.")
    help_command.add_argument("topic", nargs="*")
    add = cmd("add", "Declare a data source or archive accession.", basic=True)
    add.add_argument("sources", nargs="+", metavar="SOURCE")
    _source(add)
    add.add_argument("--key", metavar="KEY")
    destination = add.add_mutually_exclusive_group()
    destination.add_argument("--output", "--out", metavar="PATH")
    destination.add_argument("--placement", "--out-dir", metavar="DIRECTORY")
    add.add_argument("--sha256")
    add.add_argument("--md5")
    _flags(add, "dry-run")
    search = cmd("search", "List archive distributions using metadata only.")
    search.add_argument("source", metavar="SOURCE")
    _source(search)
    _policy(search)
    _details(search)
    remove = cmd("remove", "Remove declared requests from Intent.")
    remove.add_argument("keys", nargs="+", metavar="KEY")
    _flags(remove, "dry-run")

    for name, aliases, description, basic in (
        (
            "status",
            (),
            "Summarize available inputs, changes, and what to do next.",
            True,
        ),
        ("plan", (), "Estimate resources and review projected effects.", False),
        ("sync", ("get",), "Acquire and pin declared data.", True),
        ("resolve", (), "Adopt the resolved target set for staged acquisition.", False),
        ("resume", (), "Continue acquisition from the adopted target set.", False),
        ("update", (), "Review or apply a revision to the adopted inputs.", False),
        ("restore", (), "Restore data using only a shared Snapshot.", True),
        ("materialize", (), "Place selected data from a Snapshot.", False),
        ("verify", (), "Verify data against its pinned bytes.", True),
        ("upstream", ("inspect-upstream",), "Inspect upstream changes.", False),
    ):
        command = cmd(name, description, basic=basic, aliases=aliases)
        _execution(
            command,
            snapshot=name not in {"sync", "resolve", "resume", "update"},
            required=name in {"restore", "materialize"},
        )
        if name == "plan":
            command.add_argument(
                "--operation",
                choices=(*tuple(item.value for item in PlanOperation), "resume"),
            )
            _flags(command, "approve")
            command.add_argument("--max-additional-storage-bytes", type=_nonnegative)
            command.add_argument("--max-temporary-bytes", type=_nonnegative)
        if name in {"sync", "update", "resume"}:
            _flags(command, "dry-run")
        if name in {"update", "plan"}:
            _append(command, "--rebind", metavar="INPUT")
            _append(command, "--rebind-member", metavar="INPUT=[ACCESSION#]MEMBER")
        if name == "materialize":
            command.set_defaults(require_target=True)
    repair = cmd("repair", "Restore a pinned file and preserve the changed bytes at a named backup path.")
    repair.add_argument("--input", required=True, metavar="ID|PATH|REQUEST")
    repair.add_argument("--backup", required=True, metavar="RELATIVE_PATH")
    repair.add_argument("--source", metavar="FILE", help="use this separately supplied copy of the pinned bytes")
    _policy(repair)
    _details(repair)
    _flags(repair, "dry-run")
    pending = cmd("pending", "Inspect the adopted target set and acquisition progress.")
    _details(pending)
    _scope(pending)
    diff = cmd(
        "diff", "Compare two Snapshots or compare Intent with its current Snapshot."
    )
    diff.add_argument("snapshots", nargs="*", metavar="SNAPSHOT")
    _expected_snapshot(diff, multiple=True)
    diff.add_argument("--target", metavar="DIRECTORY")
    _scope(diff)
    _details(diff)

    selection = cmd("selection", "List and edit named groups of inputs.")
    _details(selection)
    actions = _group(selection)
    _details(_leaf(actions, "list", "List named Selections."))
    _leaf(actions, "show", "Show the members of one Selection.").add_argument("name")
    for action in ("create", "set", "add", "remove", "rename", "delete"):
        leaf = _leaf(actions, action, "Edit a named Selection in Intent.")
        leaf.add_argument("name")
        if action in {"create", "set", "add", "remove"}:
            leaf.add_argument(
                "members",
                nargs="+" if action in {"add", "remove"} else "*",
                metavar="MEMBER",
            )
        if action == "rename":
            leaf.add_argument("new_name")
        _flags(leaf, "dry-run")
    binding = cmd(
        "binding", "Inspect and edit analysis relationships.", aliases=("bind",)
    )
    _details(binding)
    actions = _group(binding)
    _details(_leaf(actions, "list", "List analysis relationships."))
    _leaf(actions, "show", "Show one analysis relationship.").add_argument("name")
    edit = _leaf(actions, "set", "Declare an analysis relationship.")
    edit.add_argument("name")
    edit.add_argument("kind")
    edit.add_argument("children", nargs="+", metavar="ROLE=MEMBER")
    edit.add_argument("--sample-key")
    edit.add_argument("--label")
    _flags(edit, "dry-run")
    edit = _leaf(actions, "delete", "Delete an analysis relationship from Intent.")
    edit.add_argument("name")
    _flags(edit, "dry-run")

    snapshot = cmd("snapshot", "Save or compare shareable data definitions.")
    actions = _group(snapshot)
    create = _leaf(
        actions, "create", "Save a complete definition for the selected inputs."
    )
    create.set_defaults(command="snapshot-create")
    create.add_argument("output")
    create.add_argument("--snapshot", metavar="SNAPSHOT")
    _expected_snapshot(create)
    _scope(create)
    compare = _leaf(actions, "compare", "Compare two Snapshots.")
    compare.set_defaults(command="snapshot-compare")
    compare.add_argument("snapshots", nargs=2, metavar="SNAPSHOT")
    _expected_snapshot(compare, multiple=True)
    _scope(compare)
    _details(compare)
    capture = cmd(
        "capture",
        "Save the analysis inputs, verify their exact placements, and export their listing.",
    )
    capture.add_argument("output", metavar="SNAPSHOT")
    capture.add_argument("--snapshot", metavar="SNAPSHOT")
    _expected_snapshot(capture)
    _scope(capture)
    _policy(capture)
    _placement(capture)
    listing = cmd("list", "Export data and relationships.", aliases=("export",))
    _snapshot(listing)
    _scope(listing)
    _details(listing)
    listing.add_argument("--format", choices=("tsv", "json"))
    listing.add_argument("--table", metavar="TABLE")
    listing.add_argument("--output", metavar="DIRECTORY")
    _flags(listing, "strict")
    rediscover = cmd(
        "rediscover", "Search a directory for bytes matching pinned inputs."
    )
    rediscover.add_argument("directory")
    _scope(rediscover)
    _details(rediscover)
    _policy(rediscover)
    _flags(rediscover, "apply", "adopt-placement")
    release = cmd(
        "release", "Release authorized workspace files while keeping their pins."
    )
    release.add_argument("inputs", nargs="*", metavar="INPUT")
    _scope(release)
    _details(release)
    _flags(release, "dry-run")
    rebuild = cmd("rebuild", "Rebuild local workspace metadata from a Snapshot.")
    _snapshot(rebuild)
    rebuild.add_argument("--target", metavar="DIRECTORY")
    _flags(rebuild, "verify")

    adoption = cmd(
        "adopt",
        "Evaluate evidence for existing research files and explicitly adopt them.",
    )
    adoption.add_argument("path", metavar="PATH")
    _append(adoption, "--metadata", metavar="PATH")
    _append(adoption, "--as-local", metavar="PATH")
    _append(adoption, "--as-public", metavar="PATH")
    _append(adoption, "--column", metavar="FIELD=COLUMN")
    adoption.add_argument(
        "--format",
        choices=(
            "files",
            "csv",
            "tsv",
            "checksums",
            "fetchngs",
            "fetchngs-1",
            "fetchngs-2",
        ),
    )
    adoption.add_argument("--snapshot", metavar="OUTPUT")
    _flags(adoption, "apply", "allow-url-metadata")
    _policy(adoption)
    _details(adoption)
    for name, description in (
        ("import", "Copy a selected data definition by value."),
        (
            "compare-import",
            "Compare local and upstream edits to an imported definition.",
        ),
    ):
        importer = cmd(name, description)
        _snapshot(importer, required=True)
        _scope(importer)
        _policy(importer)
        _details(importer)
        importer.add_argument("--prefix", metavar="PATH")
        importer.add_argument("--git", metavar="REF")
        importer.add_argument("--git-path", metavar="PATH")
        importer.add_argument("--compare", metavar="IMPORT_ID")
        _append(importer, "--take-upstream", metavar="KEY")
        _append(importer, "--keep-local", metavar="KEY")
        _flags(importer, "apply", "dry-run")
    publish = cmd("publish", "Validate public Sources for a pinned definition.")
    _snapshot(publish)
    _append(publish, "--rebind", metavar="INPUT=URL|SOURCE_JSON")
    _append(publish, "--redact", metavar="FIELD")
    publish.add_argument("--output", metavar="PATH")
    _scope(publish)
    _policy(publish)
    _details(publish)
    _flags(publish, "apply", "dry-run")
    public = cmd(
        "verify-public", "Independently restore and verify data from public Sources."
    )
    _snapshot(public, required=True)
    public.add_argument("--output", metavar="PATH")
    _policy(public)
    _scope(public)
    _details(public)
    _flags(public, "dry-run")

    inventory = cmd(
        "inventory", "Generate a measured inventory within an explicit file scope."
    )
    inventory.add_argument("directory")
    _append(inventory, "--path", metavar="PATH")
    _flags(inventory, "recursive")
    _details(inventory)
    register = cmd("register", "Index verified files in their existing locations.")
    register.add_argument("paths", nargs="*", metavar="PATH")
    register.add_argument("--root", metavar="DIRECTORY")
    register.add_argument("--list", metavar="FILE")
    register.add_argument("--checksums", metavar="FILE")
    register.add_argument("--metadata", metavar="FILE")
    register.add_argument("--expected-sha256", metavar="DIGEST")
    _flags(register, "public", "dry-run")
    _details(register)
    cache = cmd("cache", "Inspect and maintain the private content cache.")
    actions = _group(cache)
    _leaf(actions, "usage", "Summarize cache usage.", aliases=("status",))
    _leaf(actions, "rebuild", "Rebuild the cache index.")
    for name in ("verify", "remove"):
        command = _leaf(
            actions, name, "Verify or preview removal of named cached content."
        )
        command.add_argument(
            "contents", nargs="*" if name == "verify" else "+", metavar="SHA256:BYTES"
        )
        _details(command)
        if name == "remove":
            _flags(command, "apply")
            _append(command, "--recovery", metavar="PATH")
    pool = cmd("pool", "Configure and maintain shared read-only content stores.")
    actions = _group(pool)
    _details(_leaf(actions, "list", "List configured shared pools."))
    add_pool = _leaf(actions, "add", "Register a shared pool for reuse.")
    add_pool.add_argument("name")
    add_pool.add_argument("directory")
    _flags(add_pool, "trusted")
    for action in ("remove", "verify", "rebuild", "update"):
        command = _leaf(actions, action, "Inspect or maintain a configured pool.")
        command.add_argument("name")
        _details(command)
        if action in {"remove", "update"}:
            _flags(command, "apply")
        if action == "update":
            command.add_argument("paths", nargs="+", metavar="PATH")
    report = cmd("report", "Read a page of the saved result of an operation.")
    report.add_argument("file", metavar="FILE")
    report.add_argument(
        "--section", choices=("diagnostics", "changes", "details"), default="diagnostics"
    )
    _details(report)
    catalog = cmd("catalog", "Browse shareable definitions from the official catalog.")
    actions = _group(catalog)
    catalog_list = _leaf(actions, "list", "List available definitions.")
    _details(catalog_list)
    catalog_list.add_argument("--category")
    _leaf(actions, "show", "Describe a definition.").add_argument("key")
    catalog_snapshot = _leaf(actions, "snapshot", "Save a catalog definition.")
    catalog_snapshot.add_argument("key")
    catalog_snapshot.add_argument("output", nargs="?")
    return parser


def parse_args(parser, argv):
    # Extract common flags anywhere before the argument terminator. This also
    # keeps argparse from splitting variadic operands at a common option.
    common = Parser(add_help=False, allow_abbrev=False)
    common.add_argument("--json", action="store_true")
    common.add_argument("--project")
    common.add_argument("--save-report")
    common.add_argument("--version", "-V", action="store_true")
    common_args, command_args = common.parse_known_args(argv)
    if command_args[:2] == ["import", "compare"]:
        command_args[:2] = ["compare-import"]
    if command_args[:1] == ["help"]:
        command_args = [*command_args[1:], "--help"]
    args = parser.parse_args(command_args)
    for key, value in vars(common_args).items():
        setattr(args, key, value)
    if getattr(args, "require_target", False) and args.target is None:
        parser.error("missing --target")
    return args


def can_page_live(args) -> bool:
    """Only read-only invocations can be repeated to retrieve another page."""
    command = args.command
    action = getattr(args, "action", None)
    draft = getattr(args, "dry_run", False)
    apply = getattr(args, "apply", False)
    if command in {"report", "status", "pending", "verify", "diff", "snapshot-compare",
                   "upstream", "search", "inventory"}:
        return True
    if command == "list":
        return args.output is None and args.format != "tsv"
    if command == "plan":
        return not args.approve
    if command in {"sync", "resume", "update", "release", "repair", "register", "verify-public"}:
        return draft
    if command in {"adopt", "rediscover"}:
        return not apply
    if command in {"import", "compare-import", "publish"}:
        return not apply or draft
    if command in {"binding", "selection"}:
        return action in {"list", "show"} or draft
    if command == "cache":
        # Verification may quarantine a corrupt cached object.
        return action == "usage" or (action == "remove" and not apply)
    if command == "pool":
        return action in {"list", "verify"} or (action in {"update", "remove"} and not apply)
    return command == "catalog" and action in {"list", "show"}


def page_request(args) -> tuple[str, int] | None:
    cursor = getattr(args, "cursor", None)
    if cursor is None:
        return None
    prefix, sep, raw_offset = cursor.rpartition(":")
    if args.command == "report":
        valid_scope = re.fullmatch(rf"report:{args.section}:[0-9a-f]{{64}}", prefix) is not None
    else:
        valid_scope = prefix == args.command
    if not (sep and valid_scope and re.fullmatch(r"[0-9]{1,16}", raw_offset)):
        raise error(ErrorCode.INVALID_ARGUMENT, "Use a detail cursor from this command and section.")
    if args.save_report or not can_page_live(args):
        raise error(
            ErrorCode.INVALID_ARGUMENT,
            "A cursor cannot repeat an operation with effects. Save its original result with "
            "--save-report FILE and page through it with mona report FILE.",
        )
    return prefix, int(raw_offset)
