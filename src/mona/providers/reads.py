"""Resolve public sequencing runs and their archive-distributed files."""

import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from xml.etree import ElementTree

import httpx

from ..models import DataError, SpecError

GEO = "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi"
ENA = "https://www.ebi.ac.uk/ena/portal/api/filereport"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
SDL = "https://locate.ncbi.nlm.nih.gov/sdl/2/retrieve"
FORMATS = {"ena_fastq": "fastq", "submitted": "submitted", "sra": "sra"}
FIELDS = ",".join(
    ["run_accession", "experiment_accession"]
    + [
        f"{prefix}_{field}"
        for prefix in FORMATS.values()
        for field in ("ftp", "md5", "bytes")
    ]
)
ACCESSION = re.compile(r"(?:GS[EM]|PRJ(?:NA|EB|DB)|[SED]R[PXR]|SAM(?:N|EA|D))[0-9]+")
RUN = re.compile(r"[SED]RR[0-9]+")
EXPERIMENT = re.compile(r"\b[SED]RX[0-9]+\b")
UNAVAILABLE = {401, 403, 404, 410}


def _json(response, source):
    try:
        return response.json()
    except ValueError as exc:
        raise DataError(f"Invalid {source} JSON response") from exc


def _geo_records(client, accession, target):
    response = client.get(
        GEO, params={"acc": accession, "targ": target, "form": "text", "view": "brief"}
    )
    return response.text.splitlines()


def _geo_experiments(client, accession):
    """Map experiment IDs to samples, retaining only sample-level SRA relations."""
    series = [accession]
    visited = set()
    experiments = {}
    while series:
        current = series.pop()
        if current in visited:
            continue
        visited.add(current)
        if current.startswith("GSE"):
            for line in _geo_records(client, current, "self"):
                if line.startswith("!Series_relation") and "SuperSeries of:" in line:
                    series.extend(
                        re.findall(
                            r"\bGSE[0-9]+\b", line.partition("SuperSeries of:")[2]
                        )
                    )
            samples = _geo_records(client, current, "gsm")
        else:
            samples = _geo_records(client, current, "self")
        sample = None
        for line in samples:
            if line.startswith("^"):
                match = re.fullmatch(r"\^SAMPLE\s*=\s*(GSM[0-9]+)\s*", line)
                sample = match[1] if match else None
            elif sample and line.startswith("!Sample_relation") and "SRA:" in line:
                if current.startswith("GSM") and current != sample:
                    continue
                for experiment in EXPERIMENT.findall(line):
                    if experiments.setdefault(experiment, sample) != sample:
                        # A shared library has no single GEO sample accession.
                        experiments[experiment] = ""
    return experiments


def _catalogue(client, accession):
    if not isinstance(accession, str) or not ACCESSION.fullmatch(accession):
        raise SpecError(f"Unsupported reads accession: {accession}")
    sources = (
        _geo_experiments(client, accession)
        if accession.startswith("GS")
        else {accession: ""}
    )
    runs = {}
    unresolved = []
    for target, sample in sorted(sources.items()):
        response = client.get(
            ENA,
            params={
                "accession": target,
                "result": "read_run",
                "fields": FIELDS,
                "format": "json",
                "limit": 0,
            },
        )
        rows = _json(response, "ENA")
        if not isinstance(rows, list):
            raise DataError(f"Invalid ENA file report for {target}")
        if not rows:
            unresolved.append(target)
        for row in rows:
            if not isinstance(row, dict) or not RUN.fullmatch(
                str(row.get("run_accession", ""))
            ):
                raise DataError(
                    f"Invalid run accession in ENA file report for {target}"
                )
            run = row["run_accession"]
            experiment = row.get("experiment_accession", "")
            if (RUN.fullmatch(target) and run != target) or (
                EXPERIMENT.fullmatch(target) and experiment != target
            ):
                raise DataError(f"ENA record for {run} does not match {target}")
            if experiment is not None and (
                not isinstance(experiment, str)
                or (experiment and not EXPERIMENT.fullmatch(experiment))
            ):
                raise DataError(f"Invalid experiment accession for {run}: {experiment}")
            if runs.setdefault(run, (row, sample)) != (row, sample):
                raise DataError(f"Conflicting ENA records for {run}")
    if not sources:
        unresolved.append(accession)
    return runs, unresolved


def _url_parts(url):
    try:
        return urlsplit(url)
    except ValueError as exc:
        raise DataError(f"Invalid archive URL: {url!r}") from exc


