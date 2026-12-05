import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.upload_store import UploadStore
from amazon_sync.upload_manager import UploadManager

from amazon_sync.exceptions import (
    AuthenticationError,
    TransientError,
    UploadUncertainError,
)


CONTENT = b"Simulated upload content"
MD5 = hashlib.md5(CONTENT).hexdigest()


class FakeAmazon:

    def __init__(self):

        self.remote = {}
        self.posts = 0
        self.mode = "normal"
        self.lookup_error = None

    def authenticate(self):
        return "root-test"

    def lookup(self, md5, size):

        if self.lookup_error:
            raise self.lookup_error

        return self.remote.get(md5)

    def upload(self, path, execute=False):

        assert execute

        self.posts += 1

        data = Path(path).read_bytes()
        md5 = hashlib.md5(data).hexdigest()

        if self.mode == "timeout_before":

            raise UploadUncertainError(
                "Timeout avant creation"
            )

        item = {
            "id": "remote-photo",
            "contentProperties": {
                "md5": md5,
                "size": len(data),
            },
        }

        self.remote[md5] = item

        if self.mode == "timeout_after":

            raise UploadUncertainError(
                "Timeout apres creation"
            )

        return {
            "status": "uploaded",
            "amazon_id": item["id"],
        }

    def get_node(self, aid):

        if self.mode == "verify_timeout":

            raise TransientError(
                "Verification indisponible"
            )

        return next(
            i for i in self.remote.values()
            if i["id"] == aid
        )


@pytest.fixture
def env(tmp_path):

    photo = tmp_path / "photo.jpg"
    photo.write_bytes(CONTENT)

    with UploadStore(
        tmp_path / "uploads.db"
    ) as store:

        client = FakeAmazon()

        manager = UploadManager(
            client,
            store,
            client.lookup,
            tmp_path / "upload.lock",
        )

        yield store, client, manager, photo


def task(store):

    return store.db.execute(
        "SELECT * FROM uploads ORDER BY id LIMIT 1"
    ).fetchone()


def test_31_enqueue(env):

    store, client, manager, photo = env

    assert store.enqueue(photo)
    assert task(store)["status"] == "PENDING"
    assert task(store)["md5"] == MD5


def test_32_duplicate_local(env):

    store, client, manager, photo = env

    duplicate = photo.with_name("copy.jpg")
    duplicate.write_bytes(CONTENT)

    assert store.enqueue(photo)
    assert not store.enqueue(duplicate)


def test_33_dry_run(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    result = manager.run()

    assert result["status"] == "dry_run"
    assert client.posts == 0
    assert task(store)["status"] == "PENDING"


def test_34_upload_success(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"
    assert task(store)["amazon_id"] == "remote-photo"


def test_35_already_remote(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    client.upload(photo, execute=True)
    client.posts = 0

    manager.run(execute=True)

    assert client.posts == 0
    assert task(store)["status"] == "ALREADY_PRESENT"


def test_36_changed_local(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    photo.write_bytes(b"Modified content")

    manager.run(execute=True)

    assert client.posts == 0
    assert task(store)["status"] == "FAILED"


def test_37_auth_before_upload(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    client.lookup_error = AuthenticationError(
        "Session expiree"
    )

    with pytest.raises(AuthenticationError):

        manager.run(execute=True)

    assert client.posts == 0
    assert task(store)["status"] == "PAUSED_AUTH"

    client.lookup_error = None

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"


def test_38_timeout_after_creation(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    client.mode = "timeout_after"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "UNCERTAIN"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"


def test_39_timeout_before_creation(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    client.mode = "timeout_before"

    manager.run(execute=True)

    assert task(store)["status"] == "UNCERTAIN"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "REVIEW_REQUIRED"

    manager.run(execute=True)

    assert client.posts == 1


def test_40_crash_recovery(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    store.start_upload(task(store)["id"])

    assert task(store)["status"] == "UPLOADING"

    manager.run(execute=True)

    assert client.posts == 0
    assert task(store)["status"] == "REVIEW_REQUIRED"


def test_41_verify_timeout(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    client.mode = "verify_timeout"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "UNCERTAIN"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"


def test_42_idempotence(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    manager.run(execute=True)
    manager.run(execute=True)
    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"
