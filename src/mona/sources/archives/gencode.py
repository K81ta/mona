"""GENCODE release history, assembly labels, and published file inventories."""

import re
from html.parser import HTMLParser

from mona.core.errors import DataError

from . import (
    catalog_text,
    checksums,
    file_format,
    inventory_member_location,
    make_row,
    metadata_matches,
    normalized,
)

FTP = "https://ftp.ebi.ac.uk/pub/databases/gencode"
SPECIES = (("human", "Homo sapiens", 9606), ("mouse", "Mus musculus", 10090))


class ReleaseHistory(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.cells = []
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.cells = []
        elif tag == "td":
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None:
            self.cells.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and len(self.cells) >= 5:
            self.rows.append(self.cells)


def search(client, spec, query=None):
    rows = []
    for organism, species, taxon in SPECIES:
        if "species" in spec and normalized(spec["species"]) not in {normalized(species), organism}:
            continue
        if "taxon" in spec and str(taxon) != str(spec["taxon"]):
            continue
        wanted = str(spec.get("release", "")).upper().removeprefix("V")
        if not wanted:
            for value in (str(spec.get("annotation", "")), (query or "") if query not in ("9606", "10090") else ""):
                match = re.fullmatch(r"(?:gencode[. ]|v)?v?(M?\d+[A-Z]?)", value, re.IGNORECASE)
                if match:
                    wanted = match[1].upper()
                    break
        if wanted and not re.fullmatch(r"M?\d+[A-Z]?", wanted):
            continue
        if wanted and (organism == "mouse") != wanted.startswith("M"):
            continue
        history = ReleaseHistory()
        history.feed(client.get(f"https://www.gencodegenes.org/{organism}/releases.html").text)
        releases = [row for row in history.rows if re.fullmatch(r"M?\d+[a-z]?", row[1], re.IGNORECASE)]
        if not releases:
            raise DataError(f"No releases in the GENCODE {organism} release history")
        for row in releases if wanted else releases[:1]:
            release, assembly = row[1], row[4]
            if wanted and wanted != release.upper():
                continue
            directory = f"{FTP}/Gencode_{organism}/release_{release}"
            metadata = {"provider": "gencode", "unit": _unit(organism, release), "species": species, "taxon": taxon,
                        "assembly": assembly, "release": release, "annotation": f"GENCODE {release}"}
            aliases = {"species": [organism], "assembly": [assembly.split(".p")[0]],
                       "annotation": [release, "v" + release, "gencode.v" + release],
                       "release": ["v" + release]}
            if not metadata_matches(metadata, {k: v for k, v in spec.items() if k != "format"}, aliases):
                continue
            url = f"{directory}/MD5SUMS"
            document = catalog_text(client, url)
            if document is None:
                continue
            entries = checksums(document, url, diagnostic=spec.get("diagnostic"),
                                exact_members=spec.get("exact_members", ()))
            for path, checksum in entries.items():
                result = make_row(metadata, directory, path, checksum)
                if spec.get("format") and file_format("f." + str(spec["format"])) != result["format"]:
                    continue
                fields = [species, organism, str(taxon), assembly, release, result["annotation"],
                          result["format"], path]
                if not query or normalized(query) in normalized(" ".join(fields)):
                    rows.append(result)
    return rows


def _unit(organism, release):
    return f"gencode:{organism}:{release}"


def locate(client, source, member):
    release = source["release"]
    if not re.fullmatch(r"M?\d+[a-z]?", release, re.IGNORECASE):
        return None
    organism = "mouse" if release.upper().startswith("M") else "human"
    return inventory_member_location(client, f"{FTP}/Gencode_{organism}/release_{release}/MD5SUMS", member)
