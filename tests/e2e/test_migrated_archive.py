"""CLI regressions for archive metadata and portable concrete coordinates."""

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import md5
from threading import Event

import httpx
import pytest
from lifecycle_fixtures import (
    add_reference,
    gencode_archive,
    invoke,
    project_cli,
    read_members,
    run_number,
    sequencing_archive,
    snapshot,
    verify_files,
)

ENA = ("GET", "www.ebi.ac.uk", "/ena/portal/api/filereport")
GEO = ("GET", "www.ncbi.nlm.nih.gov", "/geo/query/acc.cgi")


def test_nested_geo_series_deduplicates_links_and_recovers_missing_explicit_sample(
    tmp_path,
    mona_cli,
    mona_origin,
):
    rows = sequencing_archive(mona_origin, 3)
    soft = {
        ("GSE100", "self"): (
            "^SERIES = GSE100\n!Series_sample_id = GSM101\n!Series_sample_id = GSM102\n"
            "!Series_relation = SuperSeries of: GSE200\n!Series_relation = SubSeries of: GSE900\n"
        ),
        ("GSE100", "gsm"): (
            "^SAMPLE = GSM101\n!Sample_relation = SRA: {first}\n"
            "^SAMPLE = GSM999\n!Sample_relation = SRA: ERX999"
        ).format(first=rows[0]["experiment_accession"]),
        (
            "GSM102",
            "self",
        ): f"^SAMPLE = GSM102\n!Sample_relation = SRA: {rows[1]['run_accession']}\n",
        (
            "GSE200",
            "self",
        ): "^SERIES = GSE200\n!Series_relation = SuperSeries of: GSE100\n",
        ("GSE200", "gsm"): (
            "^SAMPLE = GSM101\n!Sample_relation = SRA: {first}\n"
            "^SAMPLE = GSM103\n!Sample_relation = SRA: {third}\n"
        ).format(
            first=rows[0]["experiment_accession"], third=rows[2]["experiment_accession"]
        ),
        ("GSM101", "self"): (
            "^SERIES = GSE100\n!Series_relation = SRA: ERX999\n"
            "^SAMPLE = GSM101\n!Sample_relation = SRA: {first}\n"
            "^SAMPLE = GSM999\n!Sample_relation = SRA: ERX999\n"
        ).format(first=rows[0]["experiment_accession"]),
    }
    geo_calls, ena_calls = [], []

    def geo(request):
        params = request.url.params
        assert params["form"] == "text" and params["view"] == "brief"
        key = params["acc"], params["targ"]
        geo_calls.append(key)
        return httpx.Response(200, text=soft[key])

    def ena(request):
        accession = request.url.params["accession"]
        ena_calls.append(accession)
        hits = [
            row
            for row in rows
            if accession in (row["experiment_accession"], row["run_accession"])
        ]
        assert hits, accession
        return httpx.Response(200, json=hits)

    mona_origin.metadata_routes[GEO] = geo
    mona_origin.metadata_routes[ENA] = ena
    sample = invoke(mona_cli, "search", "geo:GSM101")
    assert [item["accession"] for item in sample["details"]["items"]] == [run_number(1)]
    assert geo_calls == [("GSM101", "self")] and ena_calls == [
        rows[0]["experiment_accession"]
    ]
    geo_calls.clear()
    ena_calls.clear()

    root = tmp_path / "nested-series"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    cli("add", "geo:GSE100", "--key", "reads")
    discovered = cli("search", "geo:GSE100")
    assert {item["accession"] for item in discovered["details"]["items"]} == {
        run_number(i) for i in (1, 2, 3)
    }
    assert set(geo_calls) == set(soft) - {("GSM101", "self")}
    assert len(geo_calls) == 5
    assert sorted(ena_calls) == sorted(
        (
            rows[0]["experiment_accession"],
            rows[1]["run_accession"],
            rows[2]["experiment_accession"],
        )
    )
    cli("sync")
    definition = snapshot(root)
    assert {
        item.sources[0].metadata["geo_sample"]
        for item in read_members(definition).values()
    } == {
        "GSM101",
        "GSM102",
        "GSM103",
    }
    verify_files(root, definition)


