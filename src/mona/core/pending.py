"""Portable checkpoints and recovery for staged input acquisition."""

from __future__ import annotations

import errno
import re
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from .binding import Binding, project_bindings
from .canonical import (
    ValidationError,
    atomic_write,
    digest,
    fields,
    integer,
    loads,
    relative_path,
)
from .file_lock import project_lock
from .intent import Intent, Request
from .models import Content, LogicalInput, Selection, Source
from .reference_aliases import REFERENCE_PROVIDERS, assembly_matches, release_matches
from .snapshot import (
    SNAPSHOT_DOMAIN,
    ImportRecord,
    RequestResolution,
    Snapshot,
    SnapshotMetadata,
    _data_dict,
    _decode_data,
    _normalize_data,
    _pretty_json,
    validate_digest,
)
from .versions import CANONICALIZATION, PENDING_SCHEMA

if TYPE_CHECKING:
    from mona.contracts.resolution import ProjectView

PENDING_DOMAIN = "pending"
PENDING_RECORD_DOMAIN = "pending-record"
PENDING_FILE = "mona.pending.json"
INTENT_FILE = "mona.toml"
SNAPSHOT_FILE = "inputs.mona.json"
_NCBI_READS = {"ncbi", "ncbi-sra", "ncbi-reads", "sra"}
_GEO_READS = {"geo", "geo-reads"}
_GEO_SUPPLEMENTS = {"geo-supp", "geo-supplementary", "geo-supplementary-files"}
_RUN = re.compile(r"[SED]RR[0-9]+")
_SAMPLE_NAMESPACES = (
    re.compile(r"GSM[0-9]+"),
    re.compile(r"SAM(?:N|EA|D)[0-9]+"),
    re.compile(r"[SED]RS[0-9]+"),
)

_PENDING_FIELDS = {
    "schema", "canonicalization", "pending_id", "record_id", "base_snapshot_id", "intent_fingerprint",
    "inputs", "requests", "selections", "bindings", "metadata", "imports",
}


