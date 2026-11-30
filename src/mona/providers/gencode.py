"""GENCODE release history, assembly labels, and published file inventories."""

import re
from html.parser import HTMLParser

from . import catalog_text, checksums, file_format, make_row, metadata_matches, normalized
from ..models import DataError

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
        wanted = str(spec.get("release", "")).removeprefix("v").upper()
        if wanted and not re.fullmatch(r"M?\d+[A-Z]?", wanted):
            continue
        if wanted and (organism == "mouse") != wanted.startswith("M"):
            continue
        history = ReleaseHistory()
        history.feed(client.get(f"https://www.gencodegenes.org/{organism}/releases.html").text)
        releases = [row for row in history.rows if re.fullmatch(r"M?\d+[a-z]?", row[1], re.I)]
        if not releases:
            raise DataError(f"No releases in the GENCODE {organism} release history")
        for row in releases if wanted else releases[:1]:
            release, assembly = row[1], row[4]
            if wanted and wanted != release.upper():
                continue
            directory = f"{FTP}/Gencode_{organism}/release_{release}"
            metadata = dict(provider="gencode", unit=directory, species=species, taxon=taxon,
                            assembly=assembly, release=release, annotation=f"GENCODE {release}")
            aliases = {"species": [organism], "assembly": [assembly.split(".p")[0]],
                       "annotation": [release, "v" + release, "gencode.v" + release],
                       "release": ["v" + release]}
            if not metadata_matches(metadata, {k: v for k, v in spec.items() if k != "format"}, aliases):
                continue
            url = f"{directory}/MD5SUMS"
            document = catalog_text(client, url)
            if document is None:
                continue
            for path, checksum in checksums(document, url).items():
                result = make_row(metadata, directory, path, checksum)
                if spec.get("format") and file_format("f." + str(spec["format"])) != result["format"]:
                    continue
                fields = [species, organism, str(taxon), assembly, release, result["annotation"],
                          result["format"], path]
                if not query or normalized(query) in normalized(" ".join(fields)):
                    rows.append(result)
    return rows