def test_ena_renews_an_exact_nested_member_without_reselecting_the_study(
    tmp_path,
    mona_cli,
    mona_origin,
):
    run = run_number(1)
    project = "PRJEB990432"
    payload = b"the archived distribution"
    wrong = b"present but not requested"
    old = f"/old/{run}/lane/reads.bam"
    new = f"/new/{run}/lane/reads.bam"
    sibling = f"/new/{run}/other/reads.bam"
    assert len(payload) == len(wrong)
    mona_origin.payloads.update({new: payload, sibling: wrong})
    accessions = []
    locators = [(old, "retired-token", payload)]

    def report(request):
        accession = request.url.params["accession"]
        accessions.append(accession)
        assert accession in (project, run)
        return httpx.Response(
            200,
            json=[
                {
                    "run_accession": run,
                    "study_accession": project,
                    "submitted_ftp": ";".join(
                        mona_origin.url + path + "?token=" + token
                        for path, token, _ in locators
                    ),
                    "submitted_md5": ";".join(
                        md5(body, usedforsecurity=False).hexdigest()
                        for _, _, body in locators
                    ),
                    "submitted_bytes": ";".join(
                        str(len(body)) for _, _, body in locators
                    ),
                }
            ],
        )

    mona_origin.metadata_routes[ENA] = report
    root = tmp_path / "transient-locator"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    cli(
        "add",
        f"ena:{project}",
        "--distribution",
        "submitted",
        "--member",
        "lane/reads.bam",
    )
    cli("resolve", state="unresolved")
    assert set(accessions) == {project} and not mona_origin.body_calls
    assert "retired-token" not in (root / "mona.pending.json").read_text()

    accessions.clear()
    locators[:] = [(sibling, "sibling-token", wrong), (new, "fresh-token", payload)]
    cli("resume")
    assert set(accessions) == {run}
    fixed = snapshot(root)
    (item,) = fixed.inputs
    assert item.sources[0].member == item.path == "lane/reads.bam"
    assert item.sources[0].url is None
    assert all(
        token not in (root / "inputs.mona.json").read_text()
        for token in (
            "retired-token",
            "fresh-token",
            "sibling-token",
        )
    )
    assert mona_origin.body_calls == {new: 1}
    verify_files(root, fixed)

    locators.pop()
    target = tmp_path / "missing"
    code, absent = mona_cli(
        "restore", root / "inputs.mona.json", "--target", target, "--no-cache"
    )
    assert code != 0 and "source_unavailable" in {
        row["code"] for row in absent["diagnostics"]
    }
    assert not (target / item.path).exists()
    assert mona_origin.body_calls == {new: 1}


def test_same_release_metadata_is_queried_once_per_plan_and_fresh_on_next_plan(
    tmp_path,
    mona_cli,
    mona_origin,
):
    gencode_archive(mona_origin)
    root = tmp_path / "duplicate-catalogue"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    add_reference(cli, 46)
    history = ("GET", "https://www.gencodegenes.org/human/releases.html")
    checksums = (
        "GET",
        "https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_46/MD5SUMS",
    )
    for count in (1, 2):
        plan = cli("plan")
        assert plan["summary"]["logical_inputs"] == 2
        assert (
            mona_origin.metadata_calls[history]
            == mona_origin.metadata_calls[checksums]
            == count
        )
    assert not mona_origin.body_calls


def test_gencode_acquires_explicit_member_from_partial_catalogue(
    tmp_path, mona_cli, mona_origin
):
    references = gencode_archive(mona_origin)
    member = "gencode.v47.annotation.gtf.gz"
    manifest = (
        "GET",
        "https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_47/MD5SUMS",
    )
    payload = references[47][member]
    digest = md5(payload, usedforsecurity=False).hexdigest()
    mona_origin.metadata_replies[manifest] = httpx.Response(
        200,
        text=f"{digest}  ../escape.gtf.gz\n{digest}  part:name.tsv\n{digest}  {member}\n",
    )
    rows = invoke(mona_cli, "search", "gencode:v47", state="partial")
    (selected,) = rows["details"]["items"]
    assert selected["member"] == member
    root = tmp_path / "safe"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    cli("add", "gencode:v47", "--member", member)
    cli("sync")
    verify_files(root, snapshot(root))
    assert mona_origin.body_calls == {
        f"/pub/databases/gencode/Gencode_human/release_47/{member}": 1
    }


def test_gencode_rejects_a_selected_member_with_a_catalogue_path_collision(
    tmp_path, mona_cli, mona_origin
):
    references = gencode_archive(mona_origin)
    member = "gencode.v47.annotation.gtf.gz"
    manifest = (
        "GET",
        "https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_47/MD5SUMS",
    )
    digest = md5(references[47][member], usedforsecurity=False).hexdigest()
    rows = mona_origin.metadata_replies[manifest].text
    mona_origin.metadata_replies[manifest] = httpx.Response(
        200,
        text=f"{rows}\n{digest}  directory/../{member}\n",
    )
    root = tmp_path / "ambiguous"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    cli("add", "gencode:v47", "--member", member)
    code, result = mona_cli("sync", "--project", root)
    assert code != 0 and result["diagnostics"]
    assert not mona_origin.body_calls and not (root / "inputs.mona.json").exists()


