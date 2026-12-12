"""Portable domain records for adopted data and logical input lineage."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from types import MappingProxyType
from urllib.parse import parse_qsl, unquote, urlsplit

from .canonical import (
    ValidationError,
    canonicalize,
    digest,
    fields,
    integer,
    placement_path,
    relative_path,
    text,
)

LOGICAL_INPUT_DOMAIN = "mona.logical-input/1"
INPUT_ROLES = frozenset({
    "file", "R1", "R2", "unpaired", "single", "read", "technical", "unknown",
    "genome", "annotation", "auxiliary", "index", "transcriptome", "dictionary",
})
SOURCE_METADATA = frozenset({
    "archive_sample", "assembly", "assembly_accession", "bioproject", "biosample",
    "concept_accession", "experiment", "file_format", "geo_sample", "geo_series",
    "library_layout", "organism", "pair_basis", "pair_key", "read_role", "read_role_basis",
    "release", "run", "title", "version",
})
CHECKSUM_LENGTHS = MappingProxyType({"md5": 32, "sha1": 40, "sha256": 64, "sha512": 128})

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_LOGICAL_ID = re.compile(r"mona\.logical-input/1:sha256:[0-9a-f]{64}")
_PROVIDER = re.compile(r"[a-z][a-z0-9_-]*")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PATH_IN_TEXT = re.compile(r"""(?:^|[\s("'=])(?:[A-Za-z]:[\\/]|\\\\|~[/\\]|/[^/\s])""")
_CREDENTIAL_IN_TEXT = re.compile(
    r"(?:authorization:\s*(?:bearer|basic)\s+|(?:https?|ftp)://[^/?#\s]+@|"
    r"\b(?:password|(?:client[_-]?)?secret|(?:access|refresh|security)[_-]?token|"
    r"oauth[_-]?token|api[_-]?key|credential|jwt|signature|x-(?:amz|goog|ms)-signature)=[^&;\s]+)",
    re.IGNORECASE,
)
_QUERY_CREDENTIALS = frozenset({
    "accesskey", "accesskeyid", "accesssignature", "accesstoken", "apikey",
    "auth", "authorization", "awsaccesskeyid", "clientsecret", "credential", "credentials",
    "expires", "googleaccessid", "idtoken", "jwt", "key", "keypairid", "oauth",
    "password", "policy", "sas", "secret", "sig", "signature", "signed", "token",
})
# Versioned syntactic rules avoid changes to ipaddress.is_global across Python releases.
_DISALLOWED_IPV4 = tuple(map(ipaddress.IPv4Network, (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/3",
)))
_IPV6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
_DISALLOWED_IPV6 = tuple(map(ipaddress.IPv6Network, ("2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20")))


def identifier(value: object) -> str:
    """Validate a portable identifier in the shared Logical Input and Binding space."""
    value = text(value)
    if value.startswith("request:") or not (_TOKEN.fullmatch(value) or _LOGICAL_ID.fullmatch(value)):
        raise ValidationError("Invalid logical input or binding identifier")
    return value


def contains_credentials(value: str) -> bool:
    """Recognize common secret-bearing forms in a diagnostic string."""
    return _CREDENTIAL_IN_TEXT.search(unquote(value)) is not None


def portable_text(value: object) -> str:
    value = text(value)
    if _PATH_IN_TEXT.search(unquote(value)) or contains_credentials(value):
        raise ValidationError("Portable metadata must omit absolute paths and credentials")
    return value


def _check_public_host(hostname: str) -> None:
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        try:
            host = hostname.removesuffix(".").encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise ValidationError("Invalid source URL hostname") from None
        labels = host.split(".")
        if (
            len(labels) < 2
            or not all(_DNS_LABEL.fullmatch(label) for label in labels)
            or labels[-1] in {"localhost", "local", "internal", "lan", "home"}
            or not re.search(r"[a-z]", labels[-1])
            or all(re.fullmatch(r"0x[0-9a-f]+|\d+", part) for part in labels)
        ):
            raise ValidationError("Source URL requires a public hostname")
    else:
        if isinstance(ip, ipaddress.IPv4Address):
            valid = not any(ip in network for network in _DISALLOWED_IPV4)
        else:
            valid = ip in _IPV6_GLOBAL_UNICAST and not any(ip in network for network in _DISALLOWED_IPV6)
        if "%" in hostname or not valid:
            raise ValidationError("Source URL requires a public address")


def source_url(value: object) -> str:
    """Validate a stable HTTP(S) or FTP locator without performing network I/O."""
    value = text(value)
    if any(char.isspace() for char in value) or "#" in value or "\\" in value:
        raise ValidationError("Invalid source URL")
    try:
        url = urlsplit(value)
        port = url.port
        query = parse_qsl(url.query.replace(";", "&"), keep_blank_values=True, max_num_fields=256, errors="strict")
    except (ValueError, UnicodeError):
        raise ValidationError("Invalid source URL") from None
    if url.scheme not in {"http", "https", "ftp"} or not url.hostname or "@" in url.netloc or port == 0:
        raise ValidationError("Source URL requires HTTP, HTTPS, or FTP without credentials")
    _check_public_host(url.hostname)
    if url.hostname.lower().removesuffix(".") == "locate.ncbi.nlm.nih.gov" and unquote(url.path).startswith("/sdlr/"):
        raise ValidationError("Temporary SRA Data Locator redirects cannot be stored as sources")
    for key, item in query:
        normalized = re.sub(r"[^a-z0-9]", "", key.lower())
        if (
            normalized in _QUERY_CREDENTIALS
            or normalized.startswith(("xamz", "xgoog", "xms", "oauth"))
            or normalized.endswith(("token", "apikey", "signature"))
            or contains_credentials(item)
        ):
            raise ValidationError("Source URL must omit authentication and temporary signatures")
    if any(ord(char) < 32 or ord(char) == 127 for char in unquote(value)):
        raise ValidationError("Source URL must omit encoded control characters")
    return value


def _digest_hex(value: object, length: int) -> str:
    value = text(value)
    if len(value) != length or re.fullmatch(r"[0-9a-f]+", value) is None:
        raise ValidationError("Expected a lowercase hexadecimal checksum")
    return value


def _string_mapping(value: object, allowed: Iterable[str], label: str) -> dict[str, str]:
    if not isinstance(value, Mapping) or any(key not in allowed for key in value):
        raise ValidationError(f"Unexpected {label} field")
    return {key: portable_text(item) for key, item in value.items()}


def _list(value: object) -> list:
    if not isinstance(value, list):
        raise ValidationError("Expected a JSON array")
    return value


@dataclass(frozen=True, slots=True)
class Content:
    sha256: str
    size: int

    def __post_init__(self) -> None:
        _digest_hex(self.sha256, 64)
        integer(self.size)

    @property
    def id(self) -> str:
        return f"sha256:{self.sha256}"

    @classmethod
    def from_bytes(cls, data: bytes) -> Content:
        return cls(hashlib.sha256(data).hexdigest(), len(data))

    def to_dict(self) -> dict:
        return {"sha256": self.sha256, "size": self.size}

    @classmethod
    def from_dict(cls, value: object) -> Content:
        record = fields(value, {"sha256", "size"})
        return cls(record["sha256"], record["size"])


@dataclass(frozen=True, slots=True)
class BsdChecksum:
    """A historical 16-bit BSD sum with a count of 1024-byte blocks."""

    checksum: int
    blocks: int

    def __post_init__(self) -> None:
        if integer(self.checksum) > 65535:
            raise ValidationError("Expected a 16-bit BSD checksum")
        integer(self.blocks)

    def matches_size(self, size: int) -> bool:
        return (size + 1023) // 1024 == self.blocks

    def to_dict(self) -> dict:
        return {"checksum": self.checksum, "blocks": self.blocks}

    @classmethod
    def from_dict(cls, value: object) -> BsdChecksum:
        return cls(**fields(value, {"checksum", "blocks"}))


def _geo_accessions(values: object, prefix: str) -> tuple[str, ...]:
    if not isinstance(values, (tuple, list)):
        raise ValidationError("Expected an array of GEO accessions")
    if any(not re.fullmatch(prefix + r"[0-9]+", text(value)) for value in values):
        raise ValidationError("Invalid GEO accession")
    if len(values) != len(set(values)):
        raise ValidationError("Duplicate GEO accession")
    return tuple(sorted(values))


@dataclass(frozen=True, slots=True)
class Source:
    provider: str
    accession: str | None = None
    distribution: str | None = None
    member: str | None = None
    url: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict, hash=False)
    checksums: Mapping[str, str] = field(default_factory=dict, hash=False)
    bsd_checksum: BsdChecksum | None = None
    geo_samples: tuple[str, ...] = ()
    geo_series_accessions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _PROVIDER.fullmatch(text(self.provider)):
            raise ValidationError("Expected a normalized source provider")
        metadata = _string_mapping(self.metadata, SOURCE_METADATA, "source metadata")
        if "read_role" in metadata and metadata["read_role"] not in INPUT_ROLES:
            raise ValidationError("Invalid archive read role")
        if "read_role_basis" in metadata and (
            "read_role" not in metadata
            or metadata["read_role_basis"] not in {"archive", "filename", "unknown"}
        ):
            raise ValidationError("Invalid source read-role evidence")
        if "library_layout" in metadata and metadata["library_layout"] not in {"single_end", "paired_end", "unknown"}:
            raise ValidationError("Invalid source library layout")
        if ("pair_key" in metadata) != ("pair_basis" in metadata) or (
            "pair_basis" in metadata and (metadata["pair_basis"] not in {"archive", "filename", "unknown"}
                                          or metadata.get("read_role") not in {"R1", "R2"})
        ):
            raise ValidationError("Invalid source pair evidence")
        if self.bsd_checksum is not None and not isinstance(self.bsd_checksum, BsdChecksum):
            raise ValidationError("Invalid source BSD checksum")
        for field_name, prefix, selected in (("geo_samples", "GSM", "geo_sample"),
                                             ("geo_series_accessions", "GSE", "geo_series")):
            identifiers = _geo_accessions(getattr(self, field_name), prefix)
            if identifiers and selected in metadata and metadata[selected] not in identifiers:
                raise ValidationError("Selected GEO accession is not among the recorded origins")
            object.__setattr__(self, field_name, identifiers)
        checksums = _string_mapping(self.checksums, CHECKSUM_LENGTHS, "source checksum")
        for name, checksum in checksums.items():
            _digest_hex(checksum, CHECKSUM_LENGTHS[name])
        location = (self.accession, self.distribution, self.member)
        if self.provider in {"local", "url"}:
            if any(item is not None for item in location):
                raise ValidationError("Local and URL sources have no archive distribution coordinates")
            if self.provider == "local" and (
                self.url is not None or metadata or checksums or self.bsd_checksum is not None
                or self.geo_samples or self.geo_series_accessions
            ):
                raise ValidationError("Local source only declares separate provision")
            if self.provider == "url" and self.url is None:
                raise ValidationError("URL source requires a concrete URL")
        else:
            for item in (self.accession, self.distribution):
                if not _TOKEN.fullmatch(text(item)):
                    raise ValidationError("Expected a concrete accession and distribution")
            relative_path(self.member)
        if self.url is not None:
            source_url(self.url)
        object.__setattr__(self, "metadata", MappingProxyType(metadata))
        object.__setattr__(self, "checksums", MappingProxyType(checksums))

    def to_dict(self) -> dict:
        result: dict = {"provider": self.provider}
        for name in ("accession", "distribution", "member", "url"):
            if (value := getattr(self, name)) is not None:
                result[name] = value
        if self.metadata:
            result["metadata"] = dict(self.metadata)
        if self.checksums:
            result["checksums"] = dict(self.checksums)
        if self.bsd_checksum is not None:
            result["bsd_checksum"] = self.bsd_checksum.to_dict()
        if self.geo_samples:
            result["geo_samples"] = list(self.geo_samples)
        if self.geo_series_accessions:
            result["geo_series_accessions"] = list(self.geo_series_accessions)
        return result

    @classmethod
    def from_dict(cls, value: object) -> Source:
        record = fields(value, {"provider"}, {
            "accession", "distribution", "member", "url", "metadata", "checksums",
            "bsd_checksum", "geo_samples", "geo_series_accessions",
        })
        if any(item is None for item in record.values()):
            raise ValidationError("Omit absent source fields")
        decoded = dict(record)
        if "bsd_checksum" in record:
            decoded["bsd_checksum"] = BsdChecksum.from_dict(record["bsd_checksum"])
        for name in ("geo_samples", "geo_series_accessions"):
            if name in record:
                decoded[name] = tuple(_list(record[name]))
        return cls(**decoded)


@dataclass(frozen=True, slots=True)
class LogicalInput:
    id: str
    path: str
    sources: tuple[Source, ...]
    content: Content | None = None
    role: str = "file"

    def __post_init__(self) -> None:
        identifier(self.id)
        placement_path(self.path)
        if text(self.role) not in INPUT_ROLES:
            raise ValidationError("Unknown logical input role")
        if not isinstance(self.sources, (tuple, list)) or not self.sources or any(
            not isinstance(source, Source) for source in self.sources
        ):
            raise ValidationError("A logical input requires at least one concrete source")
        if self.content is not None and not isinstance(self.content, Content):
            raise ValidationError("Invalid logical input content")
        ordered = sorted(
            ((canonicalize(source.to_dict()), source) for source in self.sources),
            key=lambda pair: pair[0],
        )
        for (key, _), (next_key, _) in pairwise(ordered):
            if key == next_key:
                raise ValidationError("Duplicate source for a logical input")
        if self.content is not None and any(
            source.checksums.get("sha256", self.content.sha256) != self.content.sha256
            for source in self.sources
        ):
            raise ValidationError("Source SHA-256 conflicts with fixed content")
        object.__setattr__(self, "sources", tuple(source for _, source in ordered))

    def to_dict(self) -> dict:
        result = {
            "id": self.id, "path": self.path, "sources": [source.to_dict() for source in self.sources],
            "role": self.role,
        }
        if self.content is not None:
            result["content"] = self.content.to_dict()
        return result

    @classmethod
    def from_dict(cls, value: object) -> LogicalInput:
        record = fields(value, {"id", "path", "sources", "role"}, {"content"})
        return cls(
            record["id"], record["path"], tuple(Source.from_dict(item) for item in _list(record["sources"])),
            Content.from_dict(record["content"]) if "content" in record else None,
            record["role"],
        )


@dataclass(frozen=True, slots=True)
class Selection:
    name: str
    members: tuple[str, ...]

    def __post_init__(self) -> None:
        portable_text(self.name)
        if not isinstance(self.members, (tuple, list)):
            raise ValidationError("Selection members require a sequence of logical input IDs")
        members = tuple(sorted(identifier(item) for item in self.members))
        if len(members) != len(set(members)):
            raise ValidationError("Duplicate member in a selection")
        object.__setattr__(self, "members", members)

    def to_dict(self) -> dict:
        return {"name": self.name, "members": list(self.members)}

    @classmethod
    def from_dict(cls, value: object) -> Selection:
        record = fields(value, {"name", "members"})
        return cls(record["name"], tuple(_list(record["members"])))


def validate_selections(selections: Iterable[Selection], inputs: Iterable[LogicalInput]) -> None:
    seen: set[str] = set()
    ids = {item.id for item in inputs}
    for selection in selections:
        if selection.name in seen:
            raise ValidationError("Duplicate selection name")
        if not ids.issuperset(selection.members):
            raise ValidationError("Selection refers to an unknown logical input")
        seen.add(selection.name)


@dataclass(frozen=True, slots=True)
class LogicalInputOrigin:
    request_key: str
    source: Source
    path: str
    occurrence_key: str | None = None

    def __post_init__(self) -> None:
        portable_text(self.request_key)
        if not isinstance(self.source, Source):
            raise ValidationError("Logical input origin requires a concrete source")
        placement_path(self.path)
        if self.occurrence_key is not None:
            portable_text(self.occurrence_key)

    def to_dict(self) -> dict:
        result = {"request_key": self.request_key, "source": self.source.to_dict(), "path": self.path}
        if self.occurrence_key is not None:
            result["occurrence_key"] = self.occurrence_key
        return result

    @classmethod
    def from_dict(cls, value: object) -> LogicalInputOrigin:
        record = fields(value, {"request_key", "source", "path"}, {"occurrence_key"})
        return cls(
            record["request_key"], Source.from_dict(record["source"]), record["path"],
            text(record["occurrence_key"]) if "occurrence_key" in record else None,
        )


def initial_logical_input_id(origin: LogicalInputOrigin) -> str:
    source = origin.source
    if source.provider == "local":
        coordinates = [source.provider, origin.path if origin.occurrence_key is None else None]
    elif source.provider == "url":
        coordinates = [source.provider, source.url]
    else:
        coordinates = [source.provider, source.accession, source.distribution, source.member]
    return digest(LOGICAL_INPUT_DOMAIN, [origin.request_key, origin.occurrence_key, coordinates])


def initial_logical_input_ids(origins: Iterable[LogicalInputOrigin]) -> tuple[str, ...]:
    """Return IDs in origin order and reject declarations of the same occurrence."""
    result = tuple(initial_logical_input_id(origin) for origin in origins)
    if len(result) != len(set(result)):
        raise ValidationError("Duplicate logical occurrence; specify a distinct request or occurrence key")
    return result


class AmbiguousLogicalInput(ValidationError):
    def __init__(self, matches: tuple[str, ...]):
        self.matches = matches
        super().__init__("Several prior logical inputs match; specify an explicit correspondence")


def choose_logical_input_id(
    origin: LogicalInputOrigin,
    previous_ids: Iterable[str],
    *,
    matches: Iterable[str] = (),
    explicit_id: str | None = None,
) -> str:
    """Use lineage evidence supplied by the caller to retain a prior occurrence ID."""
    previous = {identifier(item) for item in previous_ids}
    matched = tuple(sorted({identifier(item) for item in matches}))
    if not previous.issuperset(matched):
        raise ValidationError("Logical input correspondence includes an unknown prior input")
    if explicit_id is not None:
        if identifier(explicit_id) not in previous:
            raise ValidationError("Explicit correspondence requires a prior logical input")
        return explicit_id
    if len(matched) > 1:
        raise AmbiguousLogicalInput(matched)
    if matched:
        return matched[0]
    generated = initial_logical_input_id(origin)
    if generated in previous:
        raise ValidationError("Existing logical input requires explicit correspondence")
    return generated