def _https(url):
    if "://" not in url:
        url = "https://" + url
    parsed = _url_parts(url)
    if (
        parsed.scheme not in {"https", "ftp", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise DataError(f"Invalid public file URL: {url}")
    return urlunsplit(parsed._replace(scheme="https"))


def _file(filename, url, size, md5):
    if (
        not isinstance(filename, str)
        or not filename
        or filename in {".", ".."}
        or re.search(r"[/\\\x00-\x1f\x7f]", filename)
    ):
        raise DataError(f"Invalid archive filename: {filename!r}")
    entry = {"filename": filename, "url": url}
    if size not in (None, ""):
        if not re.fullmatch(r"[0-9]+", str(size)):
            raise DataError(f"Invalid byte count for {filename}: {size!r}")
        entry["size_bytes"] = int(size)
    if md5 is not None and md5 != "":
        if not isinstance(md5, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", md5):
            raise DataError(f"Invalid MD5 for {filename}: {md5!r}")
        entry["checksum"] = f"md5:{md5.lower()}"
    return entry


def _ena_files(row, format):
    prefix = FORMATS[format]
    values = []
    for key in ("ftp", "md5", "bytes"):
        field = f"{prefix}_{key}"
        value = row.get(field)
        if value is None:
            value = ""
        elif key == "bytes" and type(value) is int:
            value = str(value)
        if not isinstance(value, str):
            raise DataError(
                f"Invalid ENA {field} for {row['run_accession']}: {value!r}"
            )
        values.append(value)
    if not any(values):
        return []
    urls, md5s, sizes = [value.split(";") for value in values]
    if not values[1]:
        md5s = [""] * len(urls)
    if not values[2]:
        sizes = [""] * len(urls)
    if not all(urls) or not (len(urls) == len(md5s) == len(sizes)):
        raise DataError(f"Incomplete ENA {format} metadata for {row['run_accession']}")
    files = []
    for url, md5, size in zip(urls, md5s, sizes, strict=True):
        url = _https(url)
        filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        files.append(_file(filename, url, size, md5))
    return files


def _public_original(client, node):
    direct = node.get("url")
    urls = [direct] if direct else []
    for alternative in node.findall("Alternatives"):
        url = alternative.get("url", "")
        if url.startswith("s3://"):
            parts = _url_parts(url)
            if re.fullmatch(r"sra-pub-src-[0-9]+", parts.netloc):
                key = quote(unquote(parts.path), safe="/")
                urls.append(f"https://{parts.netloc}.s3.amazonaws.com{key}")
        elif (
            alternative.get("access_type", "").lower() in {"anonymous", "public"}
            and url
        ):
            urls.append(url)
    for remote in dict.fromkeys(urls):
        if not remote.startswith(("http://", "https://", "ftp://")):
            continue
        url = _https(remote)
        try:
            response = client.head(url)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in UNAVAILABLE:
                continue
            raise
        size = node.get("size") or response.headers.get("content-length")
        return _file(node.get("filename"), url, size, node.get("md5"))
    return None


def _submitted(client, run):
    try:
        response = client.get(EFETCH, params={"db": "sra", "id": run, "retmode": "xml"})
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in UNAVAILABLE:
            return []
        raise
    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError as exc:
        raise DataError(f"Invalid NCBI run record for {run}") from exc
    if (error := root.find(".//ERROR")) is not None:
        raise DataError(f"NCBI run lookup failed for {run}: {error.text}")
    files = []
    for node in root.findall(
        f".//RUN[@accession='{run}']/SRAFiles/SRAFile[@supertype='Original']"
    ):
        file = _public_original(client, node)
        if file is None:
            return []
        files.append(file)
    return files


def _sdl_records(record, field, run):
    values = record.get(field)
    if not isinstance(values, list) or not all(
        isinstance(item, dict) for item in values
    ):
        raise DataError(f"Invalid SDL {field} array for {run}")
    return values


def _sdl(client, run):
    try:
        response = client.get(
            SDL,
            params={
                "acc": run,
                "capability": "zqa:r",
                "accept-alternate-locations": "yes",
            },
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in UNAVAILABLE:
            return []
        raise
    payload = _json(response, "SDL")
    if not isinstance(payload, dict):
        raise DataError(f"Invalid SDL response for {run}")
    results = [
        item
        for item in _sdl_records(payload, "result", run)
        if item.get("bundle") == run
    ]
    if not results:
        raise DataError(f"SDL did not return requested run {run}")
    files = []
    for result in results:
        status = result.get("status")
        if type(status) is not int:
            raise DataError(f"Invalid SDL status for {run}: {status!r}")
        if status in UNAVAILABLE:
            continue
        if status != 200:
            raise DataError(f"SDL returned status {status} for {run}")
        for node in _sdl_records(result, "files", run):
            if (
                node.get("type") != "sra"
                or node.get("name") not in (run, run + ".sra")
                or node.get("noqual")
                or node.get("accession", run) != run
            ):
                continue
            links = []
            for location in _sdl_records(node, "locations", run):
                url = location.get("link")
                if not isinstance(url, str):
                    raise DataError(f"Invalid SDL location link for {run}")
                if (
                    not url.startswith("https://")
                    or location.get("ceRequired")
                    or location.get("payRequired")
                    or "encryptedForProjectId" in location
                ):
                    continue
                parts = _url_parts(url)
                signed = bool(
                    location.get("expirationDate")
                    or parts.query
                    or parts.path.startswith("/sdlr/")
                )
                links.append((signed, url))
            if links:
                signed, url = min(links)
                file = _file(
                    node["name"],
                    f"sdl://{run}" if signed else url,
                    node.get("size"),
                    node.get("md5"),
                )
                files.append((file, url))
    if len(files) > 1:
        raise DataError(f"Multiple normalized SDL files for {run}")
    return files


def fresh_sdl_url(run, file_dict):
    if (
        not RUN.fullmatch(run)
        or file_dict.get("run") != run
        or file_dict.get("url") != f"sdl://{run}"
    ):
        raise DataError(f"Invalid locked SDL identity for {run}")
    with httpx.Client(follow_redirects=True, timeout=30) as client:
        for resolved, url in _sdl(client, run):
            # SDL reports MD5 when available. A locally pinned SHA-256 is
            # checked against the payload after transfer.
            if file_dict.get("checksum", "").startswith("md5:") and resolved.get("checksum") != file_dict["checksum"]:
                continue
            if resolved["filename"] == file_dict["filename"] and (
                "size_bytes" not in resolved or resolved["size_bytes"] == file_dict.get("size_bytes")
            ):
                return url
    raise DataError(f"Normalized SDL file for {run} no longer matches lock")


def _distribution(client, row, format):
    files = _ena_files(row, format)
    if files:
        return "ena", files
    run = row["run_accession"]
    if format == "submitted" and run.startswith(("SRR", "DRR")):
        return "ncbi", _submitted(client, run)
    if format == "sra":
        return "ncbi", [file for file, _ in _sdl(client, run)]
    return "ena", []


def _formats(format):
    if format is None:
        return FORMATS
    if format not in FORMATS:
        raise SpecError(f"Unsupported reads format: {format}")
    return [format]


def _available(client, runs, format):
    available = []
    missing = []
    for run, (row, sample) in sorted(runs.items()):
        archive, files = _distribution(client, row, format)
        if files:
            available.append((run, row, sample, archive, files))
        else:
            missing.append(run)
    return available, missing


def _missing_errors(unresolved, format, missing):
    errors = []
    if unresolved:
        errors.append(f"No public runs for: {', '.join(unresolved)}")
    if missing:
        errors.append(f"No public {format} files for: {', '.join(missing)}")
    return errors


def search_reads(client, accession, format=None):
    formats = _formats(format)
    runs, unresolved = _catalogue(client, accession)
    rows = []
    diagnostics = []
    incomplete = bool(unresolved)
    for distribution in formats:
        available, missing = _available(client, runs, distribution)
        for run, _, _, archive, files in available:
            rows.append({
                "run": run,
                "archive": archive,
                "format": distribution,
                "files": len(files),
                "size_bytes": (sum(f["size_bytes"] for f in files)
                               if all("size_bytes" in f for f in files) else None),
            })
        diagnostics.append(
            f"{distribution}: {len(runs)} known run(s), {len(available)} available, {len(missing)} missing"
        )
        diagnostics.extend(_missing_errors([], distribution, missing))
        if format and missing:
            incomplete = True
    diagnostics.extend(_missing_errors(unresolved, format, []))
    rows.sort(key=lambda row: row["run"])
    return rows, diagnostics, incomplete


def resolve_reads(client, name, spec):
    accession = spec["accession"]
    format = spec.get("format")
    if format not in FORMATS:
        raise SpecError(f"Unsupported reads format: {format}")
    runs, unresolved = _catalogue(client, accession)
    available, missing = _available(client, runs, format)
    errors = _missing_errors(unresolved, format, missing)
    if errors:
        raise SpecError("\n".join(errors))
    paths = set()
    files = []
    for run, row, sample, _, entries in available:
        for entry in sorted(entries, key=lambda f: f["filename"]):
            filename = entry["filename"]
            path = f"{name}/{run}/{filename}"
            if path in paths:
                raise SpecError(f"Conflicting reads destination: {path}")
            paths.add(path)
            entry.update(run=run, path=path)
            if sample:
                entry["geo_sample"] = sample
            if row.get("experiment_accession"):
                entry["experiment"] = row["experiment_accession"]
            files.append(entry)
    return {
        "name": name,
        "category": "reads",
        "provider": "ena",
        "accession": accession,
        "format": format,
        "spec": dict(spec),
        "files": files,
    }
