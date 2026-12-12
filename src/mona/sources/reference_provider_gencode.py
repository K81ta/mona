"""The GRCh37 mappings published alongside GENCODE human releases."""

import re
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from mona.core.errors import DataError
from mona.sources.archives import (
    catalog_text,
    checksums,
    gencode,
    make_row,
    safe_relative,
)

MAPPING = "GRCh37_mapping/"
LIFT_SUFFIX = "lift37"
_ASSEMBLY_REPORT = re.compile(r"(GC[AF]_[0-9]{9}\.[1-9][0-9]*)_(GRCh37(?:\.p[0-9]+)?)_assembly_report\.txt")


class _MappingLinks(HTMLParser):
    def __init__(self, directory: str):
        super().__init__()
        self.directory = urlsplit(directory).path + "/"
        self.members: set[str] = set()
        self.assemblies: set[tuple[str, str]] = set()

    def handle_starttag(self, tag, attrs):
        if tag != "a" or not (target := dict(attrs).get("href")):
            return
        try:
            url = urlsplit(target)
            path = unquote(url.path)
            if (url.scheme in {"ftp", "http", "https"} and url.netloc == "ftp.ncbi.nlm.nih.gov"
                    and (match := _ASSEMBLY_REPORT.fullmatch(path.rsplit("/", 1)[-1]))):
                self.assemblies.add((match[1], match[2]))
            member = path.removeprefix(self.directory)
            if (url.scheme not in {"ftp", "http", "https"} or url.netloc != "ftp.ebi.ac.uk"
                    or not path.startswith(self.directory) or not member or url.query or url.fragment):
                return
            self.members.add(safe_relative(MAPPING + member))
        except (DataError, ValueError):
            return


def mapped_gencode_rows(client, release):
    """Use only the exact release's archive inventories and official release page."""
    root = f"{gencode.FTP}/Gencode_human/release_{release}"
    directory = f"{root}/{MAPPING.removesuffix('/')}"
    dedicated = f"{directory}/MD5SUMS"
    root_inventory = f"{root}/MD5SUMS"
    digest_map = {}
    if document := catalog_text(client, root_inventory):
        digest_map = {name: checksum for name, checksum in checksums(document, root_inventory).items()
                      if name.startswith(MAPPING)}
    if document := catalog_text(client, dedicated):
        for name, checksum in checksums(document, dedicated).items():
            member = MAPPING + name
            if digest_map.setdefault(member, checksum) != checksum:
                raise DataError("Conflicting GENCODE GRCh37 mapping checksums")
    parser = _MappingLinks(directory)
    if document := catalog_text(client, f"https://www.gencodegenes.org/human/release_{release}{LIFT_SUFFIX}.html"):
        parser.feed(document)
    metadata = {
        "provider": "gencode",
        "unit": f"gencode:human:{release}{LIFT_SUFFIX}",
        "species": "Homo sapiens",
        "assembly": "GRCh37",
        "release": release,
        "accession": release + LIFT_SUFFIX,
        "concept_accession": release,
        "version": release + LIFT_SUFFIX,
    }
    if len(parser.assemblies) == 1:
        metadata["assembly_accession"], metadata["assembly"] = next(iter(parser.assemblies))
    return [make_row(metadata, root, member, digest_map.get(member))
            for member in sorted(parser.members | digest_map.keys())]