def _zenodo_fixture(origin, payload):
    version = "990010"
    member = "results/table[1].tsv"
    path = "/research-table"
    entry = {
        "key": member,
        "size": len(payload),
        "checksum": f"md5:{md5(payload, usedforsecurity=False).hexdigest()}",
        "status": "completed",
        "links": {"content": origin.url + path + "?token=temporary-archive-locator"},
    }
    origin.metadata_replies["GET", f"https://zenodo.org/api/records/{version}"] = (
        httpx.Response(
            200,
            json={
                "id": int(version),
                "metadata": {"version": "1", "access_right": "open"},
            },
        )
    )
    inventory = ("GET", f"https://zenodo.org/api/records/{version}/files")
    origin.metadata_replies[inventory] = httpx.Response(200, json={"entries": [entry]})
    return version, member, path, inventory, entry


def test_zenodo_acquires_explicit_member_without_serializing_its_locator(
    tmp_path, mona_cli, mona_origin
):
    payload = b"key\tvalue\nrow\t1\n"
    version, member, path, inventory, entry = _zenodo_fixture(mona_origin, payload)
    mona_origin.payloads[path] = payload
    mona_origin.metadata_replies[inventory] = httpx.Response(
        200,
        json={"entries": [entry, {**entry, "key": "part:name.tsv"}]},
    )
    rows = invoke(mona_cli, "search", f"zenodo:{version}", state="partial")
    (offered,) = rows["details"]["items"]
    assert offered["member"] == member
    root = tmp_path / "zenodo"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    cli("add", f"zenodo:{offered['accession']}", "--member", offered["member"])
    cli("sync")
    definition = snapshot(root)
    verify_files(root, definition)
    assert mona_origin.body_calls == {path: 1}
    assert "temporary-archive-locator" not in (root / "inputs.mona.json").read_text()

    mona_origin.metadata_replies[inventory] = httpx.Response(
        200,
        json={"entries": [entry, {**entry, "key": f"wrong/../{member}"}]},
    )
    destination = tmp_path / "ambiguous"
    code, failure = mona_cli(
        "restore",
        root / "inputs.mona.json",
        "--target",
        destination,
        "--no-cache",
    )
    assert code != 0 and failure["diagnostics"]
    assert mona_origin.body_calls == {path: 1}
    assert not (destination / definition.inputs[0].path).exists()


@pytest.mark.parametrize("received", [None, b"other", b"longer than expected"])
def test_zenodo_body_integrity_and_unavailable_diagnostics(
    tmp_path, mona_cli, mona_origin, received
):
    version, member, path, _, _ = _zenodo_fixture(mona_origin, b"given")
    if received is not None:
        mona_origin.payloads[path] = received
    root = tmp_path / "zenodo"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    cli("add", f"zenodo:{version}", "--member", member)
    code, failure = mona_cli("sync", "--project", root)
    assert code != 0
    assert "temporary-archive-locator" not in json.dumps(failure)
    assert {row["code"] for row in failure["diagnostics"]} & {
        "content_mismatch",
        "source_unavailable",
        "size_mismatch",
    }
    assert mona_origin.body_calls == {path: 1}
    assert not (root / "inputs.mona.json").exists()
    assert not (root / member).exists()


