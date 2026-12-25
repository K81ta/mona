"""Read nf-core/fetchngs 1.x and 2.0 output without changing original files."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from mona.contracts.diagnostics import Diagnostic, ErrorCode, Severity
from mona.contracts.sources import (
    AdapterProbe,
    AdoptionBatch,
    AdoptionEntry,
    AdoptionFormat,
    AdoptionInput,
    AdoptionRelation,
    ChecksumEvidence,
    EvidenceBasis,
    ReadRelation,
    ReadRole,
    RelationBasis,
)
from mona.core.canonical import relative_path
from mona.core.models import Source
from mona.sources.adoption_files import ScopedFiles, adoption_error

from .generic import checksum_record, delimited_rows

_RUN = re.compile(r"[DES]RR[0-9]+")
_EXPERIMENT = re.compile(r"[DES]RX[0-9]+")
_ACCESSION = re.compile(r"[A-Z][A-Z0-9]*[0-9]")
_MD5 = re.compile(r"[0-9a-f]{32}")
_FASTQ = re.compile(r"\.(?:fastq|fq)(?:\.gz)?$", re.IGNORECASE)
_RUN_FASTQ = re.compile(r"(?P<run>[DES]RR[0-9]+)(?:_[1-9][0-9]*)?\.fastq\.gz")
_TECHNICAL = re.compile(r"_(?:[3-9]|[1-9][0-9]+)$")
_ARCHIVE_HOSTS = {"ftp.sra.ebi.ac.uk", "fasp.sra.ebi.ac.uk"}
_COLUMN_GROUPS = (
    ("fastq_1", "fastq_2"),
    ("short_reads_1", "short_reads_2"),
    ("short_reads_fastq_1", "short_reads_fastq_2"),
    ("long_reads", ""),
    ("long_reads_fastq_1", ""),
)
_FETCHNGS_FORMATS = (AdoptionFormat.FETCHNGS_1, AdoptionFormat.FETCHNGS_2)
_EMPTY = {"", "null", "none", "n/a", "na"}
_CONVERTED_METHODS = {"sratools", "sra-tools", "sra_toolkit", "fasterq-dump", "fastq-dump", "sracha", "aws"}
_RECOMPRESSED_METHODS = {"recompressed", "recompress", "recompression", "regzip"}
_RECOMPRESSED_FLAGS = {"yes", "true", "1", "recompressed"}
_BAD_REPORT_STATUS = {"problem", "error"}


def _value(row: dict[str, str], *columns: str) -> str:
    for column in columns:
        value = row.get(column, "").strip()
        if value.lower() not in _EMPTY:
            return value
    return ""


def _accession(row: dict[str, str], pattern: re.Pattern[str], *columns: str) -> str | None:
    return next((value for column in columns if pattern.fullmatch(value := _value(row, column))), None)


def _rows(files: ScopedFiles, relative: str) -> tuple[dict[str, str], ...]:
    data = files.read_text(relative)
    if not data.strip():
        return ()
    return delimited_rows(data, delimiter="," if relative.endswith(".csv") else "\t")


def _list_files(files: ScopedFiles, directory: str) -> tuple[str, ...]:
    return tuple(files.files(directory)) if files.exists(directory) else ()


def _base(files: ScopedFiles, format: AdoptionFormat) -> str:
    if format is AdoptionFormat.FETCHNGS_2 and files.root.name != "ngs" and files.exists("ngs"):
        return "ngs/"
    return ""


def _v2_at_root(files: ScopedFiles) -> bool:
    if files.root.name == "ngs" or files.exists("samplesheet/sample_names_report.tsv"):
        return True
    return any(
        name.endswith(("-run-info.tsv", "-run-mergers.tsv", "/ncbi_lookup.tsv"))
        for name in _list_files(files, "metadata")
    )


def _public_member(value: str, run: str) -> str | None:
    if not value:
        return None
    # ENA report values have no scheme, or use Aspera's host:path syntax.
    url = value.replace("fasp.sra.ebi.ac.uk:/", "fasp.sra.ebi.ac.uk/", 1)
    try:
        parsed = urlsplit(url if "://" in url else f"https://{url}")
        if parsed.hostname not in _ARCHIVE_HOSTS or parsed.username or parsed.password or parsed.query or parsed.fragment:
            return None
        segments = unquote(parsed.path).strip("/").split("/")
        if segments[0:2] != ["vol1", "fastq"] or run not in segments[:-1]:
            return None
        member = relative_path("/".join(segments[segments.index(run) + 1:]))
        return member if _FASTQ.search(member) else None
    except ValueError:
        return None


@dataclass(frozen=True)
class _Member:
    source: Source
    checksum: ChecksumEvidence | None
    index: int
    total: int


def _archive_members(row: dict[str, str], run: str, *, aspera: bool = False) -> tuple[_Member, ...]:
    if aspera:
        links = _value(row, "fastq_aspera")
        if not links:
            return ()
    else:
        links = _value(row, "fastq_ftp", "fastq_galaxy")
    digests = _value(row, "fastq_md5").split(";")
    split_links = links.split(";") if links else [_value(row, "fastq_1"), _value(row, "fastq_2")]
    digests = (
        digests if links and len(digests) == len(split_links)
        else [_value(row, "md5_1"), _value(row, "md5_2")] if not links
        else []
    )
    historical_by_member = {
        member.source.member: member.checksum for member in _archive_members(row, run)
    } if aspera else {}
    members = []
    for i, link in enumerate(split_links):
        if member := _public_member(link.strip(), run):
            raw_md5 = digests[i].strip().lower() if i < len(digests) else ""
            checksum = (
                historical_by_member.get(member) if aspera
                else ChecksumEvidence("md5", raw_md5, EvidenceBasis.HISTORICAL_RECORD) if _MD5.fullmatch(raw_md5)
                else None
            )
            members.append(_Member(Source("ena", run, "ena_fastq", member), checksum, i, len(split_links)))
    return tuple(members)


def _fastq_path(files: ScopedFiles, base: str, value: str) -> str:
    # A published tree can have moved since Nextflow embedded its output path.
    # Rebase only the documented fastq suffix into this tree and never open the old path.
    path = PurePosixPath(value)
    if not _FASTQ.search(path.name) or ".." in path.parts:
        raise adoption_error(ErrorCode.INVALID_PATH, "Invalid FASTQ path in fetchngs metadata")
    if path.is_absolute() or len(path.parts) > 1:
        retained = path.parts[-(3 if base else 2):]
        relative = PurePosixPath(*retained).as_posix()
        expected = base + "fastq/" + path.name
        if relative != expected and not (
            (not path.is_absolute() or files.root.name == "ngs") and path.parts[-2:] == ("fastq", path.name)
        ):
            # Explicit paths from a user-edited sheet remain within the authorized root.
            return files.relative(value, data=True)
    return files.relative(base + "fastq/" + path.name, data=True)


def _filename_role(path: str) -> ReadRole:
    stem = _FASTQ.sub("", Path(path).name)
    if stem.endswith(("_1", "_R1")):
        return ReadRole.R1
    if stem.endswith(("_2", "_R2")):
        return ReadRole.R2
    if _TECHNICAL.search(stem):
        return ReadRole.TECHNICAL
    return ReadRole.UNKNOWN


def _by_run(rows: tuple[dict[str, str], ...]) -> dict[str, tuple[dict[str, str], ...]]:
    indexed = defaultdict(list)
    for row in rows:
        if run := _accession(row, _RUN, "run_accession", "run", "accession"):
            indexed[run].append(row)
    return {key: tuple(group) for key, group in indexed.items()}


def _mapped_sheet(
    rows: tuple[dict[str, str], ...],
    mappings: tuple[dict[str, str], ...],
) -> tuple[dict[str, str], ...]:
    # id_mappings.csv can contain several rows per display label. Fill a
    # missing accession only when the metadata identifies exactly one Run.
    index = defaultdict(list)
    for mapping in mappings:
        if sample := _value(mapping, "sample"):
            index[sample].append(mapping)
    result = []
    for row in rows:
        proposed = index.get(_value(row, "sample"), ())
        runs = {_accession(mapping, _RUN, "run_accession", "run") for mapping in proposed}
        if _accession(row, _RUN, "run_accession", "run", "accession") is None and len(runs) == 1 and None not in runs:
            row = {**row, "run_accession": next(iter(runs))}
        result.append(row)
    return tuple(result)


def _known_fastq_paths(files: ScopedFiles, base: str, row: dict[str, str]) -> tuple[tuple[str, int, bool], ...]:
    for first, second in _COLUMN_GROUPS:
        values = (_value(row, first), _value(row, second) if second else "")
        if values[0] or values[1]:
            return tuple(
                (_fastq_path(files, base, value), index, bool(values[1]))
                for index, value in enumerate(values) if value
            )
    return ()


def _run_settings(files: ScopedFiles, base: str) -> dict:
    for name in dict.fromkeys(("pipeline_info/params.json", base + "pipeline_info/params.json")):
        if not files.exists(name):
            continue
        try:
            settings = json.loads(files.read_text(name))
        except json.JSONDecodeError:
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Malformed fetchngs pipeline parameters") from None
        if not isinstance(settings, dict):
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Malformed fetchngs pipeline parameters")
        return settings
    return {}


def _sidecars(files: ScopedFiles, base: str) -> dict[str, tuple[ChecksumEvidence, ...]]:
    indexed = defaultdict(list)
    for path in _list_files(files, base + "fastq/md5"):
        if not path.endswith(".md5"):
            continue
        for line in files.read_text(path).splitlines():
            if not line.strip():
                continue
            record = checksum_record(line)
            if record is None and _MD5.fullmatch(raw := line.strip().lower()):
                record = (ChecksumEvidence("md5", raw, EvidenceBasis.HISTORICAL_RECORD), Path(path).name[:-4])
            if record is None or record[0].algorithm != "md5":
                raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Malformed fetchngs MD5 sidecar")
            evidence, named = record
            indexed[_fastq_path(files, base, named)].append(evidence)
    return {key: tuple(found) for key, found in indexed.items()}


def _merged_rows(files: ScopedFiles, base: str, reports: tuple[str, ...]) -> dict[str, AdoptionEntry]:
    found = {}
    for report in reports:
        for row in _rows(files, report):
            accession = _accession(row, _ACCESSION, "accession", "experiment_accession", "sample_accession")
            mates = tuple(tuple(filter(None, _value(row, role).split(";"))) for role in ("r1", "r2"))
            if not accession or not mates[0]:
                continue
            paired = len(mates[0]) == len(mates[1])
            suffixes = ("_R1.fastq.gz", "_R2.fastq.gz") if paired else (".fastq.gz",)
            for index, suffix in enumerate(suffixes):
                path = _fastq_path(files, base, accession + suffix)
                role = (ReadRole.R1, ReadRole.R2)[index] if paired else ReadRole.SINGLE
                original_names = tuple(dict.fromkeys(Path(name).name for name in mates[index]))
                candidate = _RUN_FASTQ.fullmatch(original_names[0]) if len(original_names) == 1 else None
                run = candidate["run"] if candidate else None
                sources = (Source("ena", run, "ena_fastq", original_names[0]),) if run else ()
                diagnostics = ()
                if len(original_names) > 1:
                    relation = AdoptionRelation.MERGED
                    diagnostics = (
                        Diagnostic(ErrorCode.LOCAL_CONTENT_REQUIRED, "fastq-dl records a combined FASTQ", Severity.INFO),
                    )
                else:
                    relation = AdoptionRelation.UNDETERMINED if sources else AdoptionRelation.INSUFFICIENT_METADATA
                found[path] = AdoptionEntry(
                    path, relation, sources,
                    reads=ReadRelation(
                        experiment=accession if _EXPERIMENT.fullmatch(accession) else None,
                        archive_sample=accession if re.match(r"(?:[DES]RS|SAM)", accession) else None,
                        run=run,
                        role=role,
                        basis=RelationBasis.ARCHIVE_METADATA,
                    ),
                    diagnostics=diagnostics,
                )
    return found


def _download_method(row: dict[str, str], settings: dict) -> str:
    declared = _value(row, "download_method", "method", "download_tool") or settings.get("download_method", "")
    return declared.lower() if isinstance(declared, str) else ""


def _transformation(
    row: dict[str, str], settings: dict, method: str, *, has_metadata: bool,
) -> AdoptionRelation | None:
    chosen = method
    if _value(row, "recompressed", "recompress").lower() in _RECOMPRESSED_FLAGS or chosen in _RECOMPRESSED_METHODS:
        return AdoptionRelation.RECOMPRESSED
    if chosen in _CONVERTED_METHODS:
        return AdoptionRelation.CONVERTED
    if (
        has_metadata
        and "fastq_ftp" in row
        and not _value(row, "fastq_ftp", "fastq_aspera", "fastq_galaxy")
        and chosen in {"", "ftp", "aspera", "fastq-dl"}
        and settings.get("skip_download") is not True
        and settings.get("skip_fastq_download") is not True
    ):
        return AdoptionRelation.CONVERTED
    return None


def _find_members(
    row: dict[str, str], run: str, path: str, index: int | None, method: str,
) -> tuple[_Member, ...]:
    ftp = _archive_members(row, run)
    aspera = _archive_members(row, run, aspera=True)
    if method == "fastq-dl":
        # fastq-dl selects a representation itself. Treat its output
        # basename as a hint unless its own report identifies the member.
        return (*ftp, *aspera)
    else:
        ftp_selected = (
            member for member in ftp
            if member.index >= max(0, member.total - 2)
            and (index is None or member.index - max(0, member.total - 2) == index)
        )
        aspera_selected = (
            member for member in aspera if member.index < 2 and (index is None or member.index == index)
        )
        if method == "aspera" and _value(row, "fastq_aspera"):
            options = tuple(aspera_selected)
        elif method == "" or method not in {"ftp", "aspera", *_CONVERTED_METHODS, *_RECOMPRESSED_METHODS}:
            # Missing method information cannot distinguish the FTP and
            # Aspera ordering when their file lists differ.
            options = (*ftp_selected, *aspera_selected)
        else:
            options = tuple(ftp_selected)
    if index is not None and method != "fastq-dl":
        # The archive input slot precedes the final name chosen by Nextflow.
        return options
    matching_names = tuple(member for member in options if Path(member.source.member or "").name == Path(path).name)
    return matching_names or options


def _make_entry(
    path: str,
    row: dict[str, str],
    records: tuple[dict[str, str], ...],
    md5: tuple[ChecksumEvidence, ...],
    settings: dict,
    *,
    run: str,
    index: int | None = None,
    paired: bool = False,
    sheet_position: bool = False,
) -> AdoptionEntry:
    records = records or (row,)
    combined = {}
    for record in (*records, row):
        for key, value in record.items():
            if value or key not in combined:
                combined[key] = value
    method = _download_method(combined, settings)
    # Formatted tables and samplesheets can omit Aspera links. Use the merged
    # row's known transport availability while retaining individual candidate rows.
    archive = tuple(
        member for record in (*records, combined)
        if method != "aspera" or not _value(combined, "fastq_aspera") or _value(record, "fastq_aspera")
        for member in _find_members(record, run, path, index, method)
    )
    transformation = _transformation(
        combined, settings, method, has_metadata=bool(archive or combined.get("experiment_accession")),
    )
    inferred = _filename_role(path)
    if index is not None:
        role = (ReadRole.R1, ReadRole.R2)[index] if paired else (
            ReadRole.SINGLE if _value(combined, "library_layout").upper() == "SINGLE" else ReadRole.UNKNOWN
        )
        basis = RelationBasis.ARCHIVE_METADATA if sheet_position else RelationBasis.FILENAME_INFERENCE
    else:
        role = inferred
        basis = RelationBasis.FILENAME_INFERENCE if inferred is not ReadRole.UNKNOWN else RelationBasis.UNKNOWN
    if role is ReadRole.TECHNICAL and transformation is None:
        # The final two archive FASTQs never establish the origin of a third output.
        archive = ()
    experiment = _accession(combined, _EXPERIMENT, "experiment_accession", "experiment")
    reads = ReadRelation(
        archive_sample=_accession(combined, _ACCESSION, "sample_accession", "secondary_sample_accession"),
        geo_sample=_accession(combined, re.compile(r"GSM[0-9]+"), "geo_sample"),
        geo_series=_accession(combined, re.compile(r"GSE[0-9]+"), "geo_series"),
        experiment=experiment,
        run=run,
        role=role,
        basis=basis,
    )
    return AdoptionEntry(
        path,
        transformation or (AdoptionRelation.UNDETERMINED if archive else AdoptionRelation.INSUFFICIENT_METADATA),
        tuple(dict.fromkeys(item.source for item in archive)),
        tuple(dict.fromkeys((*md5, *(item.checksum for item in archive if item.checksum is not None)))),
        reads=reads,
    )


def _named_matches(
    found: tuple[str, ...],
    runinfo: dict[str, tuple[dict[str, str], ...]],
    sheet: dict[str, tuple[dict[str, str], ...]],
    names: dict[str, tuple[dict[str, str], ...]],
) -> dict[str, list[tuple[str, dict[str, str], int | None, bool]]]:
    indexed: dict[str, list[tuple[str, dict[str, str], int | None, bool]]] = defaultdict(list)
    prefixes = defaultdict(list)
    for run in set(runinfo) | set(sheet) | set(names):
        for row in (*runinfo.get(run, ()), *sheet.get(run, ()), *names.get(run, ())):
            experiment = _accession(row, _EXPERIMENT, "experiment_accession", "experiment")
            if experiment:
                prefixes[f"{experiment}_{run}"].append((run, row))
            name = _value(row, "name")
            if name and _value(row, "status").lower() not in _BAD_REPORT_STATUS:
                prefixes[name].append((run, row))
            prefixes[run].append((run, row))
    for path in found:
        stem = _FASTQ.sub("", Path(path).name)
        full_matches = prefixes.get(stem, ())
        stem_prefix, separator, mate = stem.rpartition("_")
        inferred = int(mate) - 1 if separator and mate in {"1", "2"} else None
        suffix_matches = prefixes.get(stem_prefix, ()) if separator and mate.isdecimal() else ()
        for run, row in full_matches or suffix_matches:
            indexed[path].append((run, row, inferred if not full_matches else None, bool(suffix_matches and inferred is not None)))
    return indexed


class FetchngsAdapter:
    """Recognize either published layout and emit metadata-only adoption entries."""

    def probe(self, request: AdoptionInput) -> AdapterProbe:
        files = ScopedFiles(request.root)
        formats = []
        explicit = tuple(files.relative(path) for path in request.metadata_files)
        if explicit and not all(
            re.search(r"(?:^|/)(?:samplesheet.csv|sample_names_report.tsv|id_mappings.csv|params.json|[^/]+\.runinfo(?:_ftp)?\.tsv|[^/]+-run-(?:info|mergers)\.tsv|[^/]+\.md5)$", p)
            for p in explicit
        ):
            return AdapterProbe(())
        standalone_v2 = _v2_at_root(files)
        for format in _FETCHNGS_FORMATS:
            if format is AdoptionFormat.FETCHNGS_1 and standalone_v2:
                continue
            base = _base(files, format)
            if format is AdoptionFormat.FETCHNGS_2 and not base and not standalone_v2:
                continue
            if files.exists(base + "samplesheet/samplesheet.csv") or (
                files.exists(base + "fastq")
                and any(".runinfo" in name or name.endswith("-run-info.tsv") for name in _list_files(files, base + "metadata"))
            ):
                formats.append(format)
        return AdapterProbe(tuple(formats))

    def scan(self, request: AdoptionInput, *, format: AdoptionFormat) -> AdoptionBatch:
        if format not in _FETCHNGS_FORMATS or request.column_mapping:
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Unsupported fetchngs input format or column mapping")
        files = ScopedFiles(request.root)
        base = _base(files, format)
        sheet_path = base + "samplesheet/samplesheet.csv"
        mappings_path = base + "samplesheet/id_mappings.csv"
        names_path = base + "samplesheet/sample_names_report.tsv"
        metadata = _list_files(files, base + "metadata")
        # Parse user-supplied metadata only within the authorized layout.
        extra = tuple(files.relative(path) for path in request.metadata_files)
        all_metadata = tuple(dict.fromkeys((*metadata, *extra)))
        metadata_rows = tuple(
            row for name in all_metadata
            if name.endswith((".runinfo.tsv", ".runinfo_ftp.tsv", "-run-info.tsv", "/ncbi_lookup.tsv"))
            for row in _rows(files, name)
        )
        sheet_files = tuple(dict.fromkeys((sheet_path, *(p for p in extra if p.endswith("/samplesheet.csv")))))
        mapping_files = tuple(dict.fromkeys((mappings_path, *(p for p in extra if p.endswith("/id_mappings.csv")))))
        names_files = tuple(dict.fromkeys((names_path, *(p for p in extra if p.endswith("/sample_names_report.tsv")))))
        sheet_rows = _mapped_sheet(
            tuple(row for name in sheet_files if files.exists(name) for row in _rows(files, name)),
            tuple(row for name in mapping_files if files.exists(name) for row in _rows(files, name)),
        )
        names_rows = tuple(row for name in names_files if files.exists(name) for row in _rows(files, name))
        sheet, names, runinfo = _by_run(sheet_rows), _by_run(names_rows), _by_run(metadata_rows)
        settings = _run_settings(files, base)
        md5 = _sidecars(files, base)
        merged = _merged_rows(files, base, tuple(name for name in all_metadata if name.endswith("-run-mergers.tsv")))
        seen_paths = tuple(
            path for path in _list_files(files, base + "fastq")
            if not path.startswith(base + "fastq/md5/") and _FASTQ.search(path)
        )
        entries = self._entries(files, base, sheet, runinfo, names, seen_paths, md5, settings, merged)
        sheet_paths = {path for row in sheet_rows for path, _, _ in _known_fastq_paths(files, base, row)}
        for path in set(seen_paths).union(sheet_paths, md5, merged).difference(entries):
            entries[path] = [AdoptionEntry(path, AdoptionRelation.INSUFFICIENT_METADATA, declared_checksums=md5.get(path, ()))]
        if request.files:
            scoped = set()
            for path in request.files:
                scoped.update(files.files(files.relative(path, data=True)))
            missing = scoped.difference(entries)
            for path in missing:
                entries[path] = [AdoptionEntry(path, AdoptionRelation.INSUFFICIENT_METADATA)]
            entries = {path: entries[path] for path in scoped}
        if not entries and not sheet_rows and not metadata_rows:
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "The selected fetchngs layout contains no sequencing data")
        return AdoptionBatch(tuple(entry for path in sorted(entries) for entry in entries[path]))

    @staticmethod
    def _entries(files, base, sheet, runinfo, names, seen_paths, md5, settings, merged):
        entries = defaultdict(list)
        for path, entry in merged.items():
            entries[path].append(entry)
        for run, rows in sheet.items():
            for row in rows:
                for path, index, paired in _known_fastq_paths(files, base, row):
                    if path not in merged:
                        related = (*runinfo.get(run, ()), row)
                        entries[path].append(_make_entry(
                            path, row, related, md5.get(path, ()), settings, run=run, index=index, paired=paired, sheet_position=True,
                        ))
        for path, candidates in _named_matches(seen_paths, runinfo, sheet, names).items():
            if path in entries:
                continue
            for run, row, index, paired in candidates:
                entries[path].append(_make_entry(
                    path, row, (*runinfo.get(run, ()), *sheet.get(run, ())),
                    md5.get(path, ()), settings, run=run, index=index, paired=paired,
                ))
        return entries