@dataclass(frozen=True)
class PendingResolution:
    """An adopted scope whose contents are being pinned without reevaluating membership."""

    inputs: tuple[LogicalInput, ...]
    requests: tuple[RequestResolution, ...]
    intent_fingerprint: str
    base_snapshot_id: str | None = None
    selections: tuple[Selection, ...] = ()
    bindings: tuple[Binding, ...] = ()
    metadata: SnapshotMetadata = field(default_factory=SnapshotMetadata)
    imports: tuple[ImportRecord, ...] = ()
    adopted_sizes: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.base_snapshot_id is not None:
            validate_digest(self.base_snapshot_id, SNAPSHOT_DOMAIN)
        _normalize_data(self, pinned=False)
        if not isinstance(self.adopted_sizes, Mapping):
            raise ValidationError("adopted sizes must be keyed by logical input")
        contents = {item.id: item.content for item in self.inputs}
        sizes = {}
        for item_id, value in self.adopted_sizes.items():
            if item_id not in contents:
                raise ValidationError("adopted size references an input outside the adopted scope")
            size = integer(value)
            content = contents[item_id]
            if content is not None and size != content.size:
                raise ValidationError("pinned size differs from the adopted distribution size")
            sizes[item_id] = size
        object.__setattr__(self, "adopted_sizes", MappingProxyType(sizes))

    @property
    def unpinned(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.inputs if item.content is None)

    def _record_payload(self) -> dict:
        return {
            "schema": PENDING_SCHEMA,
            "canonicalization": CANONICALIZATION,
            "base_snapshot_id": self.base_snapshot_id,
            **_data_dict(self),
            **({"adopted_sizes": dict(self.adopted_sizes)} if self.adopted_sizes else {}),
        }

    @cached_property
    def pending_id(self) -> str:
        payload = self._record_payload()
        for item in payload["inputs"]:
            item.pop("content", None)
        return digest(PENDING_DOMAIN, payload)

    @cached_property
    def record_id(self) -> str:
        return digest(PENDING_RECORD_DOMAIN, {**self._record_payload(), "pending_id": self.pending_id})

    def to_dict(self) -> dict:
        if not self.unpinned:
            raise ValidationError("a fully pinned scope must be written as a snapshot")
        return {**self._record_payload(), "pending_id": self.pending_id, "record_id": self.record_id}

    @classmethod
    def from_dict(cls, value: object, *, expected_record_id: str | None = None) -> PendingResolution:
        value = fields(value, _PENDING_FIELDS, {"adopted_sizes"})
        if value["schema"] != PENDING_SCHEMA or value["canonicalization"] != CANONICALIZATION:
            raise ValidationError("unsupported pending resolution format")
        pending_id = validate_digest(value["pending_id"], PENDING_DOMAIN)
        record_id = validate_digest(value["record_id"], PENDING_RECORD_DOMAIN)
        if expected_record_id is not None and record_id != validate_digest(expected_record_id, PENDING_RECORD_DOMAIN):
            raise ValidationError("pending record ID differs from the expected ID")

        result = cls(**_decode_data(value), base_snapshot_id=value["base_snapshot_id"],
                     adopted_sizes=value.get("adopted_sizes", {}))
        if not result.unpinned:
            raise ValidationError("a fully pinned scope must be written as a snapshot")
        if pending_id != result.pending_id:
            raise ValidationError("pending scope ID mismatch")
        if record_id != result.record_id:
            raise ValidationError("pending record ID mismatch")
        return result

    def pin(self, contents: Mapping[str, Content]) -> PendingResolution:
        """Attach verified content to already adopted input IDs."""
        if not isinstance(contents, Mapping):
            raise ValidationError("pin results must map input IDs to Content")
        input_ids = {item.id for item in self.inputs}
        if set(contents) - input_ids:
            raise ValidationError("pin results reference an input outside the adopted scope")
        updated = []
        for item in self.inputs:
            if item.id not in contents:
                updated.append(item)
                continue
            result = contents[item.id]
            if not isinstance(result, Content):
                raise ValidationError("pin result must be Content")
            if item.content is not None and result != item.content:
                raise ValidationError("pin result would change already pinned content")
            updated.append(replace(item, content=result))
        return replace(self, inputs=tuple(updated))

    def promote(self) -> Snapshot:
        """Construct the complete snapshot after the final content has been pinned."""
        return Snapshot(
            self.inputs, self.requests, self.intent_fingerprint,
            self.selections, self.bindings, self.metadata, self.imports,
        )

    def partial_snapshot(self, selected: Iterable[str]) -> Snapshot:
        """Create a separate snapshot for an explicitly chosen and fully pinned subset."""
        if isinstance(selected, (str, bytes)):
            raise ValidationError("partial snapshot selection must be a sequence of input IDs")
        selected = set(selected)
        input_ids = {item.id for item in self.inputs}
        if not selected or selected - input_ids:
            raise ValidationError("partial snapshot selection must contain known input IDs")
        inputs = tuple(item for item in self.inputs if item.id in selected)
        if any(item.content is None for item in inputs):
            raise ValidationError("a selected input is unpinned")

        def subset(records):
            for record in records:
                members = tuple(member for member in record.members if member in selected)
                if members:
                    yield replace(record, members=members)

        imports = []
        for record in self.imports:
            members = []
            for member in record.members:
                if member.target_input_id in selected:
                    # Membership and binding fingerprints from the larger scope are not comparable.
                    fingerprints = {
                        key: value for key, value in member.fingerprints.items()
                        if selected == input_ids or key not in {"bindings", "selections"}
                    }
                    members.append(replace(member, fingerprints=fingerprints))
            if members:
                imports.append(replace(record, members=tuple(members)))

        return Snapshot(
            inputs,
            tuple(row.with_members(kept) for row in self.requests
                  if (kept := tuple(member for member in row.members if member in selected))),
            self.intent_fingerprint,
            tuple(subset(self.selections)),
            project_bindings(self.bindings, self.inputs, selected),
            self.metadata,
            tuple(imports),
        )

    def matches_promotion(self, snapshot: Snapshot) -> bool:
        """Check every field, including previously pinned content, before allowing cleanup."""
        try:
            contents = {item.id: item.content for item in snapshot.inputs}
            return self.pin(contents).promote().snapshot_id == snapshot.snapshot_id
        except ValidationError:
            return False


