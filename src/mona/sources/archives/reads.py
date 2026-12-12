"""Shared validation of read metadata and archive file locators."""

import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, quote, unquote, urlsplit, urlunsplit

from mona.core.errors import DataError

from . import safe_relative

GEO = "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi"
ENA = "https://www.ebi.ac.uk/ena/portal/api/filereport"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
SDL = "https://locate.ncbi.nlm.nih.gov/sdl/2/retrieve"
DISTRIBUTIONS = {"ena_fastq": "fastq", "submitted": "submitted", "sra": "sra"}
ACCESSION = re.compile(r"(?:GSE|GSM|PRJNA|PRJEB|PRJDB|[SED]R[PXRS]|SAMN|SAMEA|SAMD)[0-9]+")
RUN = re.compile(r"[SED]RR[0-9]+")
EXPERIMENT = re.compile(r"\b[SED]RX[0-9]+\b")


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
