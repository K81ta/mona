"""Resolve public sequencing runs and their archive-distributed files."""

import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, quote, unquote, urlsplit, urlunsplit
from xml.etree import ElementTree

import httpx

from ..models import ACCESSION, RUN, DataError, SpecError
from . import LocatedSource, private_get, private_head, safe_relative

GEO = "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi"
ENA = "https://www.ebi.ac.uk/ena/portal/api/filereport"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
SDL = "https://locate.ncbi.nlm.nih.gov/sdl/2/retrieve"
DISTRIBUTIONS = {"ena_fastq": "fastq", "submitted": "submitted", "sra": "sra"}
IDS = ("run_accession", "experiment_accession", "sample_accession")
EXPERIMENT = re.compile(r"\b[SED]RX[0-9]+\b")
SRA_RELATION = re.compile(r"\b[SED]R[RX][0-9]+\b")
SAMPLE = re.compile(r"(?:SAM(?:N|EA|D)|[SED]RS)[0-9]+")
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
    document = response.text
    if document.lstrip().startswith(("<", "{", "[")):
        raise DataError(f"Invalid GEO record for {accession}")
    return document.splitlines()


def _geo_experiments(client, accession):
    """Map experiment or run IDs to their GEO samples using sample-level relations."""
    series = [accession]
    visited = set()
    experiments = {}

    def add_relations(lines, linked=None):
        sample = None
        found = set()
        for line in lines:
            if line.startswith("^"):
                match = re.fullmatch(r"\^SAMPLE\s*=\s*(GSM[0-9]+)\s*", line)
                sample = match[1] if match and (linked is None or match[1] in linked) else None
                if sample:
                    found.add(sample)
            elif sample and line.startswith("!Sample_relation") and "SRA:" in line:
                for experiment in SRA_RELATION.findall(line):
                    if experiments.setdefault(experiment, sample) != sample:
                        # A shared library has no single GEO sample accession.
                        experiments[experiment] = ""
        return found

    while series:
        current = series.pop()
        if current in visited:
            continue
        visited.add(current)
        if current.startswith("GSE"):
            metadata = _geo_records(client, current, "self")
            linked = {sample for line in metadata if line.startswith("!Series_sample_id")
                      for sample in re.findall(r"\bGSM[0-9]+\b", line)}
            for line in metadata:
                if not linked and line.startswith("!Series_relation") and "SuperSeries of:" in line:
                    series.extend(
                        re.findall(
                            r"\bGSE[0-9]+\b", line.partition("SuperSeries of:")[2]
                        )
                    )
            found = add_relations(_geo_records(client, current, "gsm"), linked or None)
            for sample in sorted(linked - found):
                add_relations(_geo_records(client, sample, "self"), {sample})
        else:
            add_relations(_geo_records(client, current, "self"), {current})
    return experiments


def _catalogue(client, accession, distribution):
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
        rows = _ena_report(client, target, distribution)
        # The NCBI catalog can contain publicly available runs missing from ENA.
        if not rows and RUN.fullmatch(target):
            rows = [{"run_accession": target}]
        if not rows:
            unresolved.append(target)
        for row in rows:
            run = row["run_accession"]
            previous, geo_sample = runs.setdefault(run, (row, sample))
            if previous != row:
                raise DataError(f"Conflicting ENA records for {run}")
            if geo_sample != sample:
                runs[run] = (row, "")
    if not sources:
        unresolved.append(accession)
    return runs, unresolved