def dumps_pending(value: PendingResolution) -> bytes:
    return _pretty_json(value.to_dict())


def loads_pending(data: str | bytes, *, expected_record_id: str | None = None) -> PendingResolution:
    return PendingResolution.from_dict(loads(data), expected_record_id=expected_record_id)


def read_pending(path: Path, *, expected_record_id: str | None = None) -> PendingResolution:
    return loads_pending(Path(path).read_bytes(), expected_record_id=expected_record_id)


def write_pending(path: Path, value: PendingResolution, *, overwrite: bool = False) -> None:
    atomic_write(Path(path), dumps_pending(value), overwrite=overwrite)


def _validate_intent(pending: PendingResolution, intent: Intent, placement_base: Snapshot | None) -> None:
    if pending.intent_fingerprint != intent.fingerprint:
        raise ValidationError("pending resolution does not match the current intent")
    requests = {request.key: request for request in intent.requests}
    resolved = {request.key: request for request in pending.requests}
    if {key: item.fingerprint for key, item in requests.items()} != {
        key: item.fingerprint for key, item in resolved.items()
    }:
        raise ValidationError("pending request fingerprints do not match the current intent")
    inputs = {item.id: item for item in pending.inputs}
    member_inputs = {
        key: tuple(inputs[member] for member in resolution.members)
        for key, resolution in resolved.items()
    }
    imported = {
        entry.target_input_id: record.snapshot_id
        for record in pending.imports for entry in record.members
    }
    base_requests = {row.key: row for row in placement_base.requests} if placement_base is not None else {}
    base_paths = {row.id: row.path for row in placement_base.inputs} if placement_base is not None else {}
    for key, request in requests.items():
        previous = base_requests.get(key)
        layout = resolved[key].layout
        if layout is not None and (layout.placement, layout.output) != (request.placement, request.output):
            raise ValidationError("pending request layout does not match the current intent")
        same_layout = previous is not None and (
            previous.fingerprint == request.fingerprint
            or previous.layout is not None
            and (previous.layout.placement, previous.layout.output) == (request.placement, request.output)
        )
        inherited_members = frozenset(previous.members) if same_layout else frozenset()
        members = member_inputs[key]
        exact = request.provider in {"local", "url"} or request.expected_checksums or request.output is not None
        if exact and len(members) != 1:
            raise ValidationError("an exact request must resolve to one input")
        selected_members = set(request.members) if request.provider != "snapshot" else set()
        requested_runs = frozenset(request.runs)
        requested_samples = tuple(
            frozenset(value for value in request.samples if namespace.fullmatch(value))
            for namespace in _SAMPLE_NAMESPACES
        )
        matched = set()
        for item in members:
            inherited = item.id in inherited_members and base_paths[item.id] == item.path
            if not inherited:
                if request.output is not None and request.output != item.path:
                    raise ValidationError("pending input placement conflicts with its intent")
                if request.placement is not None and not item.path.startswith(request.placement + "/"):
                    raise ValidationError("pending input is outside the requested placement")
            if request.provider == "local" and not any(source.provider == "local" for source in item.sources):
                raise ValidationError("pending input does not match the local source request")
            if request.provider == "url" and not any(
                source.provider == "url" and source.url == request.url for source in item.sources
            ):
                raise ValidationError("pending input does not match the direct URL request")
            matching_sources = item.sources
            if request.provider not in {"local", "url", "snapshot"}:
                matching_sources = tuple(
                    source for source in item.sources
                    if _archive_source_matches(source, request, requested_runs, requested_samples)
                )
                if not matching_sources:
                    raise ValidationError("pending input has no concrete source consistent with the archive request")
            if request.snapshot_id is not None and imported.get(item.id) != request.snapshot_id:
                raise ValidationError("pending input does not match the requested import snapshot")
            if selected_members:
                overlap = selected_members.intersection(source.member for source in matching_sources)
                if not overlap:
                    raise ValidationError("pending input is outside the requested distribution members")
                matched.update(overlap)
            _validate_intent_checksums(item, request.expected_checksums)
        if matched != selected_members:
            raise ValidationError("pending scope omits a requested distribution member")

    selections, bindings = intent.resolve_relationships(member_inputs)
    records = {item.name: item for item in pending.selections}
    if any(records.get(item.name) != item for item in selections):
        raise ValidationError("pending selections do not match the intent")
    records = {item.id: item for item in pending.bindings}
    if any(records.get(item.id) != item for item in bindings):
        raise ValidationError("pending bindings do not match the intent")


