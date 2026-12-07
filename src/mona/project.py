"""Read and atomically replace project metadata files."""

import os
import stat
import tempfile
from contextlib import ExitStack
from pathlib import Path

from .models import DataError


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
    with ExitStack() as stack:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as temp:
            staged = Path(temp.name)
            stack.callback(staged.unlink, missing_ok=True)
            temp.write(content.encode("utf-8"))
            temp.flush()
            os.fsync(temp.fileno())
        if (info := _fingerprint(path)) is not None and stat.S_ISREG(info[2]):
            staged.chmod(stat.S_IMODE(info[2]))
        if not unchanged():
            raise DataError("project files changed during the command; retry")
        os.replace(staged, path)
