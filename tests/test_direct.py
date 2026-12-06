import pytest

from mona.models import SpecError
from mona.planner import expand
from mona.providers import ProviderClient


def unexpected(*args):
    pytest.fail(f"unexpected metadata request: {args}")


@pytest.mark.parametrize(("url", "options", "out"), [
    ("https://host/reads%20sample.fq.gz", {}, "data/reads sample.fq.gz"),
    ("ftp://host/path/bio.gz", {}, "data/bio.gz"),
    ("https://host/path/data?format=gz", {"out_dir": "assets"}, "assets/data"),
    ("https://host/path/", {"out": "assets/custom.gz"}, "assets/custom.gz"),
    ("https://host/path/", {}, "data/download"),
])
def test_direct_registration_declares_url_without_probing_it(url, options, out):
    entry, = expand("url", {"url": url}, resolve=unexpected, **options)
    assert entry == {"out": out, "source": {"kind": "url", "url": url}}
    assert ProviderClient(None).locate_source(entry["source"]) == url


def test_direct_registration_normalizes_an_explicit_checksum():
    source = {"url": "https://host/data.gz", "checksum": "md5:" + "A" * 32}
    assert expand("url", source, resolve=unexpected) == [
        {"out": "data/data.gz", "source": {"kind": "url", **source, "checksum": "md5:" + "a" * 32}}
    ]


@pytest.mark.parametrize("source", [
    {}, {"url": "https://user:password@host/data"}, {"url": "https://host/data?token=private"},
    {"url": "https://[bad"}, {"url": "file:///data"}, {"url": "https://host/data", "checksum": "abc"},
])
def test_invalid_direct_recipe_fails_without_probing(source):
    with pytest.raises(SpecError):
        expand("url", source, resolve=unexpected)
