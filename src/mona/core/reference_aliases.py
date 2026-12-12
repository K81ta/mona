"""Reference selector spelling normalized without resolving a moving selector."""

import re

REFERENCE_PROVIDERS = frozenset({"ncbi_refseq", "ncbi_genbank", "ensembl", "gencode"})
_ASSEMBLY_ACCESSION = re.compile(r"(GC[AF]_[0-9]{9})(?:\.[1-9][0-9]*)?", re.IGNORECASE)
_GRCH = re.compile(r"(grc[hm])([0-9]+)(\.p[0-9]+)?", re.IGNORECASE)
_GENCODE = re.compile(r"(?:gencode[. ]v?|v)?(m?[0-9]+[a-z]?(?:lift37)?)", re.IGNORECASE)


def assembly_name(value: str, provider: str) -> str:
    """Canonicalize spellings that select the same assembly scope."""
    value = value.strip()
    if _ASSEMBLY_ACCESSION.fullmatch(value):
        return value.upper()
    if provider == "gencode" and value.casefold() == "hg19":
        return "GRCh37"
    if match := _GRCH.fullmatch(value):
        return "GRC" + match[1][-1].lower() + match[2] + (match[3] or "").lower()
    return value.casefold()


def assembly_matches(requested: str, recorded: str, provider: str) -> bool:
    """An unversioned selector can match its observed version; the reverse cannot."""
    requested, recorded = (assembly_name(value, provider) for value in (requested, recorded))
    if requested == recorded:
        return True
    if match := _ASSEMBLY_ACCESSION.fullmatch(recorded):
        return requested == match[1]
    if provider in {"gencode", "ensembl"} and (match := _GRCH.fullmatch(recorded)):
        return requested == assembly_name(match[1] + match[2], provider)
    return False


def gencode_version(value: str) -> str | None:
    match = _GENCODE.fullmatch(value.strip())
    if match is None:
        return None
    return match[1][:1].upper() + match[1][1:].lower()


def release_matches(requested: str, recorded: str, provider: str) -> bool:
    if provider == "gencode":
        expected, observed = map(gencode_version, (requested, recorded))
        return expected is not None and observed is not None and (
            expected == observed or expected == observed.removesuffix("lift37")
        )
    if requested.casefold() == recorded.casefold():
        return True
    if provider in {"ncbi_refseq", "ncbi_genbank"} and re.fullmatch(r"[0-9]{4}-[0-9]{2}", requested):
        return recorded.casefold().endswith("-" + requested)
    return False
