"""Ensembl numbered archives and calendar releases."""

import csv
import re
from pathlib import PurePosixPath

from mona.core.errors import DataError

from . import (
    catalog_text,
    checksums,
    file_format,
    inventory_member_location,
    make_row,
    metadata_matches,
    normalized,
    private_get,
    safe_relative,
)

FTP = "https://ftp.ensembl.org/pub"
ORGANISMS = "https://ftp.ebi.ac.uk/pub/ensemblorganisms"
INTEGRATED = ORGANISMS + "/CHANGELOG/integrated_releases"
LEGACY_TYPES = {
    "gtf": ["gtf/{species}"],
    "gff3": ["gff3/{species}"],
    "fasta": [f"fasta/{{species}}/{source}" for source in ("dna", "dna_index", "cdna", "cds", "ncrna", "pep")],
    "embl": ["embl/{species}"],
    "dat": ["genbank/{species}"],
}


def _json(client, url, expected, params=None):
    try:
        result = client.get(url, params=params).json()
    except ValueError as exc:
        raise DataError("Invalid JSON from Ensembl") from exc
    if not isinstance(result, expected):
        raise DataError("Unexpected Ensembl catalogue structure")
    return result


def _archived_genomes(client, release):
    url = f"{FTP}/release-{release}/species_EnsemblVertebrates.txt"
    document = catalog_text(client, url)
    if document is None:
        return
    reader = csv.DictReader(document.lstrip("#").splitlines(), delimiter="\t")
    if not {"species", "taxonomy_id", "assembly"} <= set(reader.fieldnames or ()):
        raise DataError(f"Invalid species catalogue at {url}")
    for record in reader:
        if not all(record[k] for k in ("species", "taxonomy_id", "assembly")):
            raise DataError(f"Incomplete species catalogue at {url}")
        yield (record["species"], record["taxonomy_id"], record["assembly"],
               record.get("assembly_accession"), [record.get("name")])


def _legacy(client, spec, release, query):
    requested_format = file_format("f." + str(spec["format"])) if "format" in spec else None
    directories = LEGACY_TYPES.get(requested_format, []) if requested_format else [
        directory for paths in LEGACY_TYPES.values() for directory in paths]
    rows = []
    genomes = list(_archived_genomes(client, release))
    if query:
        named = [g for g in genomes if normalized(query) in
                 {normalized(v) for v in (*g[:4], *g[4]) if v}]
        if named:
            genomes = named
    for species, taxon, assembly, accession, names in genomes:
        root = f"{FTP}/release-{release}"
        unit = _numbered_unit(release, species, assembly)
        metadata = {"provider": "ensembl", "species": species, "taxon": int(taxon), "assembly": assembly,
                    "release": release, "annotation": release, "unit": unit}
        aliases = {"species": names, "assembly": [accession, assembly.split(".p")[0]],
                   "annotation": [f"Ensembl {release}"]}
        if not metadata_matches(metadata, {k: v for k, v in spec.items() if k != "format"}, aliases):
            continue
        terms = [species, taxon, assembly, accession, *names, release]
        matched_genome = not query or normalized(query) in normalized(" ".join(str(t) for t in terms if t))
        for path in directories:
            directory = path.format(species=species)
            url = f"{root}/{directory}/CHECKSUMS"
            document = catalog_text(client, url)
            if not document:
                continue
            for filename, checksum in checksums(document, url, bsd=True, diagnostic=spec.get("diagnostic")).items():
                if filename.lower().startswith("readme"):
                    continue
                row = make_row(metadata, root, f"{directory}/{filename}", checksum)
                if requested_format and row["format"] != requested_format:
                    continue
                if matched_genome or normalized(query) in normalized(filename + " " + row["format"]):
                    rows.append(row)
    return rows


def _numbered_unit(release, species, assembly):
    return f"numbered:{release}:{species}:{assembly}"


def _integrated_unit(release, accession, provider, version):
    return f"integrated:{release}:{accession}:{provider}:{version}"


def _file_paths(node):
    if isinstance(node, dict):
        for value in node.values():
            yield from _file_paths(value)
    elif isinstance(node, str):
        yield node


