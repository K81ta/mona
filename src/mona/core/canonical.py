"""Canonical JSON, shared schema checks, and atomic metadata writes."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TypeAlias

JSONValue: TypeAlias = "None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]"

MAX_SAFE_INTEGER = (1 << 53) - 1
_INVALID_UNICODE = re.compile(
    "[\ud800-\udfff\ufdd0-\ufdef"
    + "".join(chr(plane * 0x10000 + code) for plane in range(17) for code in (0xFFFE, 0xFFFF))
    + "]"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DEVICE_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{prefix}{suffix}" for prefix in ("COM", "LPT") for suffix in "123456789¹²³"),
})
_RESERVED_ROOT_NAMES = frozenset({"mona.toml", "mona.lock", "inputs.mona.json", "mona.pending.json"})
_RESERVED_COMPONENTS = frozenset({".mona", ".git"})
_RESERVED_PREFIXES = (".mona-stage-",)
_RESERVED_ROOT_PREFIXES = tuple(f".{name}." for name in _RESERVED_ROOT_NAMES)


class ValidationError(ValueError):
    """A value violates a mona format or domain contract."""


def _valid_unicode(value: str) -> None:
    if _INVALID_UNICODE.search(value):
        raise ValidationError("JSON strings must use I-JSON Unicode characters")


def _object(pairs: list[tuple[str, JSONValue]]) -> dict[str, JSONValue]:
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValidationError("Duplicate JSON object key")
        _valid_unicode(key)
        values[key] = value
    return values


def _float_text(value: float) -> str:
    if not math.isfinite(value):
        raise ValidationError("JSON numbers must be finite IEEE 754 binary64 values")
    if value == 0:
        return "0"

    # Python supplies the shortest round-trip significand, choosing the nearest
    # decimal and rounding ties to even. Use ECMAScript's notation thresholds.
    sign = "-" if value < 0 else ""
    mantissa, _, exponent = repr(abs(value)).partition("e")
    whole, _, fraction = mantissa.partition(".")
    raw_digits = whole + fraction
    digits = raw_digits.strip("0")
    point = len(whole) + int(exponent or "0") - (len(raw_digits) - len(raw_digits.lstrip("0")))

    if point <= -6 or point > 21:
        decimal = "." + digits[1:] if digits[1:] else ""
        return f"{sign}{digits[0]}{decimal}e{point - 1:+d}"
    if point <= 0:
        return sign + "0." + "0" * -point + digits
    if point >= len(digits):
        return sign + digits + "0" * (point - len(digits))
    return sign + digits[:point] + "." + digits[point:]


def _parse_decimal(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValidationError("JSON number exceeds the IEEE 754 binary64 range")
    significand = token.lower().split("e", 1)[0]
    if value == 0 and any(digit in "123456789" for digit in significand):
        raise ValidationError("Nonzero JSON number underflows to zero")
    return value


def _parse_integer(token: str) -> int | float:
    if len(token.lstrip("-")) <= 16:
        value = int(token)
        if -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER:
            return value

    # Some binary64 values have a canonical JSON representation of only digits.
    # Read this representation and exact integers as binary64 outside the safe
    # integer range. Reject other integer lexemes that would silently round.
    binary64 = _parse_decimal(token)
    if token == str(int(binary64)) or token == _float_text(binary64):
        return binary64
    raise ValidationError("JSON integer exceeds the safe integer range and would lose precision")


def _reject_constant(token: str) -> None:
    raise ValidationError(f"Invalid JSON numeric constant {token}")


def loads(data: str | bytes) -> JSONValue:
    """Decode strict UTF-8 JSON, preserving the difference between null and absence."""
    if not isinstance(data, (str, bytes)):
        raise ValidationError("Expected UTF-8 JSON bytes or a string")
    try:
        if isinstance(data, bytes):
            data = data.decode("utf-8")
        value = json.loads(
            data,
            object_pairs_hook=_object,
            parse_int=_parse_integer,
            parse_float=_parse_decimal,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValidationError(f"Invalid UTF-8 JSON ({exc})") from exc

    unchecked = [value]
    while unchecked:
        item = unchecked.pop()
        if isinstance(item, str):
            _valid_unicode(item)
        elif isinstance(item, list):
            unchecked.extend(item)
        elif isinstance(item, dict):
            unchecked.extend(item.values())
    return value


def _key_bytes(value: str) -> bytes:
    if not isinstance(value, str):
        raise ValidationError("JSON object keys must be strings")
    _valid_unicode(value)
    return value.encode("utf-16-be")


def canonicalize(value: object) -> bytes:
    """Serialize JSON values using RFC 8785 and mona's safe integer types."""
    chunks: list[str] = []
    active: set[int] = set()

    def emit(item: object) -> None:
        if item is None:
            chunks.append("null")
        elif type(item) is bool:
            chunks.append("true" if item else "false")
        elif type(item) is int:
            if not -MAX_SAFE_INTEGER <= item <= MAX_SAFE_INTEGER:
                raise ValidationError("JSON integer exceeds the safe integer range")
            chunks.append(str(item))
        elif type(item) is float:
            chunks.append(_float_text(item))
        elif isinstance(item, str):
            _valid_unicode(item)
            chunks.append(json.dumps(item, ensure_ascii=False))
        elif isinstance(item, (Mapping, list, tuple)):
            if id(item) in active:
                raise ValidationError("Cycle in JSON value")
            active.add(id(item))
            if isinstance(item, Mapping):
                chunks.append("{")
                for index, key in enumerate(sorted(item, key=_key_bytes)):
                    if index:
                        chunks.append(",")
                    chunks.extend((json.dumps(key, ensure_ascii=False), ":"))
                    emit(item[key])
                chunks.append("}")
            else:
                chunks.append("[")
                for index, element in enumerate(item):
                    if index:
                        chunks.append(",")
                    emit(element)
                chunks.append("]")
            active.remove(id(item))
        else:
            raise ValidationError(f"Unsupported JSON value type {type(item).__name__}")

    try:
        emit(value)
    except RecursionError as exc:
        raise ValidationError("JSON value is nested too deeply") from exc
    return "".join(chunks).encode("utf-8")