def _validate_intent_checksums(item: LogicalInput, checksums: Mapping[str, str]) -> None:
    for algorithm, expected in checksums.items():
        if algorithm == "sha256" and item.content is not None and expected != item.content.sha256:
            raise ValidationError("pinned content conflicts with intent SHA-256")
        for source in item.sources:
            if algorithm in source.checksums and expected != source.checksums[algorithm]:
                raise ValidationError("source checksum evidence conflicts with intent")


def _provider_family(provider: str) -> str:
    provider = provider.replace("_", "-")
    if provider in _NCBI_READS:
        return "ncbi-sra"
    if provider in _GEO_READS:
        return "geo-reads"
    if provider in _GEO_SUPPLEMENTS:
        return "geo-supplementary"
    return provider


def _archive_source_matches(
    source: Source, request: Request, requested_runs: frozenset[str], requested_samples: tuple[frozenset[str], ...]
) -> bool:
    """Check concrete coordinates and available selector evidence without resolving a catalogue."""
    origin, selector = map(_provider_family, (source.provider, request.provider))
    if origin in {"local", "url"}:
        return False
    related_accessions = {
        source.accession, *source.geo_samples, *source.geo_series_accessions,
        *(source.metadata.get(key) for key in (
            "geo_series", "geo_sample", "archive_sample", "biosample", "bioproject", "experiment", "run",
            "assembly", "assembly_accession", "concept_accession",
        )),
    }
    if origin != selector:
        linked_reads = {"ena", "ncbi-sra", "geo-reads", "reads"}
        if origin not in linked_reads or selector not in linked_reads:
            return False
        if request.accession is None or request.accession not in related_accessions:
            return False
    elif (request.accession is not None and request.accession not in related_accessions and (
        request.provider not in REFERENCE_PROVIDERS or not any(
            assembly_matches(request.accession, value, request.provider)
            or (request.provider == "gencode" and release_matches(request.accession, value, request.provider))
            for value in related_accessions - {None}
        )
    )):
        return False

    if (
        request.distribution is not None
        and (
            source.distribution is None or source.distribution.replace("_", "-") != request.distribution.replace("_", "-")
        )
    ):
        return False
    releases = {source.metadata.get("release"), source.metadata.get("version")} - {None}
    if request.release is not None and releases and not any(
        release_matches(request.release, release, request.provider) if request.provider in REFERENCE_PROVIDERS
        else request.release == release for release in releases
    ):
        return False
    assemblies = {source.metadata.get("assembly"), source.metadata.get("assembly_accession")} - {None}
    if request.assembly is not None and assemblies and not any(
        assembly_matches(request.assembly, assembly, request.provider) if request.provider in REFERENCE_PROVIDERS
        else request.assembly == assembly for assembly in assemblies
    ):
        return False

    run = source.metadata.get("run")
    if run is None and source.accession is not None and _RUN.fullmatch(source.accession):
        run = source.accession
    if requested_runs and run is not None and run not in requested_runs:
        return False
    for namespace, requested in zip(_SAMPLE_NAMESPACES, requested_samples, strict=True):
        recorded = {value for value in related_accessions if value is not None and namespace.fullmatch(value)}
        if requested and recorded and requested.isdisjoint(recorded):
            return False
    return True


def _snapshot_id(snapshot: Snapshot | None) -> str | None:
    return snapshot.snapshot_id if snapshot is not None else None


