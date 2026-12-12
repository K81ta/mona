"""Large outputs remain bounded, with complete saved pages for audit and automation."""

import json
import os
from dataclasses import replace

from lifecycle_fixtures import STUDY, sequencing_archive

from mona.core.models import Selection
from mona.core.snapshot import read_snapshot, write_snapshot


def test_archive_search_bounds_diagnostics_and_pages_saved_result(
    tmp_path,
    mona_cli,
    mona_origin,
):
    rows = sequencing_archive(mona_origin, 171)
    missing = rows[1:]
    for row in missing:
        row.update(fastq_ftp="", fastq_bytes="", fastq_md5="")
    saved = tmp_path / "search-report.json"
    code, search = mona_cli(
        "search",
        f"ena:{STUDY}",
        "--limit",
        1,
        "--no-download",
        "--save-report",
        saved,
    )
    assert (code, search["status"]) == (3, "partial"), search
    assert search["operation"] == "search" and search["summary"]["report_saved"]
    assert search["summary"]["diagnostic_count"] == len(missing)
    assert search["summary"]["diagnostic_counts"] == {
        "source_unavailable": len(missing)
    }
    assert search["summary"]["diagnostics_truncated"] is True
    assert len(search["diagnostics"]) == 50
    assert search["summary"]["detail_count"] == 1
    assert len(search["details"]["items"]) == 1
    assert len(json.dumps(search)) < 16_000
    complete = json.loads(saved.read_bytes())
    assert complete["summary"]["report_complete"] is True
    assert len(complete["diagnostics"]) == len(missing)

    # With every distribution missing, the final error follows all per-Run warnings.
    rows[0].update(fastq_ftp="", fastq_bytes="", fastq_md5="")
    code, failure = mona_cli("search", f"ena:{STUDY}", "--limit", 1, "--no-download")
    assert (code, failure["status"]) == (1, "failed")
    assert failure["summary"]["diagnostic_count"] == len(rows) + 1
    assert any(row["severity"] == "error" for row in failure["diagnostics"])

    calls = mona_origin.metadata_calls.copy()
    mona_origin.metadata_routes.clear()

    diagnostics = []
    cursor = None
    while True:
        page_args = ("--cursor", cursor) if cursor is not None else ()
        code, report = mona_cli("report", saved, "--limit", 23, *page_args)
        assert (code, report["operation"], report["status"]) == (0, "report", "success")
        assert report["summary"]["reported_exit_code"] == 3
        assert report["summary"]["reported_status"] == "partial"
        assert report["summary"]["detail_count"] == len(missing)
        details = report["details"]
        diagnostics.extend(details["items"])
        cursor = details["next_cursor"]
        if cursor is None:
            break
        cross_section, mismatch = mona_cli(
            "report", saved, "--section", "details", "--cursor", cursor
        )
        assert (
            cross_section == 2
            and mismatch["diagnostics"][0]["code"] == "invalid_argument"
        )

    assert diagnostics == complete["diagnostics"]
    assert mona_origin.metadata_calls == calls
    assert not mona_origin.body_calls


def test_saved_intent_delta_pages_without_repeating_edit(tmp_path, mona_cli):
    project = tmp_path / "project"
    assert mona_cli("init", project)[0] == 0
    keys = [f"reads-{index}" for index in range(145)]
    saved = tmp_path / "intent-report.json"
    code, added = mona_cli(
        "--project",
        project,
        "add",
        *(f"local:{key}" for key in keys),
        "--save-report",
        saved,
    )
    assert (code, added["status"]) == (0, "success"), added
    assert added["details"] is None
    assert added["summary"]["delta_change_count"] == len(keys)
    assert added["summary"]["changes_truncated"] is True
    assert len(added["delta"]["changes"]) == 50

    # Advancing the project leaves the previous operation's report available.
    assert mona_cli("--project", project, "remove", keys[0])[0] == 0
    code, page = mona_cli("report", saved, "--section", "changes", "--limit", 60)
    assert code == 0 and page["summary"]["reported_operation"] == "intent_edit"
    result = page["details"]["items"].copy()
    cursor = page["details"]["next_cursor"]
    while cursor:
        code, page = mona_cli(
            "report", saved, "--section", "changes", "--limit", 60, "--cursor", cursor
        )
        assert code == 0
        result.extend(page["details"]["items"])
        cursor = page["details"]["next_cursor"]
    assert [row["request_key"] for row in result] == keys


def test_default_diff_compacts_one_oversized_row_without_losing_the_value(
    tmp_path,
    mona_cli,
):
    project = tmp_path / "project"
    project.mkdir()
    for index in range(110):
        (project / f"reads-{index}").write_text(str(index))
    assert (
        mona_cli("adopt", project, "--format", "files", "--apply", "--offline")[0] == 0
    )
    before = project / "inputs.mona.json"
    fixed = read_snapshot(before)
    members = tuple(item.id for item in fixed.inputs)
    after = tmp_path / "cohort.mona.json"
    write_snapshot(after, replace(fixed, selections=(Selection("cohort", members),)))
    saved = tmp_path / "diff-report.json"
    code, diff = mona_cli("snapshot", "compare", before, after, "--save-report", saved)
    assert code == 0 and diff["summary"]["changes_truncated"]
    assert diff["summary"]["detail_rows_truncated"]
    preview = next(
        row
        for row in diff["delta"]["changes"]
        if row.get("field") == "selection.cohort"
    )
    assert preview["row_truncated"] and preview["row_bytes"] > 4096
    code, report = mona_cli("report", saved, "--section", "changes")
    assert code == 0
    row = next(
        row
        for row in report["details"]["items"]
        if row.get("field") == "selection.cohort"
    )
    assert row["after"]["value"]["members"] == list(members)


