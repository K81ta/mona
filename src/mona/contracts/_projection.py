"""Validation for data intentionally projected into CLI output."""

import re
from collections.abc import Mapping
from urllib.parse import unquote

from mona.core.canonical import ValidationError
from mona.core.models import contains_credentials, source_url

_URL = re.compile(r"""(?:https?|ftp)://[^\s<>'"]+""", flags=re.IGNORECASE)
_CREDENTIAL_KEYS = frozenset({
    "authorization", "proxyauthorization", "cookie", "setcookie", "credentials",
    "credential", "password", "passphrase", "clientsecret", "secret", "privatekey",
    "apikey", "accesskey", "token", "idtoken", "jwt", "signedurl",
    "presignedurl", "temporaryurl", "transporturl", "representationvalidator",
})


def validate_public_text(value: str) -> None:
    if contains_credentials(value):
        raise ValidationError("CLI output must omit authentication and temporary locators")
    decoded = unquote(value)
    for representation in (value,) if decoded == value else (value, decoded):
        for match in _URL.finditer(representation):
            try:
                source_url(match.group().rstrip(").,;"))
            except ValidationError:
                raise ValidationError("CLI output must omit unsafe or temporary source URLs") from None


def validate_public_json(value: object) -> None:
    """Screen public projections for credential fields and secret-bearing URLs.

    This check is a backstop. Producers still select allowed fields explicitly
    and keep authentication and ephemeral transport DTOs out of output.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, Mapping):
            for key, child in item.items():
                normalized = re.sub(r"[^a-z0-9]", "", unquote(key).lower())
                if (
                    normalized in _CREDENTIAL_KEYS
                    or normalized.endswith(("token", "apikey", "signature"))
                    or normalized.startswith(("xamz", "xgoog", "xms"))
                ):
                    raise ValidationError("CLI output must omit credential fields")
                validate_public_text(key)
                pending.append(child)
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif isinstance(item, str):
            validate_public_text(item)