def test_zenodo_parallel_restore_renews_pinned_version_catalogue_once_per_phase(
    tmp_path, mona_cli, mona_origin
):
    first = b"pinned record bytes"
    second = b"independent member data"
    version, _, path, inventory, entry = _zenodo_fixture(mona_origin, first)
    version_metadata = ("GET", f"https://zenodo.org/api/records/{version}")
    concept = "990009"
    concept_metadata = ("GET", f"https://zenodo.org/api/records/{concept}")
    mona_origin.metadata_replies[version_metadata] = httpx.Response(
        200,
        json={"id": int(version), "conceptrecid": int(concept)},
    )
    mona_origin.metadata_replies[concept_metadata] = httpx.Response(
        200,
        json={"id": int(version), "conceptrecid": int(concept)},
    )
    second_path = "/research-matrix"
    other = {
        **entry,
        "key": "results/matrix.tsv",
        "checksum": f"md5:{md5(second, usedforsecurity=False).hexdigest()}",
        "size": len(second),
        "links": {
            "content": mona_origin.url + second_path + "?token=independent-locator"
        },
    }
    mona_origin.metadata_replies[inventory] = httpx.Response(
        200, json={"entries": [entry, other]}
    )
    mona_origin.payloads.update({path: first, second_path: second})
    root = tmp_path / "zenodo"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    cli("add", f"zenodo:{concept}")
    cli("resolve", state="unresolved")
    mona_origin.metadata_calls.clear()
    mona_origin.metadata_replies[concept_metadata] = httpx.Response(
        200,
        json={"id": int(version) + 1, "conceptrecid": int(concept)},
    )

    resume = Event()
    starts = [Event(), Event()]
    for remote, started in zip((path, second_path), starts, strict=True):
        mona_origin.body_barriers[remote] = (started, resume)
    with ThreadPoolExecutor(1) as worker:
        operation = worker.submit(cli, "resume", "--concurrency", 2)
        try:
            assert all(started.wait(5) for started in starts)
        finally:
            resume.set()
        operation.result(timeout=5)
    fixed = snapshot(root)
    verify_files(root, fixed)
    # The implicit plan and the live locator batch each share one inventory.
    assert mona_origin.metadata_calls == {version_metadata: 2, inventory: 2}
    assert mona_origin.body_calls == {path: 1, second_path: 1}
    assert {item.sources[0].accession for item in fixed.inputs} == {version}


@pytest.mark.parametrize("size", [0, 12])
def test_ena_accepts_a_json_integer_size_without_a_published_digest(
    mona_cli, mona_origin, size
):
    run = run_number(1)
    row = {
        "run_accession": run,
        "fastq_ftp": f"{mona_origin.url}/reads/{run}.fastq.gz",
        "fastq_bytes": size,
        "library_layout": "SINGLE",
    }
    mona_origin.metadata_routes[ENA] = lambda _request: httpx.Response(200, json=[row])
    result = invoke(mona_cli, "search", f"ena:{run}")
    (item,) = result["details"]["items"]
    assert item["size"] == size and item["checksums"] == {}
    assert not mona_origin.body_calls


@pytest.mark.parametrize(
    "malformation",
    [
        "missing-size",
        "empty-member",
        "bad-checksum",
        "negative-size",
        "encoded-separator",
        "overlapping-filename",
    ],
)
def test_ena_rejects_invalid_or_ambiguous_file_lists(
    mona_cli, mona_origin, malformation
):
    run = run_number(1)
    first = f"{mona_origin.url}/reads/{run}/R1.fastq.gz"
    second = f"{mona_origin.url}/reads/{run}/R2.fastq.gz"
    checksum = md5(b"synthetic read", usedforsecurity=False).hexdigest()
    row = {
        "run_accession": run,
        "fastq_ftp": f"{first};{second}",
        "fastq_md5": f"{checksum};{checksum}",
        "fastq_bytes": "12;15",
    }
    row.update(
        {
            "missing-size": {"fastq_bytes": "12"},
            "empty-member": {"fastq_ftp": f"{first};"},
            "bad-checksum": {"fastq_md5": "unexposed-token;unexposed-token"},
            "negative-size": {"fastq_bytes": "-5;0"},
            "encoded-separator": {"fastq_ftp": f"{mona_origin.url}/%2Fother;{second}"},
            "overlapping-filename": {
                "fastq_ftp": f"{first};{first.replace('/reads/', '/renamed/')}"
            },
        }[malformation]
    )
    mona_origin.metadata_routes[ENA] = lambda _request: httpx.Response(200, json=[row])
    code, invalid = mona_cli("search", f"ena:{run}")
    assert code != 0 and invalid["status"] in {"partial", "unknown", "failed"}
    diagnostic = (
        "source_ambiguous"
        if malformation == "overlapping-filename"
        else "source_unverified"
    )
    assert diagnostic in {item["code"] for item in invalid["diagnostics"]}
    assert "unexposed-token" not in json.dumps(invalid)
    assert not mona_origin.body_calls


def test_geo_rejects_an_html_error_body_instead_of_following_its_links(
    mona_cli, mona_origin
):
    mona_origin.metadata_routes[GEO] = lambda _request: httpx.Response(
        200,
        text="<html>Temporary error: link to SRX123</html>",
    )
    code, failure = mona_cli("search", "geo:GSE100")
    assert code != 0 and failure["summary"]["distributions"] == 0
    assert {item["code"] for item in failure["diagnostics"]} == {"source_unverified"}
    assert all("www.ebi.ac.uk" not in url for _, url in mona_origin.metadata_calls)
