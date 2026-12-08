import pytest

from mona.models import SpecError
from mona.planner import expand, expand_source, parse_source
from mona.providers import LocatedSource, ProviderClient


@pytest.mark.parametrize(("url", "options", "out"), [
    ("https://host/reads%20sample.fq.gz", {}, "data/reads sample.fq.gz"),
    ("ftp://host/path/bio.gz", {}, "data/bio.gz"),
    ("https://host/path/data?format=gz", {"out_dir": "assets"}, "assets/data"),
    ("https://host/path/", {"out": "assets/custom.gz"}, "assets/custom.gz"),
    ("https://host/path/", {}, "data/download"),
])
def test_direct_registration_declares_url_without_probing_it(url, options, out):
    entry, = expand_source(parse_source(url), client=None, diagnostic=pytest.fail, **options)
    assert entry == {"out": out, "source": {"kind": "url", "url": url}}
    assert ProviderClient(None).locate_source(entry["source"]) == LocatedSource(url)


def test_direct_registration_normalizes_an_explicit_checksum():
    source = {"url": "https://host/data.gz", "checksum": "md5:" + "A" * 32}
    entry, = expand_source(parse_source(source["url"]), client=None, checksum=source["checksum"], diagnostic=pytest.fail)
    assert entry == {"out": "data/data.gz", "source": {"kind": "url", **source, "checksum": "md5:" + "a" * 32}}
    assert ProviderClient(None).locate_source(entry["source"]) == LocatedSource(
        "https://host/data.gz", checksum="md5:" + "a" * 32,
    )


@pytest.mark.parametrize("source", [
    {}, {"url": "https://user:password@host/data"}, {"url": "https://host/data?token=private"},
    {"url": "https://[bad"}, {"url": "file:///data"}, {"url": "https://host/data", "checksum": "abc"},
])
def test_invalid_direct_recipe_fails_without_probing(source):
    with pytest.raises(SpecError):
        expand("url", source, client=None, diagnostic=pytest.fail)


@pytest.mark.parametrize("url", [
    "https://host/data?X-Amz-Signature=private-credential", "https://user:private-credential@host/data",
])
def test_add_rejects_direct_credentials_without_echoing_them(url, tmp_path, capsys):
    from mona import cli

    assert cli.main(["--project", str(tmp_path), "add", url]) == 2
    output = capsys.readouterr()
    assert "shareable" in output.err
    assert "private-credential" not in output.out + output.err
    assert not (tmp_path / "mona.toml").exists()
    assert not (tmp_path / "mona.lock").exists()
