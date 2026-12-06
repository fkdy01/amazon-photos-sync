import hashlib
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.inventory_manager import InventoryManager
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
        },
    }


class FakeAmazon:

    def __init__(self, items):

        self.items = items
        self.calls = 0
        self.mode = "normal"

    def authenticate(self):
        return "root-test"

    def search(self, offset=0, limit=200):

        self.calls += 1

        if self.mode == "auth_error" and self.calls > 1:
            raise AuthenticationError("Session expired")

        total = len(self.items)

        if self.mode == "count_change" and self.calls > 1:
            total += 1

        if self.mode == "duplicate_page":
            offset = 0

        data = self.items[offset:offset + limit]

        if self.mode == "empty_page" and self.calls > 1:
            data = []

        return {
            "count": total,
            "data": data,
        }


@pytest.fixture
def env(tmp_path):

    db = sqlite3.connect(tmp_path / "amazon.db")

    db.execute("""
        CREATE TABLE assets (
            amazon_id TEXT PRIMARY KEY,
            filename TEXT,
            md5 TEXT,
            size INTEGER,
            mime_type TEXT,
            created_date TEXT,
            modified_date TEXT,
            capture_date TEXT,
            raw_json TEXT,
            indexed_at TEXT
        )
    """)

    initial = [asset(n) for n in range(10, 0, -1)]

    with db:
        db.executemany("""
            INSERT INTO assets
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, [
            InventoryManager.normalize(item)
            for item in initial
        ])

    client = FakeAmazon(initial.copy())

    manager = InventoryManager(
        client,
        db,
        page_size=2,
        overlap_pages=2,
        delay=0,
    )

    yield db, client, manager

    db.close()


def count(db):

    return db.execute(
        "SELECT COUNT(*) FROM assets"
    ).fetchone()[0]


def test_43_no_change(env):

    db, client, manager = env

    result = manager.refresh()

    assert result["added"] == 0
    assert result["updated"] == 0
    assert result["pages"] == 2
    assert result["count_matches"]


def test_44_dry_run(env):

    db, client, manager = env

    client.items.insert(0, asset(11))

    result = manager.refresh()

    assert result["added"] == 1
    assert not result["published"]
    assert count(db) == 10


def test_45_publish(env):

    db, client, manager = env

    client.items.insert(0, asset(11))

    result = manager.refresh(execute=True)

    assert result["published"]
    assert count(db) == 11


def test_46_idempotence(env):

    db, client, manager = env

    client.items.insert(0, asset(11))

    manager.refresh(execute=True)

    result = manager.refresh(execute=True)

    assert result["added"] == 0
    assert count(db) == 11


def test_47_remote_deletion(env):

    db, client, manager = env

    client.items.pop()

    result = manager.refresh(execute=True)

    assert not result["count_matches"]
    assert not result["published"]
    assert count(db) == 10


def test_48_count_change(env):

    db, client, manager = env

    client.items.insert(0, asset(11))
    client.mode = "count_change"

    with pytest.raises(ProtocolError):
        manager.refresh(execute=True)

    assert count(db) == 10


def test_49_duplicate_page(env):

    db, client, manager = env

    client.mode = "duplicate_page"

    with pytest.raises(ProtocolError):
        manager.refresh(execute=True)

    assert count(db) == 10


def test_50_auth_interruption(env):

    db, client, manager = env

    client.items.insert(0, asset(11))
    client.mode = "auth_error"

    with pytest.raises(AuthenticationError):
        manager.refresh(execute=True)

    assert count(db) == 10


def test_51_page_limit(env):

    db, client, manager = env

    client.items.insert(0, asset(11))

    result = manager.refresh(
        execute=True,
        max_pages=1,
    )

    assert not result["scan_completed"]
    assert not result["published"]
    assert count(db) == 10


def test_52_update_metadata(env):

    db, client, manager = env

    client.items[0]["name"] = "renamed.jpg"
    client.items[0]["modifiedDate"] = (
        "2026-12-05T12:00:00Z"
    )

    result = manager.refresh(execute=True)

    assert result["updated"] == 1
    assert result["published"]
    assert count(db) == 10

    name = db.execute("""
        SELECT filename FROM assets
        WHERE amazon_id = 'id-10'
    """).fetchone()[0]

    assert name == "renamed.jpg"


def test_151_incremental_publication_history(env):

    db, client, manager = env
    client.items.insert(0, asset(11))

    result = manager.refresh(execute=True)

    row = db.execute("""
        SELECT kind, previous_count, new_count,
               observed_count, qualified_for_absence
        FROM publication_history
    """).fetchone()

    assert row == (
        "INCREMENTAL", 10, 11,
        result["scanned"], 0
    )


def test_152_dry_run_no_publication_history(env):

    db, client, manager = env

    before = db.total_changes

    manager.refresh()

    assert db.total_changes == before

    assert not db.execute("""
        SELECT 1 FROM sqlite_master
        WHERE name='publication_history'
    """).fetchone()


def test_153_refused_incremental_no_history(env):

    db, client, manager = env

    client.items.pop()

    result = manager.refresh(execute=True)

    assert not result["published"]

    assert not db.execute("""
        SELECT 1 FROM sqlite_master
        WHERE name='publication_history'
    """).fetchone()


def test_154_incremental_history_rollback(
    env, monkeypatch
):

    db, client, manager = env

    import amazon_sync.inventory_manager as module

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError(
            "Simulated history failure"
        )

    client.items.insert(0, asset(11))

    monkeypatch.setattr(
        module, "record_publication", fail
    )

    with pytest.raises(sqlite3.OperationalError):
        manager.refresh(execute=True)

    assert count(db) == 10
    assert not db.in_transaction
