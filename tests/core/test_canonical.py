"""Fixed RFC 8785 values and mona's strict format rules."""

import hashlib
import struct
from concurrent.futures import ThreadPoolExecutor

import pytest

from mona.core.canonical import (
    MAX_SAFE_INTEGER,
    ValidationError,
    atomic_write,
    canonicalize,
    digest,
    fields,
    integer,
    loads,
    placement_path,
    relative_path,
    text,
)

# IEEE 754 bit patterns and canonical outputs from RFC 8785 Appendix B.
_APPENDIX_B = (
    ("0000000000000000", "0"),
    ("8000000000000000", "0"),
    ("0000000000000001", "5e-324"),
    ("8000000000000001", "-5e-324"),
    ("7fefffffffffffff", "1.7976931348623157e+308"),
    ("ffefffffffffffff", "-1.7976931348623157e+308"),
    ("4340000000000000", "9007199254740992"),
    ("c340000000000000", "-9007199254740992"),
    ("4430000000000000", "295147905179352830000"),
    ("44b52d02c7e14af5", "9.999999999999997e+22"),
    ("44b52d02c7e14af6", "1e+23"),
    ("44b52d02c7e14af7", "1.0000000000000001e+23"),
    ("444b1ae4d6e2ef4e", "999999999999999700000"),
    ("444b1ae4d6e2ef4f", "999999999999999900000"),
    ("444b1ae4d6e2ef50", "1e+21"),
    ("3eb0c6f7a0b5ed8c", "9.999999999999997e-7"),
    ("3eb0c6f7a0b5ed8d", "0.000001"),
    ("41b3de4355555553", "333333333.3333332"),
    ("41b3de4355555554", "333333333.33333325"),
    ("41b3de4355555555", "333333333.3333333"),
    ("41b3de4355555556", "333333333.3333334"),
    ("41b3de4355555557", "333333333.33333343"),
    ("becbf647612f3696", "-0.0000033333333333333333"),
    ("43143ff3c1cb0959", "1424953923781206.2"),
)


@pytest.mark.parametrize(("bits", "representation"), _APPENDIX_B)
def test_rfc_8785_appendix_b_numeric_vectors(bits, representation):
    value = struct.unpack(">d", bytes.fromhex(bits))[0]
    canonical = representation.encode("ascii")
    assert canonicalize(value) == canonical
    assert canonicalize(loads(canonical)) == canonical


def test_raw_utf16_order_preserves_unicode_and_array_order():
    value = {"\ufb33": [1, 0, 1], "😀": {"é": None, "e\u0301": "日本語"}, "\n": "a\x0f/b"}
    expected = '{"\\n":"a\\u000f/b","😀":{"é":"日本語","é":null},"דּ":[1,0,1]}'
    assert canonicalize(value) == expected.encode("utf-8")
    assert loads(r'{"\ud83d\ude00":"日"}') == {"😀": "日"}


@pytest.mark.parametrize(
    "data",
    [
        '{"a": 0, "\\u0061": 1}',
        '[{"dup": [0], "dup": []}]',
        '"\\ud800"',
        '{"\\udead": 5}',
        '"\\ufdd0"',
        '"\\uffff"',
        b'\xff',
        b'\xef\xbb\xbf{}',
        '{} {}',
        '{"a": 0,}',
        "NaN",
        "Infinity",
        "-Infinity",
        "1e309",
        "1e-324",
        "9007199254740993",
        "-9007199254740993",
    ],
)
def test_invalid_json_and_unrepresentable_numbers_are_rejected(data):
    with pytest.raises(ValidationError):
        loads(data)


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan"), 2**53, {1: "x"}, "\udc00"])
def test_non_json_python_values_are_rejected(value):
    with pytest.raises(ValidationError):
        canonicalize(value)


def test_schema_fields_distinguish_null_from_absence():
    assert fields(loads('{"required":null}'), {"required"}, {"optional"}) == {"required": None}
    assert fields(loads('{"required":null,"optional":null}'), {"required"}, {"optional"}) == {
        "required": None, "optional": None,
    }
    with pytest.raises(ValidationError, match="missing"):
        fields({}, {"required"})
    with pytest.raises(ValidationError, match="unrecognized"):
        fields({"required": 1, "other": 0}, {"required"})


def test_domain_separated_digest_and_safe_integer_type():
    assert digest("one", None) == "one:sha256:" + hashlib.sha256(b'["one",null]').hexdigest()
    assert digest("one", ["a", "b"]) != digest("two", ["a", "b"])
    assert digest("one", [1, 2]) != digest("one", [2, 1])
    assert integer(0) == 0
    assert integer(MAX_SAFE_INTEGER) == MAX_SAFE_INTEGER
    for value in (True, -1, 1.0, MAX_SAFE_INTEGER + 1, "1"):
        with pytest.raises(ValidationError):
            integer(value)


@pytest.mark.parametrize("value", ["", " ", "abc\x7f", "abc\x86", "\ud800"])
def test_schema_text_rejects_empty_and_invalid_characters(value):
    with pytest.raises(ValidationError):
        text(value)


def test_noncyclic_shared_container_keeps_multiplicity():
    inner = [None]
    assert canonicalize([inner, inner]) == b"[[null],[null]]"
    inner.append(inner)
    with pytest.raises(ValidationError, match="Cycle"):
        canonicalize(inner)


@pytest.mark.parametrize(
    "path",
    ["", "/a", "//a/b", "a//b", "./a", "a/.", "a/../b", "a/", "a\\b", "C:thing",
     "x/a:stream", "a\x00b", "AUX.fastq", "dir/COM¹.txt", "a?", "a ", "a."],
)
def test_unsafe_path_components_are_rejected(path):
    with pytest.raises(ValidationError):
        relative_path(path)


@pytest.mark.parametrize(
    "path", ["mona.toml", "MONA.LOCK", "mona.pending.json", "inputs.mona.json", ".git/config",
             "x/.mona/state.json", "x/.mona-stage-y", ".mona.toml.tmp"],
)
def test_placement_reserves_metadata_paths(path):
    assert relative_path(path) == path
    with pytest.raises(ValidationError, match="reserved"):
        placement_path(path)


def test_relative_paths_preserve_valid_names_and_literal_percent():
    assert placement_path("data/日本語/%2e%2e") == "data/日本語/%2e%2e"
    assert placement_path("data with space/a.fastq.gz") == "data with space/a.fastq.gz"


def test_atomic_metadata_write_preserves_existing_file(tmp_path):
    dest = tmp_path / "snapshot"
    atomic_write(dest, b"old")
    with pytest.raises(FileExistsError):
        atomic_write(dest, b"new")
    assert dest.read_bytes() == b"old"
    atomic_write(dest, b"new", overwrite=True)
    assert dest.read_bytes() == b"new"
    assert list(tmp_path.iterdir()) == [dest]


def test_atomic_metadata_create_admits_one_concurrent_writer(tmp_path):
    dest = tmp_path / "metadata"

    def write(payload):
        try:
            atomic_write(dest, payload)
        except FileExistsError:
            return None
        return payload

    with ThreadPoolExecutor(max_workers=8) as workers:
        results = tuple(workers.map(write, [str(index).encode() * 4096 for index in range(8)]))
    assert tuple(value for value in results if value is not None) == (dest.read_bytes(),)
    assert list(tmp_path.iterdir()) == [dest]
