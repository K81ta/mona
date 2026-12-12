"""Keep the specification register complete and its evidence navigable."""

import ast
import csv
import json
import re
from collections import Counter
from pathlib import Path

from mona.contracts.diagnostics import ErrorCode

ROOT = Path(__file__).resolve().parents[2]
DESIGN = ROOT / "docs" / "design"
SERIES_SIZES = {"FR": 50, "NFR": 8, "WF": 15, "AT": 54, "BM": 12}
TASK_ID = r"W[1-5][A-C]?-[A-Z][A-Z0-9]*"
REQUIREMENT_ID = r"(?:N?FR|WF|AT|BM)-[0-9]{2}"
USER_OVERRIDE = {"FR-48", "AT-38"}


def table_rows(section, id_pattern):
    for line in section.splitlines():
        if line.startswith("| "):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if re.fullmatch(id_pattern, cells[0]):
                yield cells


def code_references(text):
    return re.findall(r"`([^`]+)`", text)


def top_level_functions(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        item.name for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_requirement_register_covers_specification_without_duplicates():
    matrix = (DESIGN / "traceability-matrix.md").read_text(encoding="utf-8")
    rows = list(table_rows(matrix, REQUIREMENT_ID))
    expected = {
        f"{series}-{index:02}"
        for series, count in SERIES_SIZES.items()
        for index in range(1, count + 1)
    }
    assert len(rows) == len(expected)
    assert {row[0] for row in rows} == expected
    assert {row[0] for row in rows if row[-1].startswith("N/A")} == USER_OVERRIDE

    for requirement, condition, contracts, implementation, evidence, docs, status in rows:
        assert condition and contracts and implementation and evidence and docs and status, requirement
        if requirement in USER_OVERRIDE:
            assert "User Override" in condition and "ADR-10" in contracts
            assert (implementation, evidence, docs) == ("—", "—", "—")


def test_task_register_has_dependencies_and_all_management_columns():
    matrix = (DESIGN / "traceability-matrix.md").read_text(encoding="utf-8")
    rows = list(table_rows(matrix, TASK_ID))
    ids = [row[0] for row in rows]
    assert len(ids) == len(set(ids))
    assert {item[1] for item in ids} == set("12345")
    earlier = set()
    for row in rows:
        assert len(row) == 11 and all(row), row[0]
        dependencies = set(re.findall(TASK_ID, row[3]))
        assert dependencies <= earlier, row[0]
        earlier.add(row[0])


def test_requirement_evidence_names_files_and_test_functions():
    matrix = (DESIGN / "traceability-matrix.md").read_text(encoding="utf-8")
    headings = {
        heading.lower().replace(" ", "-")
        for heading in re.findall(r"^### (.+)$", matrix, flags=re.MULTILINE)
    }
    functions_by_file = {}
    for requirement, _, _, implementation, evidence, docs, verification in table_rows(
        matrix, REQUIREMENT_ID,
    ):
        if requirement in USER_OVERRIDE:
            continue
        sources = code_references(implementation)
        assert sources, requirement
        for source in sources:
            path, _, symbol = source.partition("::")
            assert (ROOT / path).is_file(), (requirement, source)
            if symbol:
                assert symbol in top_level_functions(ROOT / path), (requirement, source)
        nodes = code_references(evidence)
        assert nodes, requirement
        for node in nodes:
            path, _, name = node.partition("::")
            assert path.startswith("tests/") and (ROOT / path).is_file(), (requirement, node)
            if not name:
                assert path.startswith("tests/fixtures/"), (requirement, node)
                continue
            function_name = name.partition("[")[0]
            if path not in functions_by_file:
                functions_by_file[path] = top_level_functions(ROOT / path)
            assert function_name in functions_by_file[path], (requirement, node)

        linked_docs = re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", docs)
        assert linked_docs or code_references(docs), requirement
        assert all((DESIGN / path).is_file() for path in linked_docs), (requirement, docs)
        assert all((ROOT / path).is_file() for path in code_references(docs)), (requirement, docs)
        anchors = re.findall(r"\]\(#([^)]+)\)", verification)
        assert anchors, requirement
        assert set(anchors) <= headings, (requirement, verification)


def test_benchmark_register_has_a_recorded_measurement_for_every_case():
    matrix = (DESIGN / "traceability-matrix.md").read_text(encoding="utf-8")
    rows = list(table_rows(matrix, r"BM-[0-9]{2}"))
    results = ROOT / "benchmarks" / "results" / "measurements.json"
    flat_results = results.with_suffix(".csv")
    document = json.loads(results.read_text(encoding="utf-8"))
    assert document["schema"] == "mona.benchmark/1"
    measurements = document["measurements"]
    measured = {
        item["benchmark"] for item in measurements
        if item["tool"] == "mona"
        and isinstance(item["wall_seconds"], (int, float))
        and isinstance(item["cpu_seconds"], (int, float))
    }
    assert {row[0] for row in rows} <= measured

    def trial_key(item):
        return item["benchmark"], item["tool"], item["stage"], str(item["repetition"])

    with flat_results.open(encoding="utf-8", newline="") as stream:
        assert Counter(trial_key(row) for row in csv.DictReader(stream)) == Counter(
            trial_key(row) for row in measurements
        )
    result_paths = {item.relative_to(ROOT).as_posix() for item in (results, flat_results)}
    for requirement, _, _, _, _, _, verification in rows:
        assert result_paths | {requirement} <= set(code_references(verification))



def test_architecture_covers_all_twenty_contracts_and_records_rationale():
    architecture = (DESIGN / "architecture-and-contracts.md").read_text(encoding="utf-8")
    decisions = (DESIGN / "design-decisions.md").read_text(encoding="utf-8")
    contract_ids = re.findall(r"^## (C[0-9]{2}) —", architecture, flags=re.MULTILINE)
    assert contract_ids == [f"C{index:02}" for index in range(1, 21)]
    index = decisions.split("## Contract to decision index", 1)[1]
    indexed_contracts = re.findall(r"^\| (C[0-9]{2}) ", index, flags=re.MULTILINE)
    assert indexed_contracts == contract_ids
    review = decisions.split("## Independent review register", 1)[1].split("\n## ", 1)[0]
    reviewed_lenses = re.findall(r"^\| (.+?) — `[0-9a-f]{7}` \|", review, flags=re.MULTILINE)
    assert reviewed_lenses == [
        "Product", "State model", "Identity", "Reproducibility", "Data safety",
        "Performance", "UX and agent", "Maintenance",
    ]


def test_cli_error_code_index_matches_the_wire_enum():
    architecture = (DESIGN / "architecture-and-contracts.md").read_text(encoding="utf-8")
    errors = architecture.split("### Stable error codes", 1)[1].split("## C18", 1)[0]
    documented = re.findall(r"^\| `([a-z_]+)` \|", errors, flags=re.MULTILINE)
    assert documented == [item.value for item in ErrorCode]
