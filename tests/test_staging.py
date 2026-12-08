import os
import stat

import pytest

from mona import project, staging


def test_windows_metadata_stages_directly_in_the_destination(tmp_path, monkeypatch):
    class WindowsOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

        def mkdir(self, *args, **kwargs):
            pytest.fail("Windows staging must inherit its DACL directly from the final parent")

        def open(self, path, flags, mode, *, dir_fd):
            assert path.parent == tmp_path and path.name.startswith(".mona.toml.")
            assert mode == 0o600 and flags & os.O_EXCL
            return os.open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(staging, "os", WindowsOS())
    manifest = tmp_path / "mona.toml"
    project.commit(manifest, "version = 6\n", unchanged=lambda: True)
    assert manifest.read_text() == "version = 6\n"
    assert list(tmp_path.iterdir()) == [manifest]


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="Linux directory descriptor without read access")
def test_stage_directory_recovers_owner_read_access(tmp_path):
    previous_mask = os.umask(0o777)
    try:
        with staging.stage_file(tmp_path, "stage-") as staged:
            stage, = tmp_path.iterdir()
            assert stat.S_IMODE(stage.stat().st_mode) == 0o700
            assert stat.S_IMODE(os.fstat(staged.stream.fileno()).st_mode) == 0o600
            staged.stream.write(b"private")
            staged.finish()
            assert stat.S_IMODE((stage / staged.name).stat().st_mode) == 0
    finally:
        os.umask(previous_mask)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
def test_stage_directory_chmod_does_not_follow_a_replacement_symlink(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    outside.chmod(0o755)
    moved_stage = tmp_path / "moved"
    fchmod = os.fchmod

    def replace_and_chmod(fd, mode):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directory, = tmp_path.glob("stage-*")
            directory.rename(moved_stage)
            directory.symlink_to(outside, target_is_directory=True)
        fchmod(fd, mode)

    monkeypatch.setattr(staging.os, "fchmod", replace_and_chmod)
    previous_mask = os.umask(0o200)
    try:
        with pytest.raises(OSError), staging.stage_file(tmp_path, "stage-") as staged:
            staged.stream.write(b"private")
    finally:
        os.umask(previous_mask)

    assert stat.S_IMODE(outside.stat().st_mode) == 0o755
    assert list(outside.iterdir()) == list(moved_stage.iterdir()) == []
