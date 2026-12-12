"""Keep tests and their subprocesses independent of the caller's data stores."""

import pytest


@pytest.fixture(autouse=True)
def isolate_user_directories(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("mona-home")
    monkeypatch.setenv("HOME", str(home))
    for name in ("CACHE", "CONFIG", "DATA", "STATE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(home / name.lower()))