def validate_pending_context(
    pending: PendingResolution | None, intent: Intent, base_snapshot: Snapshot | None
) -> None:
    """Reject a lost or mismatched checkpoint before examining upstream membership."""
    if pending is None:
        if intent.pending_id is not None or intent.pending_record_id is not None:
            raise ValidationError("intent refers to a missing pending resolution")
        return
    if intent.pending_id != pending.pending_id:
        raise ValidationError("intent pending reference does not match the resolution")
    if intent.pending_record_id != pending.record_id:
        raise ValidationError("intent pending record reference does not match the resolution")
    if pending.base_snapshot_id != _snapshot_id(base_snapshot):
        raise ValidationError("pending resolution does not match the base snapshot")
    _validate_intent(pending, intent, base_snapshot)


def validate_pending_promotion(
    pending: PendingResolution, snapshot: Snapshot, intent: Intent, placement_base: Snapshot | None,
) -> None:
    """Preserve the adopted definition and enforce the Intent against final pins."""
    if not pending.matches_promotion(snapshot):
        raise ValidationError("The new Snapshot does not preserve the adopted Pending inputs")
    _validate_intent(pending.pin({item.id: item.content for item in snapshot.inputs}), intent, placement_base)


@dataclass(frozen=True)
class ProjectResolution:
    intent: Intent
    snapshot: Snapshot | None
    pending: PendingResolution | None


@contextmanager
def _project_validation_errors():
    from mona.contracts.diagnostics import OperationError

    try:
        yield
    except OperationError as exc:
        detail = exc.__cause__ if isinstance(exc.__cause__, ValidationError) else exc.diagnostic.message
        raise ValidationError(str(detail)) from exc
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ValidationError("pending journal directory must be a real directory") from exc
        raise


class PendingProject:
    """Use the shared project transaction through the existing Python interface."""

    def __init__(self, root: Path, *, snapshot_name: str = SNAPSHOT_FILE) -> None:
        # Local imports keep the portable Pending model independent of service initialization.
        from mona.contracts.common import ProjectFiles
        from mona.resolution.pending import PendingController
        from mona.storage.journal import ProjectJournal

        self.root = Path(root).resolve(strict=True)
        snapshot_name = relative_path(snapshot_name)
        if (
            "/" in snapshot_name
            or snapshot_name.casefold().startswith(".mona-stage-")
            or not snapshot_name.endswith(".mona.json")
        ):
            raise ValidationError("the current snapshot must be a project-root .mona.json file")
        self.intent_path = self.root / INTENT_FILE
        self.snapshot_path = self.root / snapshot_name
        self.pending_path = self.root / PENDING_FILE
        self._files = ProjectFiles(self.root, snapshot=snapshot_name)
        self._transaction = ProjectJournal()
        self._controller = PendingController(self._transaction)

    def _view(self) -> ProjectView:
        from mona.resolution.pending import load_project

        project = load_project(self._files, self._transaction)
        if project.intent is None:
            raise ValidationError("missing project intent")
        return project

    def read(self) -> ProjectResolution:
        with _project_validation_errors():
            view = self._view()
            return ProjectResolution(view.intent, view.snapshot, view.pending)

    def begin(self, pending: PendingResolution) -> None:
        """Write the new checkpoint before attaching its Intent marker."""
        with _project_validation_errors():
            project = self._view()
            if not pending.unpinned:
                raise ValidationError("a fully pinned scope must be written as a snapshot")
            self._controller.adopt(project, pending)

    def pin(self, contents: Mapping[str, Content], *, expected_record_id: str) -> PendingResolution | Snapshot:
        """Advance a checked checkpoint or publish its fully pinned Snapshot."""
        from mona.contracts.resolution import ContentPin

        with _project_validation_errors():
            project = self._view()
            if project.pending is None or project.pending.record_id != expected_record_id:
                raise ValidationError("pending resolution changed before pinning")
            if not isinstance(contents, Mapping):
                raise ValidationError("pin results must map input IDs to Content")
            pinned = self._controller.pin(project, tuple(ContentPin(key, content) for key, content in contents.items()))
            return pinned.pending if pinned.pending is not None else pinned.snapshot

    def recover(self) -> ProjectResolution:
        """Resume the shared journal and read the resulting project under its lock."""
        with _project_validation_errors(), project_lock(self.root):
            self._transaction.recover(self._files)
            return self.read()
