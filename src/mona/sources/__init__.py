"""Resolve public distribution members and describe evidence about their bytes.

Call `default_registry()` as a context manager to share one anonymous metadata
transport. The built-in provider names are `ena`, `ncbi`, `reads`, `geo`,
`geo_supplementary`, `ncbi_refseq`, `ncbi_genbank`, `ensembl`, `gencode`,
`zenodo`, `url`, and `local`. The NCBI reads aliases are `ncbi_sra`,
`ncbi-sra`, `ncbi_reads`, `ncbi-reads`, and `sra`. GEO-linked reads use
`geo`, `geo_reads`, or `geo-reads`. GEO supplementary files use
`geo_supplementary`, `geo-supplementary`, `geo_supp`, `geo-supp`,
`geo_supplementary_files`, or `geo-supplementary-files`.

Provider authors implement `mona.contracts.sources.Provider` or extend
`mona.sources.common.BaseProvider`. Return concrete Source coordinates in a
DistributionSet. Keep release selection, archive facts, and unavailable
archive members explicit. Inspect and locate the specific Source member
using its version and member coordinates. Put signed locations and validators
only in TransportLocation. Leave files, cache, placement validation against
workspace state, previews, and Content pinning to their respective ports.

Intent `members` compare exact member paths and `runs` match exact Run IDs.
`samples` match within each requested sample accession namespace.
Case-sensitive `include` and `exclude` globs can match member paths or
basenames. The Provider reports missing explicit selectors. `placement`
prefixes each proposed path and `output` proposes the path of one selected
file. A Source's member path and its proposed workspace path may differ.

Use `mona.sources.correspondence.read_correspondence` and
`mona.sources.reference_set.reference_set` to read relationship evidence.
Use `mona.sources.adoption.GenericAdoptionEngine` with the registry when
registering already acquired files. Each external table parser lives in
`mona.sources.adapters`.

Use fixed archive payloads and an injected HTTPX transport to test selection,
partial resolution, and exact-member restoration without external network
access. Test redirect redaction, offline operation, and the preservation of
distinct distribution formats when adding a provider.
"""

from .common import BaseProvider
from .metadata import MetadataClient
from .registry import ProviderRegistry, default_registry, resolve_request

__all__ = [
    "BaseProvider",
    "MetadataClient",
    "ProviderRegistry",
    "default_registry",
    "resolve_request",
]