def _indexed_assembly(client, spec, release, query, *, identity=None, member=None):
    """Use an exact, release-labelled FTP root when the search index has it."""
    url = "https://www.ensembl.org/api/search/genomes/v3"
    page = 1
    rows = []
    found = False
    while True:
        hits = _json(client, url, dict, {"query": spec["assembly"], "release": release,
                                        "page": page, "per_page": 100})
        for hit in hits["matches"]:
            assembly = hit["assembly"]
            alias = [assembly["accession_id"], assembly["name"].split(".p")[0]]
            if (hit["release"]["name"] != release or
                    normalized(spec["assembly"]) not in map(normalized, [assembly["name"], *alias]) or
                    (identity is not None and assembly["accession_id"] != identity["assembly"])):
                continue
            root = hit["ftp_url"].replace("http://", "https://", 1).rstrip("/")
            if not root.startswith(ORGANISMS + "/"):
                raise DataError(f"Unexpected Ensembl FTP root for release {release}")
            path = safe_relative(root.removeprefix(ORGANISMS + "/")).split("/")
            if len(path) != 7 or not re.fullmatch(r"GC[AF]/\d{3}/\d{3}/\d{3}/\d+/[^/]+/\d{4}_\d{2}", "/".join(path)):
                raise DataError(f"Unexpected Ensembl FTP root for release {release}")
            source, first, second, third, revision, provider, version = path
            accession = f"{source}_{first}{second}{third}.{revision}"
            if accession != assembly["accession_id"]:
                raise DataError(f"Ensembl FTP root does not match assembly {assembly['accession_id']}")
            if identity is not None and (provider, version) != (identity["annotation_provider"], identity["build"]):
                continue
            if "annotation_provider" in spec and (provider, version) != (spec["annotation_provider"], spec["build"]):
                continue
            metadata = {"provider": "ensembl", "release": release, "assembly": assembly["name"],
                        "species": hit["scientific_name"], "taxon": int(hit["taxonomy_id"]),
                        "annotation": version, "unit": _integrated_unit(release, accession, provider, version),
                        "assembly_accession": accession, "annotation_provider": provider, "build": version}
            aliases = {"species": [hit.get("common_name")], "assembly": alias,
                       "taxon": [hit.get("species_taxonomy_id")],
                       "annotation": [hit.get("annotation_provider"), provider, version.replace("_", "-")]}
            found = True
            if not metadata_matches(metadata, {k: v for k, v in spec.items() if k != "format"}, aliases):
                continue
            links = _json(client, "https://www.ensembl.org/api/metadata/genome/" +
                          hit["genome_id"] + "/ftplinks", list)
            for link in links:
                directory = link["url"].replace("http://", "https://", 1).rstrip("/")
                if not directory.startswith(root + "/"):
                    continue
                folder = directory[len(root) + 1:]
                if member is not None and not member.startswith(folder + "/"):
                    continue
                globs = spec.get("files", [])
                if globs and all("/" in glob and not any(c in glob.split("/")[0] for c in "*?[")
                                 and glob.split("/")[0] != folder.split("/")[0] for glob in globs):
                    continue
                checksum_url = directory + "/md5sum.txt"
                document = catalog_text(client, checksum_url)
                if document is None:
                    continue
                target = member.removeprefix(f"{folder}/") if member is not None else None
                for filename, digest in checksums(document, checksum_url, diagnostic=spec.get("diagnostic"),
                                                  member=target).items():
                    row = make_row(metadata, root, f"{folder}/{filename}", digest)
                    row.update(checksum_url=checksum_url, checksum_member=filename)
                    if "format" in spec and row["format"] != file_format("f." + str(spec["format"])):
                        continue
                    terms = [*metadata.values(), *alias, hit.get("common_name"), row["relative_path"], row["format"]]
                    if not query or normalized(query) in normalized(" ".join(str(t) for t in terms if t)):
                        rows.append(row)
        if page * 100 >= hits["meta"]["total_hits"]:
            return rows if found else None
        if not hits["matches"]:
            raise DataError(f"Incomplete Ensembl genome search page {page}")
        page += 1