def test_report_rejects_unsafe_paths_and_does_not_echo_untrusted_data(
    tmp_path,
    mona_cli,
):
    project = tmp_path / "project"
    project.mkdir()
    existing = tmp_path / "existing.json"
    existing.write_text("keep")
    symlink = tmp_path / "link.json"
    symlink.symlink_to(existing)
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    metadata = project / ".mona"
    metadata.mkdir()
    for target in (
        existing,
        symlink,
        alias / "new.json",
        project / "inputs.mona.json",
        project / "paper.mona.json",
        metadata / "new.json",
    ):
        code, result = mona_cli("init", project, "--save-report", target)
        assert code != 0 and result["operation"] == "init"
        assert not (project / "mona.toml").exists()
    assert existing.read_text() == "keep" and symlink.is_symlink()

    fifo = tmp_path / "pipe.json"
    os.mkfifo(fifo)
    for path in (symlink, fifo):
        code, _ = mona_cli("report", path)
        assert code != 0
    saved = tmp_path / "perfectly-normal.json"
    assert mona_cli("init", project, "--save-report", saved)[0] == 0
    data = json.loads(saved.read_bytes())
    data["summary"]["password"] = "secrets-canary-7e68a2"
    saved.write_text(json.dumps(data))
    code, failure = mona_cli("report", saved)
    assert code == 2 and failure["operation"] == "report"
    assert failure["diagnostics"][0]["code"] == "invalid_argument"
    assert "secrets-canary-7e68a2" not in json.dumps(failure)


def test_mutating_cursor_is_rejected_before_work_and_saved_pages_never_reexecute(tmp_path, mona_cli):
    project = tmp_path / "project"
    assert mona_cli("init", project)[0] == 0
    for stem in ("one", "two"):
        (project / stem).write_bytes(stem.encode())
        assert mona_cli("--project", project, "add", f"local:{stem}", "--output", f"placed/{stem}")[0] == 0
    saved = tmp_path / "sync.json"
    command = ("--project", project, "sync", "--offline", "--save-report", saved)
    for cursor in ("sync:garbage", "sync:999", "sync:1", "status:1"):
        code, result = mona_cli(*command, "--cursor", cursor)
        assert code == 2 and result["status"] == "failed"
        assert result["diagnostics"][0]["code"] == "invalid_argument"
        assert result["delta"] is None
        assert not (project / "placed").exists()
        assert not (project / "inputs.mona.json").exists()
        assert not saved.exists()

    assert mona_cli("--project", project, "sync", "--offline", "--cursor", "sync:1")[0] == 2
    status, result = mona_cli(*command, "--details", "--limit", "1")
    assert status == 0, result
    assert result["summary"]["details_truncated"]
    assert result["summary"]["report_saved"]
    assert result["details"]["next_cursor"] is None
    assert len(result["details"]["items"]) == 1

    # A cursor returned by a saved report pages that report after a workspace
    # change. Replaying sync instead would restore the missing placement.
    fixed = (project / "inputs.mona.json").read_bytes()
    (project / "placed" / "one").unlink()
    expected = json.loads(saved.read_bytes())["details"]["items"]
    rows = []
    cursor = None
    while True:
        continuation = ("--cursor", cursor) if cursor else ()
        code, report = mona_cli("report", saved, "--section", "details", "--limit", "1", *continuation)
        assert code == 0
        rows.extend(report["details"]["items"])
        cursor = report["details"]["next_cursor"]
        if cursor is None:
            break
    assert rows == expected
    assert not (project / "placed" / "one").exists()
    assert (project / "inputs.mona.json").read_bytes() == fixed


def test_large_failure_uses_the_same_bounded_diagnostics_in_human_mode(tmp_path, mona_cli):
    project = tmp_path / "project"
    assert mona_cli("init", project)[0] == 0
    paths = [project / f"input-{index}" for index in range(60)]
    for path in paths:
        path.write_bytes(b"fixture")
    prefix = ("--project", project)
    assert mona_cli(*prefix, "add", *(f"local:{path.name}" for path in paths))[0] == 0
    assert mona_cli(*prefix, "sync", "--offline")[0] == 0
    for path in paths:
        path.unlink()
    saved = tmp_path / "verified.json"
    code, result = mona_cli(*prefix, "verify", "--offline", "--save-report", saved)
    human_code, human = mona_cli(*prefix, "verify", "--offline", json_mode=False)
    assert code == human_code == 1
    assert result["delta"]["changes"] == []
    assert result["summary"]["diagnostic_count"] > 50
    assert result["summary"]["diagnostics_truncated"]
    diagnostics = result["diagnostics"]
    assert len(diagnostics) == 50
    lines = human.err.splitlines()
    assert lines[1:51] == [
        f"{row['code']} ({row['logical_input_id']}): {row['message']}" for row in diagnostics
    ]
    assert lines[51] == f"Showing 50 of {result['summary']['diagnostic_count']} diagnostics."
    assert len(lines) == 52
    complete = json.loads(saved.read_bytes())
    assert len(complete["diagnostics"]) == result["summary"]["diagnostic_count"]
    assert complete["summary"]["diagnostics_truncated"] is False
