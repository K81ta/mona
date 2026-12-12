"""Cache publication and recovery across separated processes."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mona.contracts.storage import StoreQuery
from mona.core.models import Content
from mona.core.state import Verification
from mona.storage.cache import PrivateCache

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative cache")


def _process(code: str, *args: Path) -> subprocess.Popen:
    source = Path(__file__).resolve().parents[2] / "src"
    env = {**os.environ, "PYTHONPATH": str(source)}
    return subprocess.Popen(
        [sys.executable, "-c", code, *map(str, args)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _await_file(path: Path, process: subprocess.Popen) -> None:
    end = time.monotonic() + 10
    while not path.exists() and time.monotonic() < end and process.poll() is None:
        time.sleep(0.01)
    assert path.exists(), process.communicate(timeout=2)


def test_same_content_requests_block_and_transfer_one_body(tmp_path):
    root = tmp_path / "cache"
    partial = tmp_path / "partial"
    waiting = tmp_path / "waiting"
    release = tmp_path / "release"
    code = """
import sys
import time
from pathlib import Path

from mona.contracts.storage import StoreQuery
from mona.core.models import Content
from mona.storage.cache import PrivateCache

root, partial, waiting, release, role = map(Path, sys.argv[1:])
payload = b'complete payload'
cache = PrivateCache(root)
content = Content.from_bytes(payload)
if role.name == 'follower':
    waiting.touch()
with cache.writer(StoreQuery(role.name, content)) as writer:
    if writer.existing is None:
        with writer.staging_path.open('wb') as stage:
            stage.write(payload[:3])
            stage.flush()
            partial.touch()
            while not release.exists():
                time.sleep(0.01)
            stage.write(payload[3:])
        print(len(payload))
    else:
        print(0)
    assert writer.commit(content).path.read_bytes() == payload
"""
    with _process(code, root, partial, waiting, release, Path("leader")) as leader:
        try:
            _await_file(partial, leader)
            with _process(code, root, partial, waiting, release, Path("follower")) as follower:
                try:
                    _await_file(waiting, follower)
                    cache = PrivateCache(root)
                    content = Content.from_bytes(b"complete payload")
                    assert not cache.object_path(content).exists()
                    assert not cache.find((StoreQuery("during-download", content),))[0].locations
                    with pytest.raises(subprocess.TimeoutExpired):
                        follower.wait(timeout=0.2)
                    release.touch()
                    assert leader.communicate(timeout=10) == ("16\n", "")
                    assert follower.communicate(timeout=10) == ("0\n", "")
                    assert leader.returncode == follower.returncode == 0
                    assert cache.usage().entries == 1
                finally:
                    if follower.poll() is None:
                        follower.kill()
        finally:
            if leader.poll() is None:
                leader.kill()


def test_interrupted_publication_recovers_same_content_after_index_loss(tmp_path):
    code = """
import os
import sys
from pathlib import Path

from mona.contracts.storage import StoreQuery
from mona.core.models import Content
from mona.storage.cache import PrivateCache

class InterruptedCache(PrivateCache):
    def _record_object(self, measured, info):
        os._exit(21)

cache = InterruptedCache(Path(sys.argv[1]))
content = Content.from_bytes(b'bytes before interruption')
with cache.writer(StoreQuery('interrupted', content)) as writer:
    writer.staging_path.write_bytes(b'bytes before interruption')
    writer.commit(content)
"""
    root = tmp_path / "cache"
    with _process(code, root) as process:
        try:
            assert process.communicate(timeout=10) == ("", "")
            assert process.returncode == 21
        finally:
            if process.poll() is None:
                process.kill()

    cache = PrivateCache(root)
    content = Content.from_bytes(b"bytes before interruption")
    query = StoreQuery("recovery", content)
    assert not cache.find((query,))[0].locations
    assert cache.object_path(content).read_bytes() == b"bytes before interruption"
    with cache.writer(query) as writer:
        assert writer.existing is not None
        assert writer.existing.content == content
        assert not writer.staging_path.exists()
    assert cache.find((query,))[0].locations[0].content == content
    assert cache.verify((content,))[0].verification is Verification.VERIFIED