def _calendar(client, spec, release, query, *, identity=None, member=None):
    if "assembly" in spec:
        indexed = _indexed_assembly(client, spec, release, query, identity=identity, member=member)
        if indexed:
            return indexed
    # An integrated changelog lists the assembly/provider pair and the publication
    # date of its geneset for this release. species.json supplies the FTP paths.
    url = f"{INTEGRATED}/{release}.csv"
    document = catalog_text(client, url)
    if document is None:
        return []
    reader = csv.DictReader(line for line in document.splitlines() if not line.startswith("#"))
    if not {"assembly_accession", "annotation_provider", "geneset_updated"} <= set(reader.fieldnames or ()):
        raise DataError(f"Invalid release catalogue at {url}")
    released = {}
    for item in reader:
        if item.get("status", "").lower() in {"removed", "suppressed"}:
            continue
        accession = item["assembly_accession"]
        provider = item["annotation_provider"].lower()
        if identity is not None and (accession, provider) != (identity["assembly"], identity["annotation_provider"]):
            continue
        if "annotation_provider" in spec and provider != spec["annotation_provider"]:
            continue
        assembly_names = (accession, item.get("assembly_name", ""),
                          item.get("assembly_name", "").split(".p")[0])
        if "assembly" in spec and normalized(spec["assembly"]) not in map(normalized, assembly_names):
            continue
        released[accession, provider] = item
    if not released:
        return []
    index = _json(client, ORGANISMS + "/species.json", dict).get("species")
    if not isinstance(index, dict):
        raise DataError("Invalid Ensembl species.json catalogue")
    rows = []
    for key, organism in index.items():
        for accession, assembly in organism["assemblies"].items():
            for provider, builds in assembly.get("genebuild_providers", {}).items():
                item = released.get((accession, provider))
                if item is None:
                    continue
                date = (item["geneset_updated"] or release)[:7].replace("-", "_")
                versions = [v for v in builds if re.fullmatch(r"\d{4}_\d{2}", v) and v <= date]
                if not versions:
                    continue
                version = max(versions)
                if identity is not None and version != identity["build"]:
                    continue
                if "build" in spec and version != spec["build"]:
                    continue
                metadata = {"provider": "ensembl", "release": release,
                            "taxon": int(organism["taxid"]), "species": organism["scientific_name"],
                            "assembly": assembly["name"], "annotation": version,
                            "unit": _integrated_unit(release, accession, provider, version),
                            "assembly_accession": accession, "annotation_provider": provider, "build": version}
                aliases = {"species": [key, organism.get("common_name"), item.get("scientific_name")],
                           "assembly": [accession, assembly["name"].split(".p")[0]],
                           "annotation": [provider, version.replace("_", "-"), f"{provider}/{version}"],
                           "taxon": [organism.get("species_taxonomy_id")]}
                if not metadata_matches(metadata, {k: v for k, v in spec.items() if k != "format"}, aliases):
                    continue
                paths = set(_file_paths(builds[version].get("paths", {})))
                paths.update(_file_paths(assembly.get("assembly", {})))
                for path in sorted(paths):
                    parts = PurePosixPath(path).parts
                    if len(parts) < 9 or parts[5:7] != (provider, version):
                        continue
                    if identity is not None and (f"{parts[0]}_{''.join(parts[1:4])}.{parts[4]}" != accession
                                                 or "/".join(parts[7:]) != member):
                        continue
                    # Dated datasets such as variation can have their own revisions.
                    # The changelog pins those independently of the geneset date.
                    if parts[7] in ("variation", "regulation"):
                        updated = item.get(parts[7] + "_updated", "").replace("-", "_")
                        if not updated or (len(parts) > 9 and parts[8] != updated):
                            continue
                    elif parts[7] not in ("genome", "geneset"):
                        continue
                    try:
                        safe_relative(path)
                    except DataError:
                        if (diagnostic := spec.get("diagnostic")) is None:
                            raise
                        diagnostic(f"ignoring unsafe catalogue path in Ensembl release {release}")
                        continue
                    directory = ORGANISMS + "/" + "/".join(parts[:7])
                    row = make_row(metadata, directory, "/".join(parts[7:]))
                    if "format" in spec and row["format"] != file_format("f." + str(spec["format"])):
                        continue
                    terms = [*metadata.values(), accession, *aliases["species"], row["relative_path"], row["format"]]
                    if query and normalized(query) not in normalized(" ".join(str(t) for t in terms if t)):
                        continue
                    row["checksum_url"] = row["url"].rsplit("/", 1)[0] + "/md5sum.txt"
                    rows.append(row)
    return rows


def search(client, spec, query=None):
    release = str(spec.get("release", ""))
    if not release and re.fullmatch(r"\d{2,3}|\d{4}-\d{2}", query or ""):
        release = query
    try:
        if release.isdecimal():
            return _legacy(client, spec, release, query)
        if not release:
            url = "https://www.ensembl.org/api/metadata/releases"
            releases = _json(client, url, list, {"current_only": "true"})
            release = next((r["name"] for r in releases if r["type"] == "integrated"), "")
            if not release:
                raise DataError(f"No current integrated Ensembl release at {url}")
        if re.fullmatch(r"\d{4}-\d{2}", release):
            return _calendar(client, spec, release, query)
        return []
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise DataError(f"Invalid Ensembl catalogue for release {release}") from exc


class _FreshCatalogue:
    def __init__(self, client):
        self.client = client
        self.responses = {}

    def get(self, url, params=None):
        key = (url, tuple(sorted((params or {}).items())))
        if key not in self.responses:
            self.responses[key] = private_get(self.client, url, params, fresh=True)
        return self.responses[key]


def locate(client, source, member):
    release = source["release"]
    fresh = _FreshCatalogue(client)
    if release.isdecimal():
        species, assembly = source["species"], source["assembly"]
        for directory in (entry.format(species=species) for paths in LEGACY_TYPES.values() for entry in paths):
            if member.startswith(directory + "/"):
                assemblies = {record[2] for record in _archived_genomes(fresh, release) if record[0] == species}
                if assemblies != {assembly}:
                    return None
                return inventory_member_location(fresh, f"{FTP}/release-{release}/{directory}/CHECKSUMS",
                                                 member.removeprefix(directory + "/"), bsd=True)
        return None
    try:
        matches = _calendar(fresh, {"assembly": source["assembly"]}, release, None, identity=source, member=member)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise DataError(f"Invalid Ensembl catalogue for release {release}") from exc
    if not matches:
        return None
    if len(matches) != 1:
        raise DataError(f"Ambiguous Ensembl member {member} in release {release}")
    row = matches[0]
    return inventory_member_location(fresh, row["checksum_url"], row.get("checksum_member", row["filename"]),
                                     unavailable=row["url"] if "checksum_member" not in row else None)