def digest(domain: str, value: object) -> str:
    """Hash a value together with its identifier domain."""
    return f"{domain}:sha256:{hashlib.sha256(canonicalize([text(domain), value])).hexdigest()}"


def fields(
    value: object, required: set[str], optional: Iterable[str] = (),
) -> dict[str, JSONValue]:
    """Require the given keys and reject unrecognized schema fields."""
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise ValidationError("Expected an object with string field names")
    actual = set(value)
    missing = required - actual
    unexpected = actual - required - set(optional)
    if missing or unexpected:
        errors = []
        if missing:
            errors.append("missing required fields " + ", ".join(sorted(missing)))
        if unexpected:
            errors.append(f"{len(unexpected)} unrecognized fields")
        raise ValidationError("Invalid object (" + ", ".join(errors) + ")")
    return dict(value)


def text(value: object) -> str:
    """Validate a nonempty schema string with no control characters."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("Expected a nonempty string")
    _valid_unicode(value)
    if _CONTROL.search(value):
        raise ValidationError("Unexpected control character in string")
    return value


def integer(value: object) -> int:
    """Validate a nonnegative integer that can be represented without rounding."""
    if type(value) is not int or not 0 <= value <= MAX_SAFE_INTEGER:
        raise ValidationError("Expected a nonnegative integer in the safe integer range")
    return value


def _safe_component(component: str) -> bool:
    return (
        component not in {"", ".", ".."}
        and not component.endswith((".", " "))
        and component.partition(".")[0].rstrip(" ").upper() not in _DEVICE_NAMES
        and not any(char in component for char in '\\:<>"|?*')
    )


def relative_path(value: str) -> str:
    """Validate an already normalized project-relative path without filesystem I/O."""
    value = text(value)
    if not all(_safe_component(part) for part in value.split("/")):
        raise ValidationError("Expected a portable, normalized relative path")
    return value


def placement_path(value: str) -> str:
    """Validate a relative data destination outside reserved metadata namespaces."""
    value = relative_path(value)
    first, *remaining = value.casefold().split("/")
    if (
        first in _RESERVED_ROOT_NAMES
        or first.startswith(_RESERVED_ROOT_PREFIXES)
        or any(part in _RESERVED_COMPONENTS or part.startswith(_RESERVED_PREFIXES)
               for part in (first, *remaining))
    ):
        raise ValidationError("Data destination uses a reserved project metadata path")
    return value


def _atomic_write_at(parent: int, name: str, data: bytes, *, overwrite: bool) -> None:
    """Publish within an already opened directory without resolving a path again."""
    while True:
        staged = f".mona-stage-{secrets.token_hex(16)}"
        try:
            fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
            break
        except FileExistsError:
            continue
    try:
        with os.fdopen(fd, "wb") as temp:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        if overwrite:
            os.replace(staged, name, src_dir_fd=parent, dst_dir_fd=parent)
        else:
            os.link(staged, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.unlink(staged, dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(staged, dir_fd=parent)
        except FileNotFoundError:
            pass


def atomic_write(path: Path, data: bytes, *, overwrite: bool = False) -> None:
    """Publish a complete metadata file atomically in a caller-approved directory."""
    path = Path(path)
    if os.name == "posix":
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            _atomic_write_at(parent, path.name, data, overwrite=overwrite)
        finally:
            os.close(parent)
        return

    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".mona-stage-", delete=False) as temp:
            staged = Path(temp.name)
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        if overwrite:
            os.replace(staged, path)
        else:
            os.link(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
