"""The storage composition exposes concrete implementations of every port."""

from mona.contracts import storage
from mona.contracts.common import ProjectFiles
from mona.core.models import Content
from mona.storage.budget import OperationBudget
from mona.storage.cache import PrivateCache
from mona.storage.service import StorageService


def test_storage_composition_and_nested_sessions_satisfy_the_wave_2a_ports(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    pool = storage.SharedPoolSpec("lab", tmp_path / "pool", tmp_path / "pool" / "index.json")
    service = StorageService(cache=PrivateCache(tmp_path / "cache"), pools=(pool,))
    assert isinstance(service, storage.Storage)
    assert isinstance(service.cache, storage.Cache)
    assert isinstance(service.pools[0], storage.SharedPool)
    assert isinstance(service.pool_admin, storage.SharedPoolAdmin)
    assert isinstance(service.materializer, storage.Materializer)
    assert isinstance(service.transfer, storage.Transfer)
    assert isinstance(service.workspace, storage.Workspace)
    assert isinstance(service.transaction, storage.ProjectTransaction)

    payload = b"contract"
    content = Content.from_bytes(payload)
    with service.cache.writer(storage.StoreQuery("payload", content)) as writer:
        assert isinstance(writer, storage.CacheWriter)
        writer.staging_path.write_bytes(payload)
        assert writer.commit(content).path.read_bytes() == payload

    budget = OperationBudget(len(payload))
    assert isinstance(budget, storage.TransferBudget)
    with budget.reserve(len(payload)) as reservation:
        assert isinstance(reservation, storage.TransferReservation)
        reservation.consume(len(payload))
    assert budget.consumed_bytes == len(payload)

    files = ProjectFiles(project)
    expected = service.transaction.revision(files)
    with service.transaction.begin(files, expected=expected) as session:
        assert isinstance(session, storage.ProjectWriteSession)
        assert session.revision == expected
