import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.exceptions import (
    AuthenticationError,
    ProtocolError,
)


def asset(n):

    content = f"photo-{n}".encode()

    return {
        "id": f"id-{n}",
        "name": f"photo-{n}.jpg",
        "createdDate": "2026-12-05T10:00:00Z",
        "modifiedDate": "2026-12-05T10:00:00Z",
        "contentProperties": {
            "md5": hashlib.md5(content).hexdigest(),
            "size": len(content),
            "contentType": "image/jpeg",
        }
    }


class FakeAmazon:

    def __init__(self, total=10):

        self.items = [
            asset(n)
            for n in range(total, 0, -1)
        ]

        self.calls = 0
        self.mode = "normal"
        self.fail_after = None

    def authenticate(self):
        return "root-test"

    def search(self, offset=0, limit=200):

        self.calls += 1

        if (
            self.fail_after is not None
            and self.calls > self.fail_after
        ):
            raise AuthenticationError(
                "Session expired"
            )

        total = len(self.items)

        if self.mode == "count_change" and offset:
            total += 1

        if self.mode == "duplicate_page":
            offset = 0

        data = self.items[offset:offset + limit]

        if self.mode == "empty_page":
            data = []

        return {
            "count": total,
            "data": data,
        }


@pytest.fixture
def env(tmp_path):

    path = tmp_path / "staging.db"
    client = FakeAmazon()

    with FullInventoryManager(
        client,
        path,
        page_size=2,
        delay=0,
    ) as manager:

        yield client, manager, path


def count(manager):

    return manager.db.execute(
        "SELECT COUNT(*) FROM assets"
    ).fetchone()[0]


def test_53_initial_state(env):

    client, manager, path = env

    assert manager.state()["next_offset"] == 0
    assert manager.state()["completed"] == 0
    assert count(manager) == 0


def test_54_partial_scan(env):

    client, manager, path = env

    state = manager.run(max_pages=2)

    assert state["next_offset"] == 4
    assert state["completed"] == 0
    assert count(manager) == 4


def test_55_resume(env):

    client, manager, path = env

    manager.run(max_pages=2)

    state = manager.run(max_pages=2)

    assert state["next_offset"] == 8
    assert count(manager) == 8


def test_56_complete_scan(env):

    client, manager, path = env

    state = manager.run()

    assert state["completed"] == 1
    assert state["next_offset"] == 10
    assert count(manager) == 10


def test_57_completed_idempotence(env):

    client, manager, path = env

    manager.run()

    calls = client.calls

    manager.run()

    assert client.calls == calls
    assert count(manager) == 10


def test_58_auth_interruption(env):

    client, manager, path = env

    client.fail_after = 2

    with pytest.raises(AuthenticationError):

        manager.run()

    assert manager.state()["next_offset"] == 4
    assert count(manager) == 4


def test_59_resume_after_auth(env):

    client, manager, path = env

    client.fail_after = 2

    with pytest.raises(AuthenticationError):

        manager.run()

    client.fail_after = None

    state = manager.run()

    assert state["completed"] == 1
    assert count(manager) == 10


def test_60_remote_count_change(env):

    client, manager, path = env

    client.mode = "count_change"

    with pytest.raises(ProtocolError):

        manager.run()

    assert count(manager) == 2


def test_61_duplicate_page(env):

    client, manager, path = env

    client.mode = "duplicate_page"

    with pytest.raises(ProtocolError):

        manager.run()

    assert count(manager) == 2
    assert manager.state()["next_offset"] == 2


def test_62_resume_changed_metadata(env):

    client, manager, path = env

    manager.run(max_pages=2)

    client.items[0]["name"] = "modified.jpg"

    with pytest.raises(ProtocolError):

        manager.run()

    assert count(manager) == 4
    assert manager.state()["next_offset"] == 4


def test_63_unexpected_empty_page(env):

    client, manager, path = env

    client.mode = "empty_page"

    with pytest.raises(ProtocolError):

        manager.run()

    assert count(manager) == 0


def test_64_persistent_checkpoint(tmp_path):

    path = tmp_path / "persistent.db"

    client = FakeAmazon()

    with FullInventoryManager(
        client,
        path,
        page_size=2,
        delay=0,
    ) as manager:

        manager.run(max_pages=2)

    with FullInventoryManager(
        client,
        path,
        page_size=2,
        delay=0,
    ) as manager:

        assert manager.state()["next_offset"] == 4

        state = manager.run()

        assert state["completed"] == 1
        assert count(manager) == 10