def _ena_report(client, target, distribution, *, fresh=False):
    fields = (*IDS, *(f"{DISTRIBUTIONS[distribution]}_{field}" for field in ("ftp", "md5", "bytes")))
    response = private_get(client, ENA, {
        "accession": target, "result": "read_run", "fields": ",".join(fields),
        "format": "json", "limit": 0,
    }, fresh=fresh)
    rows = _json(response, "ENA")
    if not isinstance(rows, list):
        raise DataError(f"Invalid ENA file report for {target}")
    for row in rows:
        if not isinstance(row, dict) or not RUN.fullmatch(str(row.get("run_accession", ""))):
            raise DataError(f"Invalid run accession in ENA file report for {target}")
        run = row["run_accession"]
        experiment = row.get("experiment_accession", "")
        if (RUN.fullmatch(target) and run != target) or (
            EXPERIMENT.fullmatch(target) and experiment != target
        ):
            raise DataError(f"ENA record for {run} does not match {target}")
        for field, value, pattern in (("experiment", experiment, EXPERIMENT),
                                      ("sample", row.get("sample_accession"), SAMPLE)):
            if value not in (None, "") and (
                not isinstance(value, str) or not pattern.fullmatch(value)
            ):
                raise DataError(f"Invalid {field} accession for {run}")
    return rows


def _url_parts(url):
    try:
        parts = urlsplit(url)
        if parts.port == 0:
            raise ValueError("Invalid public port")
        return parts
    except ValueError as exc:
        raise DataError("Invalid archive URL") from exc


