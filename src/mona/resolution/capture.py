"""Save and materialize one pinned analysis input set through the shared port."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from mona.contracts.common import (
    ExecutionPolicy,
    InputScope,
    InputSet,
    ProjectFiles,
    _path_key,
    _path_overlap,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.storage import (
    MaterializationRequest,
    MaterializationResult,
    Materializer,
    Placement,
    PlacementAction,
    PlacementConstraints,
    PlacementMode,
)
from mona.core.canonical import ValidationError, _atomic_write_at, relative_path
from mona.core.models import Content
from mona.core.pending import PendingResolution
from mona.core.snapshot import Snapshot, dumps_snapshot
from mona.core.state import (
    Availability,
    PlacementMethod,
    Verification,
    WorkspaceEntry,
    WorkspaceState,
)
from mona.resolution.export import NormalizedListing, normalize_listing
from mona.resolution.scope import ALL_INPUTS
from mona.resolution.selection import select_snapshot

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_POLICY = ExecutionPolicy()
_PLACEABLE = frozenset({PlacementAction.KEEP, PlacementAction.INSTALL, PlacementAction.REPAIR})


@dataclass(frozen=True, slots=True)
class CaptureResult:
    snapshot: Snapshot
    listing: NormalizedListing
    materialization: MaterializationResult
    snapshot_path: Path
    listing_path: Path
    tsv_paths: tuple[Path, ...]


def _failure(code: ErrorCode, message: str, diagnostics: tuple[Diagnostic, ...] = ()) -> OperationError:
    return OperationError(next(
        (diagnostic for diagnostic in diagnostics if diagnostic.severity is Severity.ERROR), Diagnostic(code, message),
    ))


def _destination(path: Path) -> None:
    if not isinstance(path, Path) or not path.is_absolute() or ".." in path.parts:
        raise ValidationError("Capture destinations must be absolute normalized paths")


def _paths(snapshot_path: Path, target: Path, project: ProjectFiles | None) -> Path:
    _destination(snapshot_path)
    _destination(target)
    if not relative_path(snapshot_path.name).endswith(".mona.json"):
        raise ValidationError("An analysis Snapshot filename must end in .mona.json")
    listing_directory = snapshot_path.with_name(snapshot_path.name.removesuffix(".mona.json") + ".listing")
    if snapshot_path.name == ".mona.json":
        raise ValidationError("An analysis Snapshot requires a filename before .mona.json")
    protected = tuple(project.protected_paths) if project is not None else ()
    for output in (snapshot_path, listing_directory):
        if any(_path_overlap(_path_key(output), _path_key(other)) for other in (target, *protected)):
            raise _failure(ErrorCode.PATH_CONFLICT, "A capture artifact overlaps a protected location.")
    if any(_path_overlap(_path_key(target), _path_key(path)) and
           len(target.parts) >= len(path.parts) for path in protected):
        raise _failure(ErrorCode.PATH_CONFLICT, "The analysis target is within project metadata.")
    return listing_directory


@contextmanager
def _directory(path: Path, *, create: bool = False) -> Iterator[int]:
    """Open the path component by component without following symlinks."""
    descriptor = os.open(path.anchor, _DIRECTORY_FLAGS)
    try:
        for name in path.parts[1:]:
            try:
                child = os.open(name, _DIRECTORY_FLAGS, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, dir_fd=descriptor)
                except FileExistsError:
                    pass  # A concurrent creator may have made the same directory.
                child = os.open(name, _DIRECTORY_FLAGS, dir_fd=descriptor)
                os.fsync(descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _check_destinations(parent: int, snapshot: Path, listing_directory: Path) -> None:
    expected = {_path_key(Path(snapshot.name)), _path_key(Path(listing_directory.name))}
    if any(_path_key(Path(name)) in expected for name in os.listdir(parent)):
        raise _failure(ErrorCode.PATH_CONFLICT, "A capture artifact already exists.")


def _preflight(snapshot: Path, listing_directory: Path) -> None:
    try:
        with _directory(snapshot.parent) as parent:
            _check_destinations(parent, snapshot, listing_directory)
    except FileNotFoundError:
        return
    except NotADirectoryError:
        raise _failure(ErrorCode.INVALID_PATH, "A capture artifact parent is not a safe directory.") from None
    except OSError:
        raise _failure(ErrorCode.IO_ERROR, "The capture artifact destination could not be inspected.") from None


def _publish_artifacts(
    snapshot_path: Path, snapshot_data: bytes, listing_directory: Path, listing_files: dict[str, bytes],
) -> None:
    try:
        with _directory(snapshot_path.parent, create=True) as parent:
            _check_destinations(parent, snapshot_path, listing_directory)
            os.mkdir(listing_directory.name, mode=0o700, dir_fd=parent)
            directory = os.open(listing_directory.name, _DIRECTORY_FLAGS, dir_fd=parent)
            try:
                for name, content in listing_files.items():
                    _atomic_write_at(directory, name, content, overwrite=False)
                # The immutable Snapshot is the completion marker. Flush the
                # listing and its parent entry before publishing that marker.
                os.fsync(directory)
                os.fsync(parent)
                _atomic_write_at(parent, snapshot_path.name, snapshot_data, overwrite=False)
            finally:
                os.close(directory)
    except FileExistsError:
        raise _failure(ErrorCode.PATH_CONFLICT, "A capture artifact already exists.") from None
    except OSError:
        raise _failure(ErrorCode.IO_ERROR, "The capture artifacts could not be published.") from None


def _validate_placements(
    placements: tuple[Placement, ...],
    expected: dict[str, tuple[str, Content | None]],
    diagnostics: tuple[Diagnostic, ...],
) -> None:
    if any(diagnostic.severity is Severity.ERROR for diagnostic in diagnostics):
        raise _failure(ErrorCode.CONTENT_MISSING, "Exact materialization cannot complete.", diagnostics)
    if any(
        item.action not in _PLACEABLE or any(diagnostic.severity is Severity.ERROR for diagnostic in item.diagnostics)
        for item in placements
    ):
        detail = tuple(diagnostic for item in placements for diagnostic in item.diagnostics)
        raise _failure(ErrorCode.CONTENT_MISSING, "Exact materialization cannot place every input.", detail)
    represented = {item.logical_input_id: (item.path, item.content) for item in placements}
    if len(placements) != len(expected) or represented != expected:
        raise _failure(ErrorCode.RESOLUTION_INCOMPLETE, "Materialization does not describe the selected inputs.")


class AnalysisCapture:
    """Capture a portable Snapshot, a matching listing, and a strict analysis directory."""

    def __init__(self, materializer: Materializer) -> None:
        self._materializer = materializer

    def capture(
        self,
        definition: Snapshot | PendingResolution,
        *,
        target: Path,
        snapshot_path: Path,
        scope: InputScope = ALL_INPUTS,
        policy: ExecutionPolicy = _POLICY,
        project: ProjectFiles | None = None,
        requested_method: PlacementMethod | None = None,
        constraints: PlacementConstraints | None = None,
    ) -> CaptureResult:
        snapshot = select_snapshot(definition, scope)
        listing_directory = _paths(snapshot_path, target, project)
        concrete = InputSet(snapshot.inputs, snapshot.selections, snapshot.bindings)
        request = MaterializationRequest(
            concrete, target, snapshot.snapshot_id, PlacementMode.STRICT,
            requested_method=requested_method, restore_released=True, project=project,
        )
        write_scope = request.write_scope
        if constraints is None:
            constraints = PlacementConstraints((write_scope,))
        elif any(not constraints.permits(target / item.path) for item in snapshot.inputs):
            raise _failure(ErrorCode.PATH_CONFLICT, "The analysis target exceeds its authorized write scope.")
        _preflight(snapshot_path, listing_directory)

        expected = {item.id: (item.path, item.content) for item in snapshot.inputs}
        plan = self._materializer.plan(request, policy=policy)
        if plan.request != request:
            raise _failure(ErrorCode.RESOLUTION_INCOMPLETE, "The materialization planner changed the capture request.")
        _validate_placements(plan.placements, expected, plan.diagnostics)
        workspace = WorkspaceState(snapshot.snapshot_id, tuple(
            WorkspaceEntry(item.logical_input_id, item.path, Availability.AVAILABLE, Verification.VERIFIED)
            for item in plan.placements
        ))
        # Validate the proposed artifact bytes before transferring or placing
        # Content. Publish these verified statuses only after strict execution.
        listing = normalize_listing(snapshot, workspace=workspace, root=target, require_complete=True, require_verified=True)
        tsv = listing.to_tsv()
        files = {"normalized.json": listing.to_json(), **tsv}
        snapshot_data = dumps_snapshot(snapshot)

        result = self._materializer.materialize(plan, policy=policy, constraints=constraints)
        if not result.complete:
            raise _failure(ErrorCode.CONTENT_MISSING, "The exact analysis directory is incomplete.", result.diagnostics)
        _validate_placements(result.placements, expected, result.diagnostics)
        listing_path = listing_directory / "normalized.json"
        _publish_artifacts(snapshot_path, snapshot_data, listing_directory, files)
        return CaptureResult(
            snapshot, listing, result, snapshot_path, listing_path, tuple(listing_directory / name for name in tsv),
        )
