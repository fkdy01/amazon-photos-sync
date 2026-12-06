import sqlite3
import sys

from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.heritage_store import HeritageStore


MD5 = "a" * 32
SIZE = 12345


@pytest.fixture
def store(tmp_path):

    with HeritageStore(
        tmp_path / "heritage.db"
    ) as db:

        yield db


def observe(store, backend="LOCAL", locator="/photo.jpg"):

    return store.observe(
        MD5,
        SIZE,
        backend,
        locator,
        filename="photo.jpg",
        capture_date="2020-06-15",
    )


def test_129_schema_initialization(store):

    tables = {
        row[0]
        for row in store.db.execute("""
            SELECT name FROM sqlite_master
            WHERE type='table'
        """)
    }

    assert tables == {
        "contents",
        "locations",
        "deletion_requests",
        "events",
    }


def test_130_new_content(store):

    observe(store)

    assert store.stats()["contents"] == 1
    assert store.stats()["locations"] == 1
    assert store.stats()["events"] == 2


def test_131_same_content_two_backends(store):

    first = observe(store)

    second = observe(
        store,
        "AMAZON",
        "amazon-id-001"
    )

    assert first == second
    assert store.stats()["contents"] == 1
    assert store.stats()["locations"] == 2
    assert store.stats()["unique_bytes"] == SIZE


def test_132_duplicate_observation(store):

    observe(store)
    before = store.stats()

    observe(store)

    assert store.stats() == before


def test_133_multiple_amazon_copies(store):

    observe(store, "AMAZON", "id-001")
    observe(store, "AMAZON", "id-002")

    assert store.stats()["contents"] == 1
    assert store.stats()["locations"] == 2


def test_134_default_keep(store):

    observe(store)

    row = store.db.execute("""
        SELECT desired_state FROM contents
    """).fetchone()

    assert row["desired_state"] == "KEEP"


def test_135_permanent_heritage_record(store):

    observe(store)

    with pytest.raises(sqlite3.IntegrityError):

        with store.db:
            store.db.execute("DELETE FROM contents")

    assert store.stats()["contents"] == 1


def test_136_events_append_only(store):

    observe(store)

    with pytest.raises(sqlite3.IntegrityError):

        with store.db:
            store.db.execute("DELETE FROM events")

    with pytest.raises(sqlite3.IntegrityError):

        with store.db:
            store.db.execute("""
                UPDATE events
                SET event_type='ALTERED'
            """)

    assert store.stats()["events"] == 2


def test_137_invalid_md5(store):

    with pytest.raises(ValueError):

        store.observe(
            "invalid",
            SIZE,
            "LOCAL",
            "/photo.jpg"
        )

    assert store.stats()["contents"] == 0


def test_138_invalid_size(store):

    with pytest.raises(ValueError):

        store.observe(
            MD5,
            -1,
            "LOCAL",
            "/photo.jpg"
        )


def test_139_outside_backend_refused(store):

    with pytest.raises(ValueError):

        store.observe(
            MD5,
            SIZE,
            "NEXTCLOUD",
            "/photo.jpg"
        )


def test_140_deleted_content_reappears(store):

    content_id = observe(store)

    # Simulation d'une decision de suppression
    # deja approuvee par un utilisateur.

    with store.db:

        store.db.execute("""
            UPDATE contents
            SET desired_state='DELETE'
            WHERE content_id=?
        """, (content_id,))

        store.db.execute("""
            UPDATE locations
            SET observed_state='ABSENT'
            WHERE content_id=?
        """, (content_id,))

    observe(store)

    row = store.db.execute("""
        SELECT desired_state FROM contents
        WHERE content_id=?
    """, (content_id,)).fetchone()

    assert row["desired_state"] == "DELETE"

    event = store.db.execute("""
        SELECT event_type FROM events
        ORDER BY event_id DESC
        LIMIT 1
    """).fetchone()

    assert event["event_type"] == (
        "DELETED_CONTENT_REAPPEARED"
    )