def _https(url):
    if "://" not in url:
        url = "https://" + url
    parsed = _url_parts(url)
    if (
        parsed.scheme not in {"https", "ftp", "http"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or re.search(r"[\s\\]", url)
    ):
        raise DataError("Invalid public archive file URL")
    return urlunsplit(parsed._replace(scheme="https"))


def _time(value):
    try:
        if isinstance(value, (float, int)) or str(value).isdecimal():
            timestamp = float(value)
            if timestamp >= 10**12:
                timestamp /= 1000
            return datetime.fromtimestamp(timestamp, UTC)
        parsed = datetime.fromisoformat(str(value))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _expired(url, explicit=None):
    now = datetime.now(UTC)
    if explicit:
        expiry = _time(explicit)
        if expiry is None or expiry <= now:
            return True
    query = {key.lower(): values[0] for key, values in parse_qs(_url_parts(url).query).items()}
    for key in ("expires", "expiry", "expiration", "expirationdate"):
        if key in query and (expiry := _time(query[key])) is not None and expiry <= now:
            return True
    for prefix in ("x-amz-", "x-goog-"):
        try:
            date = datetime.strptime(query[prefix + "date"], "%Y%m%dT%H%M%SZ")
            expires = date.replace(tzinfo=UTC) + timedelta(seconds=int(query[prefix + "expires"]))
            if expires <= now:
                return True
        except (KeyError, ValueError, OverflowError):
            continue
    return False


def _normalized_name(run, name):
    return isinstance(name, str) and name.rsplit("/", 1)[-1] in (run, run + ".sra")


def _normalized_member(run, name, url):
    return (_normalized_name(run, name) and not re.search(
        r"sra[-_]?lite|no[-_]?qual|(?:^|[/_.-])lite(?:[/_.-]|$)",
        unquote(_url_parts(url).netloc + _url_parts(url).path), re.IGNORECASE))


def _file(filename, url, size, md5, *, sha256=None):
    entry = {"member": safe_relative(filename)}
    if url is not None:
        entry["transfer_url"] = url
    if size not in (None, ""):
        if not re.fullmatch(r"[0-9]+", str(size)):
            raise DataError(f"Invalid byte count for {filename}")
        entry["size_bytes"] = int(size)
    if sha256 not in (None, ""):
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            raise DataError(f"Invalid SHA-256 for {filename}")
        entry["checksum"] = f"sha256:{sha256.lower()}"
    if md5 not in (None, ""):
        if not isinstance(md5, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", md5):
            raise DataError(f"Invalid MD5 for {filename}")
        entry.setdefault("checksum", f"md5:{md5.lower()}")
    return entry


def _catalogue_member(filename, run, diagnostic):
    try:
        return safe_relative(filename)
    except DataError:
        if diagnostic is None:
            raise
        diagnostic(f"{run}: ignoring an unsafe reads catalogue path")
        return None


def _ena_member(run, url):
    # ENA submitted files can carry subdirectories after the run directory.
    # Keep those directories but omit the archive's storage hierarchy.
    parts = [unquote(part) for part in _url_parts(url).path.split("/")[1:]]
    if any("/" in part for part in parts):
        raise DataError(f"Invalid archive filename for {run}")
    start = max((i + 1 for i, part in enumerate(parts[:-1]) if part == run), default=len(parts) - 1)
    return "/".join(parts[start:])


def _ena_files(row, distribution, *, member=None, diagnostic=None):
    prefix = DISTRIBUTIONS[distribution]
    values = []
    for key in ("ftp", "md5", "bytes"):
        field = f"{prefix}_{key}"
        value = row.get(field)
        if value is None:
            value = ""
        elif key == "bytes" and type(value) is int:
            value = str(value)
        if not isinstance(value, str):
            raise DataError(f"Invalid ENA {field} for {row['run_accession']}")
        values.append(value)
    if not any(values):
        return []
    urls, md5s, sizes = [value.split(";") for value in values]
    if not values[1]:
        md5s = [""] * len(urls)
    if not values[2]:
        sizes = [""] * len(urls)
    if not all(urls) or not (len(urls) == len(md5s) == len(sizes)):
        raise DataError(f"Incomplete ENA {distribution} metadata for {row['run_accession']}")
    files = []
    run = row["run_accession"]
    for url, md5, size in zip(urls, md5s, sizes, strict=True):
        url = _https(url)
        try:
            filename = _ena_member(run, url)
        except DataError:
            if diagnostic is None and member is None:
                raise
            if diagnostic is not None:
                diagnostic(f"{run}: ignoring an unsafe reads catalogue path")
            continue
        if member is not None and filename != member:
            continue
        if _catalogue_member(filename, run, diagnostic) is None:
            continue
        # The normalized ENA fields must also identify the requested run's SRA
        # member. Never accept a Lite path or a filename for another run.
        if distribution == "sra" and not _normalized_member(run, filename, url):
            continue
        if _expired(url):
            return []
        files.append(_file(filename, url, size, md5))
    return files


def _public_s3(url):
    parts = _url_parts(url)
    if re.fullmatch(r"sra-pub-src-[0-9]+", parts.netloc):
        key = quote(unquote(parts.path), safe="/")
        return f"https://{parts.netloc}.s3.amazonaws.com{key}"
    return ""


def _public_original(client, node, *, fresh=False):
    direct = node.get("url")
    urls = [direct] if direct else []
    for alternative in node.findall("Alternatives"):
        url = alternative.get("url", "")
        if url.startswith("s3://") or (
            alternative.get("access_type", "").lower() in {"anonymous", "public"}
            and url
        ):
            urls.append(url)
    for remote in dict.fromkeys(urls):
        if remote.startswith("s3://"):
            remote = _public_s3(remote)
        if not remote.startswith(("http://", "https://", "ftp://")):
            continue
        url = _https(remote)
        if _expired(url):
            continue
        try:
            response = private_head(client, url, fresh=fresh)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in UNAVAILABLE:
                continue
            raise
        size = node.get("size") or response.headers.get("content-length")
        return _file(node.get("filename"), url, size, node.get("md5"), sha256=node.get("sha256"))
    return None


def _submitted(client, run, *, member=None, fresh=False, diagnostic=None):
    response = private_get(client, EFETCH, {"db": "sra", "id": run, "retmode": "xml"}, fresh=fresh)
    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError as exc:
        raise DataError(f"Invalid NCBI run record for {run}") from exc
    if next(root.iter("ERROR"), None) is not None:
        raise DataError(f"NCBI run lookup failed for {run}")
    if root.tag not in ("EXPERIMENT_PACKAGE_SET", "EXPERIMENT_PACKAGE"):
        raise DataError(f"Invalid NCBI run record for {run}")
    files = []
    for package in root.findall(".//EXPERIMENT_PACKAGE") or [root]:
        for node in package.findall(f".//RUN[@accession='{run}']/SRAFiles/SRAFile[@supertype='Original']"):
            if member is not None and node.get("filename") != member:
                continue
            if _catalogue_member(node.get("filename"), run, diagnostic) is None:
                continue
            file = _public_original(client, node, fresh=fresh)
            if file is None:
                return []
            for field, element, pattern in (("experiment", "EXPERIMENT", EXPERIMENT),
                                           ("sample", "SAMPLE", SAMPLE)):
                record = package.find(element)
                if record is not None and pattern.fullmatch(record.get("accession", "")):
                    file[field] = record.get("accession")
            files.append(file)
    return files


def _sdl_records(record, field, run):
    values = record.get(field)
    if not isinstance(values, list) or not all(
        isinstance(item, dict) for item in values
    ):
        raise DataError(f"Invalid SDL {field} array for {run}")
    return values


def _requires(value):
    return value not in (None, "", False, 0, "0", "false", "False", "no")


def _lite(record):
    return (any(_requires(record.get(key)) for key in ("noqual", "noQual", "no_qual"))
            or str(record.get("quality", "")).casefold() in {"lite", "noqual", "simplified", "reduced"})


def _sdl(client, run, *, member=None, fresh=False, metadata_only=False, diagnostic=None):
    params = {"acc": run, "capability": "zqa:r", "filetype": "sra", "accept-alternate-locations": "yes"}
    if metadata_only:
        params["meta-only"] = "yes"
    response = private_get(client, SDL, params, fresh=fresh)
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
            raise DataError(f"Invalid SDL status for {run}")
        if status in UNAVAILABLE:
            continue
        if status != 200:
            raise DataError(f"SDL returned status {status} for {run}")
        for node in _sdl_records(result, "files", run):
            if (
                node.get("type") != "sra"
                or not _normalized_name(run, node.get("name"))
                or _lite(node)
                or node.get("accession", run) != run
                or (member is not None and node.get("name") != member)
                or str(node.get("object", "")).startswith(("sragap|", "sragap_files|"))
            ):
                continue
            if _catalogue_member(node["name"], run, diagnostic) is None:
                continue
            if metadata_only and ("locations" not in node or node["locations"] == []):
                files.append(_file(node["name"], None, node.get("size"), node.get("md5"),
                                   sha256=node.get("sha256")))
                continue
            links = []
            for location in _sdl_records(node, "locations", run):
                url = location.get("link", "")
                if not isinstance(url, str):
                    raise DataError(f"Invalid SDL location link for {run}")
                if (
                    not url.startswith("https://")
                    or _requires(location.get("ceRequired"))
                    or _requires(location.get("payRequired"))
                    or _requires(location.get("rehydrationRequired"))
                    or "encryptedForProjectId" in location
                    or location.get("region") == "dbgap"
                    or _lite(location)
                ):
                    continue
                url = _https(url)
                expiry = location.get("expirationDate") or location.get("expiration")
                if not _normalized_member(run, node["name"], url) or _expired(url, expiry):
                    continue
                parts = _url_parts(url)
                signed = bool(
                    expiry
                    or parts.query
                    or parts.fragment
                    or parts.path.startswith("/sdlr/")
                )
                links.append((signed, url))
            if links:
                _, url = min(links)
                file = _file(
                    node["name"],
                    url,
                    node.get("size"),
                    node.get("md5"),
                    sha256=node.get("sha256"),
                )
                files.append(file)
    if len(files) > 1:
        raise DataError(f"Multiple normalized SDL files for {run}")
    return files


def _sdl_selection(client, run, *, diagnostic=None):
    files = _sdl(client, run, metadata_only=True, diagnostic=diagnostic)
    if not files or "transfer_url" in files[0]:
        return files
    # The SDL metadata-only response can include files that require dbGaP
    # authorization or cloud charges. Ask for locations only when needed to
    # establish that the selected normalized member is publicly retrievable.
    file, = files
    located = _sdl(client, run, member=file["member"])
    if not located:
        return []
    location, = located
    return [location | file]


def _distribution(client, row, distribution, *, diagnostic=None):
    files = _ena_files(row, distribution, diagnostic=diagnostic)
    if files:
        return "ena", files
    run = row["run_accession"]
    if distribution == "submitted":
        return "ncbi", _submitted(client, run, diagnostic=diagnostic)
    if distribution == "sra":
        return "ncbi", _sdl_selection(client, run, diagnostic=diagnostic)
    return "ena", []


def _distribution_name(distribution):
    if distribution is None:
        return "ena_fastq"
    if distribution not in DISTRIBUTIONS:
        raise SpecError(f"Unsupported reads distribution: {distribution}")
    return distribution


def _discover(client, accession, distribution, *, diagnostic=None):
    runs, unresolved = _catalogue(client, accession, distribution)
    available = []
    missing = {}
    for run, (row, sample) in sorted(runs.items()):
        try:
            archive, entries = _distribution(client, row, distribution, diagnostic=diagnostic)
        except DataError as exc:
            raise DataError(f"{run}: {exc}") from exc
        if not entries:
            missing[run] = _ids(row, sample)
        members = set()
        for entry in sorted(entries, key=lambda file: file["member"]):
            member = entry["member"]
            if member in members:
                raise DataError(f"Conflicting reads members: {run}/{member}")
            members.add(member)
            identity = dict(run=run, archive=archive, **_ids(row, sample, entry))
            available.append((identity, entry))

    diagnostics = []
    if unresolved:
        diagnostics.append(f"No public runs for: {', '.join(unresolved)}")
    if missing:
        diagnostics.append(f"No public {distribution} files for: {', '.join(missing)}")
    if not runs:
        raise SpecError("\n".join(diagnostics))
    return available, missing, diagnostics


def _ids(row, geo_sample, file=None):
    file = file or {}
    return {key: value for key, value in (
        ("experiment", row.get("experiment_accession") or file.get("experiment")),
        ("sample", row.get("sample_accession") or file.get("sample")),
        ("geo_sample", geo_sample),
    ) if value}


def search_reads(client, accession, distribution=None, *, diagnostic=None):
    distribution = _distribution_name(distribution)
    available, missing, diagnostics = _discover(client, accession, distribution, diagnostic=diagnostic)
    rows = [
        dict(accession=accession, distribution=distribution, file=file["member"], size_bytes=file.get("size_bytes"),
             checksum=file.get("checksum"), status="ok", **identity)
        for identity, file in available
    ]
    rows.extend(dict(accession=accession, run=run, distribution=distribution, status="unavailable", **ids)
                for run, ids in missing.items())
    return sorted(rows, key=lambda row: row["run"]), diagnostics, bool(diagnostics)


def resolve_reads(client, _name, spec):
    distribution = _distribution_name(spec.get("distribution"))
    available, _, errors = _discover(client, spec["accession"], distribution)
    if errors:
        raise SpecError("\n".join(errors))
    return {"files": [
        {"kind": "reads", "archive": identity["archive"], "run": identity["run"],
         "distribution": distribution, "member": entry["member"]}
        for identity, entry in available
    ]}


def locate_read(client, source):
    run, member, archive, distribution = (source[key] for key in ("run", "member", "archive", "distribution"))
    if not RUN.fullmatch(run):
        raise DataError("Invalid run identity")
    if archive == "ena":
        rows = _ena_report(client, run, distribution, fresh=True)
        if rows and any(row != rows[0] for row in rows[1:]):
            raise DataError(f"Conflicting ENA records for {run}")
        files = _ena_files(rows[0], distribution, member=member) if rows else []
    elif archive == "ncbi" and distribution == "submitted":
        files = _submitted(client, run, member=member, fresh=True)
    elif archive == "ncbi" and distribution == "sra":
        files = _sdl(client, run, member=member, fresh=True)
    else:
        files = []
    matches = [entry for entry in files if entry["member"] == member and "transfer_url" in entry]
    if len(matches) == 1:
        entry = matches[0]
        return LocatedSource(entry["transfer_url"], entry.get("size_bytes"), entry.get("checksum"))
    raise DataError(f"{archive} {distribution} file {run}/{member} has no unique public location")
