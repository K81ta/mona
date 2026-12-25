"""No-network adapters for filesystem paths, file lists, and tabular inventories."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.sources import (
    AdapterProbe,
    AdoptionBatch,
    AdoptionEntry,
    AdoptionFormat,
    AdoptionInput,
    AdoptionRelation,
    ChecksumEvidence,
    EvidenceBasis,
)
from mona.core.canonical import ValidationError
from mona.core.models import CHECKSUM_LENGTHS, Source
from mona.sources.adoption_files import ScopedFiles, adoption_error

_CHECKSUM = re.compile(r"(?P<digest>[a-fA-F0-9]{32}|[a-fA-F0-9]{40}|[a-fA-F0-9]{64}|[a-fA-F0-9]{128})[ \t]+\*?(?P<path>.+)")
_TAGGED = re.compile(r"(?P<algorithm>MD5|SHA1|SHA256|SHA512) \((?P<path>.+)\) = (?P<digest>[a-fA-F0-9]+)", re.IGNORECASE)
_HEX_LINE = re.compile(r"[a-fA-F0-9]+")
_COLUMNS = ("path", "provider", "accession", "distribution", "member", "url", *CHECKSUM_LENGTHS)
_FILELIST_SUFFIXES = {".txt", ".list", ".paths", ".files"}


def delimited_rows(value: str, *, delimiter: str) -> tuple[dict[str, str], ...]:
    try:
        reader = csv.DictReader(io.StringIO(value, newline=""), delimiter=delimiter, strict=True)
        headers = reader.fieldnames
        if not headers or any(not name for name in headers) or len(set(headers)) != len(headers):
            raise ValueError
        result = []
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError
            result.append(dict(row))
        return tuple(result)
    except (ValueError, csv.Error):
        raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Malformed delimited adoption metadata") from None


def checksum_record(value: str) -> tuple[ChecksumEvidence, str] | None:
    match = _TAGGED.fullmatch(value) or _CHECKSUM.fullmatch(value)
    if match is None:
        return None
    checksum = match["digest"].lower()
    algorithms = {width: name for name, width in CHECKSUM_LENGTHS.items()}
    algorithm = match.groupdict().get("algorithm") or algorithms.get(len(checksum))
    if algorithm is None:
        return None
    try:
        parsed = ChecksumEvidence(algorithm.lower(), checksum, EvidenceBasis.HISTORICAL_RECORD)
    except ValidationError:
        return None
    return parsed, match["path"]


def _metadata(request: AdoptionInput, files: ScopedFiles) -> tuple[str, ...]:
    return tuple(files.relative(path) for path in request.metadata_files)


def _contents(files: ScopedFiles, paths: tuple[Path, ...], metadata: tuple[str, ...]) -> tuple[str, ...]:
    found = set()
    if paths:
        for path in paths:
            relative = files.relative(path, data=True)
            try:
                found.update(files.files(relative))
            except OperationError as exc:
                if exc.diagnostic.code is not ErrorCode.CONTENT_MISSING:
                    raise
                found.add(relative)
    elif not metadata:
        found.update(files.files())
    return tuple(sorted(found.difference(metadata)))


def _entries(paths: tuple[str, ...]) -> tuple[AdoptionEntry, ...]:
    return tuple(AdoptionEntry(path, AdoptionRelation.INSUFFICIENT_METADATA) for path in paths)


class FilesAdapter:
    """Accept files, recursively enumerated directories, and newline-separated paths."""

    def probe(self, request: AdoptionInput) -> AdapterProbe:
        files = ScopedFiles(request.root)
        metadata = _metadata(request, files)
        compatible = all(
            Path(path).suffix.lower() in _FILELIST_SUFFIXES
            and not any(checksum_record(line) or _HEX_LINE.fullmatch(line) for line in files.read_text(path).splitlines() if line)
            for path in metadata
        )
        return AdapterProbe((AdoptionFormat.FILES,) if compatible else ())

    def scan(self, request: AdoptionInput, *, format: AdoptionFormat) -> AdoptionBatch:
        if format is not AdoptionFormat.FILES:
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Unsupported file-list input format")
        if request.column_mapping:
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Column mapping requires a delimited input")
        files = ScopedFiles(request.root)
        metadata = _metadata(request, files)
        paths = {path for path in _contents(files, request.files, metadata)}
        for listing in metadata:
            for line in files.read_text(listing).splitlines():
                if line and not line.startswith("#"):
                    path = files.relative(line, data=True)
                    try:
                        paths.update(files.files(path))
                    except OperationError as exc:
                        if exc.diagnostic.code is not ErrorCode.CONTENT_MISSING:
                            raise
                        paths.add(path)
        return AdoptionBatch(_entries(tuple(sorted(paths.difference(metadata)))))


class DelimitedAdapter:
    """Read CSV/TSV inventory rows enriched with explicit source coordinates."""

    def probe(self, request: AdoptionInput) -> AdapterProbe:
        return AdapterProbe(
            (AdoptionFormat.DELIMITED,)
            if request.metadata_files and all(path.suffix.lower() in {".csv", ".tsv"} for path in request.metadata_files)
            else ()
        )

    def scan(self, request: AdoptionInput, *, format: AdoptionFormat) -> AdoptionBatch:
        if format is not AdoptionFormat.DELIMITED or not request.metadata_files:
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Delimited adoption requires CSV or TSV metadata")
        mapping = dict(request.column_mapping)
        if (
            len(mapping) != len(request.column_mapping)
            or set(mapping).difference(_COLUMNS)
            or len(set(mapping.values())) != len(mapping)
        ):
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Invalid adoption column mapping")
        files = ScopedFiles(request.root)
        metadata = _metadata(request, files)
        entries: list[AdoptionEntry] = []
        for table in metadata:
            delimiter = "\t" if Path(table).suffix.lower() == ".tsv" else ","
            for row in delimited_rows(files.read_text(table), delimiter=delimiter):
                columns = {name: row.get(mapping.get(name, name), "") for name in _COLUMNS}
                columns = {name: value if name == "path" else value.strip() for name, value in columns.items()}
                if not columns["path"]:
                    raise adoption_error(ErrorCode.INVALID_ARGUMENT, "A delimited adoption row has no data path")
                path = files.relative(columns["path"], data=True)
                if path in metadata:
                    raise adoption_error(ErrorCode.INVALID_ARGUMENT, "A delimited data row names its adoption metadata")
                entries.append(_table_entry(path, columns))
        data_paths = tuple(set(_contents(files, request.files, metadata)) - {entry.path for entry in entries})
        return AdoptionBatch(tuple(entries) + _entries(tuple(sorted(data_paths))))


def _table_entry(path: str, columns: dict[str, str]) -> AdoptionEntry:
    evidence = []
    diagnostics = []
    for algorithm in CHECKSUM_LENGTHS:
        if checksum := columns[algorithm]:
            try:
                evidence.append(ChecksumEvidence(algorithm, checksum.lower(), EvidenceBasis.USER_EXPECTATION))
            except ValidationError:
                raise adoption_error(ErrorCode.INVALID_ARGUMENT, "An adoption checksum is malformed") from None
    source_fields = {name: columns[name] for name in ("provider", "accession", "distribution", "member", "url") if columns[name]}
    sources = ()
    if source_fields:
        try:
            source_fields.setdefault("provider", "url" if "url" in source_fields else "")
            source = Source(**source_fields)
            if source.provider != "local":
                sources = (source,)
        except (TypeError, ValueError):
            diagnostics.append(Diagnostic(ErrorCode.SOURCE_UNVERIFIED, "Incomplete or nonportable adoption coordinates", Severity.WARNING))
    return AdoptionEntry(
        path,
        AdoptionRelation.UNDETERMINED if sources else AdoptionRelation.INSUFFICIENT_METADATA,
        sources,
        tuple(evidence),
        diagnostics=tuple(diagnostics),
    )


class ChecksumListAdapter:
    """Read GNU and BSD checksum records without treating them as upstream evidence."""

    def probe(self, request: AdoptionInput) -> AdapterProbe:
        files = ScopedFiles(request.root)
        metadata = _metadata(request, files)
        compatible = bool(metadata) and all(
            Path(path).suffix.lower() not in {".csv", ".tsv"} and (
                Path(path).suffix.lower().lstrip(".") in CHECKSUM_LENGTHS
                or any(checksum_record(line) for line in files.read_text(path).splitlines())
            )
            for path in metadata
        )
        return AdapterProbe((AdoptionFormat.CHECKSUM_LIST,) if compatible else ())

    def scan(self, request: AdoptionInput, *, format: AdoptionFormat) -> AdoptionBatch:
        if format is not AdoptionFormat.CHECKSUM_LIST or not request.metadata_files or request.column_mapping:
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Checksum adoption requires checksum metadata")
        files = ScopedFiles(request.root)
        metadata = _metadata(request, files)
        entries = []
        for listing in metadata:
            for line in files.read_text(listing).splitlines():
                if not line or line.startswith("#"):
                    continue
                parsed = checksum_record(line)
                if parsed is None:
                    raise adoption_error(ErrorCode.INVALID_ARGUMENT, "A checksum list record is malformed")
                evidence, file = parsed
                path = files.relative(file, data=True)
                if path in metadata:
                    raise adoption_error(ErrorCode.INVALID_ARGUMENT, "A checksum record names its adoption metadata")
                entries.append(AdoptionEntry(path, AdoptionRelation.INSUFFICIENT_METADATA, declared_checksums=(evidence,)))
        data_paths = tuple(set(_contents(files, request.files, metadata)) - {entry.path for entry in entries})
        return AdoptionBatch(tuple(entries) + _entries(tuple(sorted(data_paths))))
