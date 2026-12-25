"""Build the provider registry and dispatch normalized Intent requests."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from typing import Self

import httpx

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.sources import DistributionSet, Provider
from mona.contracts.sources import ProviderRegistry as ProviderRegistryPort
from mona.core.canonical import ValidationError
from mona.core.intent import Request
from mona.transport import RetryPolicy

from .common import PROVIDER_ALIASES
from .metadata import MetadataClient

_NAME = re.compile(r"[a-z][a-z0-9_-]*")


class ProviderRegistry:
    """An explicit registry of installed providers and supported selector aliases."""

    def __init__(
        self, providers: Iterable[Provider], *, aliases: Mapping[str, str] | None = None,
    ) -> None:
        self._providers: dict[str, Provider] = {}
        self._owned_client: MetadataClient | None = None
        self._metadata: MetadataClient | None = None
        for provider in providers:
            if (
                not isinstance(provider, Provider)
                or not _NAME.fullmatch(provider.name)
                or provider.name in self._providers
            ):
                raise ValidationError("Invalid or duplicate Provider registration.")
            self._providers[provider.name] = provider
        for alias, canonical in (aliases or {}).items():
            if not _NAME.fullmatch(alias) or alias in self._providers or canonical not in self._providers:
                raise ValidationError("Invalid or duplicate Provider alias.")
            self._providers[alias] = self._providers[canonical]

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    def get(self, provider: str) -> Provider:
        try:
            return self._providers[provider]
        except KeyError:
            raise OperationError(Diagnostic(
                ErrorCode.UNSUPPORTED_PROVIDER, "The declared Provider is unavailable in this installation.",
            )) from None

    def resolve(self, request: Request, *, policy: ExecutionPolicy) -> DistributionSet:
        return resolve_request(request, registry=self, policy=policy)

    def metadata_operation(self):
        return self._metadata.operation() if self._metadata is not None else nullcontext()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        """Close the transport when this registry created it."""
        if self._owned_client is not None:
            self._owned_client.close()
            self._owned_client = None


def resolve_request(
    request: Request, *, registry: ProviderRegistryPort, policy: ExecutionPolicy,
) -> DistributionSet:
    """Resolve a single Intent declaration through any installed registry."""
    return registry.get(request.provider).resolve(request, policy=policy)


def default_registry(
    *, client: MetadataClient | None = None, transport: httpx.BaseTransport | None = None,
    public_only: bool = False, retry: RetryPolicy | None = None,
) -> ProviderRegistry:
    """Bind the public archive adapters to a common anonymous metadata client."""
    from .external import LocalProvider, UrlProvider, ZenodoProvider
    from .geo import GeoSupplementaryProvider
    from .reads_provider import ReadsProvider
    from .reference_provider import (
        EnsemblProvider,
        GenBankProvider,
        GencodeProvider,
        RefSeqProvider,
    )

    if client is not None and (transport is not None or retry is not None):
        raise ValidationError("Supply a metadata client or configure an HTTP transport and retry policy.")
    if public_only and client is not None and not client.public_only:
        raise ValidationError("Independent public resolution requires an anonymous metadata client.")
    metadata = client if client is not None else MetadataClient(transport=transport, public_only=public_only, retry=retry)
    try:
        registry = ProviderRegistry((
            ReadsProvider(name="ena", client=metadata),
            ReadsProvider(name="ncbi", client=metadata),
            ReadsProvider(name="geo", client=metadata),
            ReadsProvider(name="reads", client=metadata),
            GeoSupplementaryProvider(client=metadata),
            RefSeqProvider(client=metadata),
            GenBankProvider(client=metadata),
            EnsemblProvider(client=metadata),
            GencodeProvider(client=metadata),
            ZenodoProvider(client=metadata),
            UrlProvider(client=metadata),
            LocalProvider(client=metadata),
        ), aliases=PROVIDER_ALIASES)
    except BaseException:
        if client is None:
            metadata.close()
        raise
    registry._metadata = metadata
    if client is None:
        registry._owned_client = metadata
    return registry
