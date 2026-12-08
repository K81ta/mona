"""Read and atomically replace project metadata files."""

import os
import stat

from .models import DataError
from .staging import at, stage_file


def snapshot(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        if os.path.lexists(path):
            raise
        return None


def _fingerprint(path, *, follow_symlinks=False):
    try:
        info = path.stat(follow_symlinks=follow_symlinks)
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def lock_fingerprint(path):
    link = _fingerprint(path)
    target = None
    if link is not None and stat.S_ISLNK(link[2]):
        target = _fingerprint(path, follow_symlinks=True)
    return link, target


def commit(path, content, *, unchanged):
    with stage_file(path.parent, prefix=f".{path.name}.") as staged:
        staged.stream.write(content.encode("utf-8"))
        staged.stream.flush()
        os.fsync(staged.stream.fileno())
        mode = None
        if (info := _fingerprint(path)) is not None and stat.S_ISREG(info[2]):
            mode = stat.S_IMODE(info[2])
        staged.finish(mode)
        if not unchanged():
            raise DataError("project files changed during the command; retry")
        source, source_dir = at(staged.directory, staged.name)
        os.replace(source, path, src_dir_fd=source_dir)
