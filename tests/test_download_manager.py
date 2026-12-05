import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.transfers import TransferStore
from amazon_sync.download_manager import (
    DownloadManager,
    execution_lock,
)
from amazon_sync.exceptions import (
    AuthenticationError,
    TransientError,
    IntegrityError,
)


CONTENT = b"Simulated original photo"
MD5 = hashlib.md5(CONTENT).hexdigest()


ASSET = {
    "amazon_id": "test-photo-001",
    "filename": "photo.jpg",
    "md5": MD5,
    "size": len(CONTENT),
}


class FakeAmazonClient:

    def __init__(self):
        self.error = None
        self.auth_error = None
        self.download_calls = 0
        self.metadata_changed = False

    def authenticate(self):
        if self.auth_error:
            raise self.auth_error

        return "root-test"

    def get_node(self, amazon_id):

        return {
            "id": amazon_id,
            "ownerId": "test-owner",
            "contentProperties": {
                "md5": MD5,
                "size": (
                    len(CONTENT) + 1
                    if self.metadata_changed
                    else len(CONTENT)
                ),
            },
        }

    def download(
        self,
        amazon_id,
        destination,
        metadata=None,
    ):

        self.download_calls += 1

        if self.error:
            raise self.error

        destination = Path(destination)

        if destination.exists():

            if destination.read_bytes() == CONTENT:
                return {
                    "status": "already_present"
                }

            raise IntegrityError(
                "Destination non conforme"
            )

        destination.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        destination.write_bytes(CONTENT)

        return {"status": "downloaded"}


@pytest.fixture
def env(tmp_path):

    with TransferStore(
        tmp_path / "transfers.db"
    ) as store:

        client = FakeAmazonClient()

        destination = (
            tmp_path / "incoming" / "photo.jpg"
        )

        manager = DownloadManager(
            client,
            store,
            tmp_path / "download.lock",
            max_attempts=3,
            delay=0,
        )

        yield store, client, manager, destination


def task(store):

    return store.db.execute(
        "SELECT * FROM transfers ORDER BY id LIMIT 1"
    ).fetchone()


def enqueue(env):

    store, client, manager, dest = env

    assert store.enqueue(ASSET, dest)

    return store, client, manager, dest


def test_18_enqueue(env):

    store, client, manager, dest = enqueue(env)

    assert task(store)["status"] == "PENDING"
    assert task(store)["attempts"] == 0


def test_19_duplicate_md5(env):

    store, client, manager, dest = enqueue(env)

    duplicate = ASSET | {
        "amazon_id": "another-id"
    }

    assert not store.enqueue(
        duplicate,
        dest.with_name("another.jpg")
    )

    assert store.db.execute(
        "SELECT COUNT(*) FROM transfers"
    ).fetchone()[0] == 1


def test_20_download_success(env):

    store, client, manager, dest = enqueue(env)

    manager.run(1)

    assert task(store)["status"] == "DONE"
    assert task(store)["attempts"] == 1
    assert dest.read_bytes() == CONTENT


def test_21_idempotence(env):

    store, client, manager, dest = enqueue(env)

    manager.run(1)
    manager.run(1)

    assert client.download_calls == 1
    assert task(store)["status"] == "DONE"


def test_22_pause_auth(env):

    store, client, manager, dest = enqueue(env)

    client.error = AuthenticationError(
        "Session expiree"
    )

    with pytest.raises(AuthenticationError):
        manager.run(1)

    assert task(store)["status"] == "PAUSED_AUTH"
    assert task(store)["attempts"] == 0
    assert not dest.exists()


def test_23_resume_auth(env):

    store, client, manager, dest = enqueue(env)

    client.error = AuthenticationError(
        "Session expiree"
    )

    with pytest.raises(AuthenticationError):
        manager.run(1)

    client.error = None

    manager.run(1)

    assert task(store)["status"] == "DONE"
    assert dest.read_bytes() == CONTENT
    assert task(store)["attempts"] == 1


def test_24_transient_error(env):

    store, client, manager, dest = enqueue(env)

    client.error = TransientError(
        "Erreur reseau"
    )

    manager.run(1)

    assert task(store)["status"] == "RETRY"
    assert task(store)["attempts"] == 1
    assert not dest.exists()


def test_25_retry_exhausted(env):

    store, client, manager, dest = enqueue(env)

    client.error = TransientError(
        "Erreur persistante"
    )

    for _ in range(3):
        manager.run(1)

    assert task(store)["status"] == "FAILED"
    assert task(store)["attempts"] == 3

    manager.run(1)

    assert client.download_calls == 3


def test_26_recover_interrupted(env):

    store, client, manager, dest = enqueue(env)

    tid = task(store)["id"]

    store.mark_running(tid)

    assert task(store)["status"] == "RUNNING"

    store.recover()

    assert task(store)["status"] == "RETRY"

    manager.run(1)

    assert task(store)["status"] == "DONE"
    assert dest.read_bytes() == CONTENT


def test_27_stale_metadata(env):

    store, client, manager, dest = enqueue(env)

    client.metadata_changed = True

    manager.run(1)

    assert task(store)["status"] == "FAILED"
    assert task(store)["last_error"] == "IntegrityError"
    assert client.download_calls == 0


def test_28_existing_file(env):

    store, client, manager, dest = enqueue(env)

    dest.parent.mkdir(parents=True)
    dest.write_bytes(CONTENT)

    manager.run(1)

    assert task(store)["status"] == "DONE"
    assert dest.read_bytes() == CONTENT


def test_29_execution_lock(env):

    store, client, manager, dest = enqueue(env)

    with execution_lock(manager.lock_path):

        with pytest.raises(RuntimeError):
            manager.run(1)

    assert task(store)["status"] == "PENDING"


def test_30_integrity_error(env):

    store, client, manager, dest = enqueue(env)

    client.error = IntegrityError(
        "MD5 non conforme"
    )

    manager.run(1)

    assert task(store)["status"] == "FAILED"
    assert task(store)["last_error"] == "IntegrityError"
    assert not dest.exists()
