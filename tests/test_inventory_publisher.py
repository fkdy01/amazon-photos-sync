import sqlite3
import sys

from pathlib import Path
from datetime import datetime, timezone, timedelta

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.inventory_publisher import (
    InventoryPublisher,
)

from amazon_sync.exceptions import ProtocolError

from test_inventory_comparator import (
    create_db,
    modify,
)


@pytest.fixture
def env(tmp_path):

    reference = tmp_path / "amazon.db"
    staging = tmp_path / "staging.db"
    backups = tmp_path / "backups"

    create_db(
        reference,
        ["A", "B", "C"]
    )

    create_db(
        staging,
        ["A", "B", "C", "D"],
        staging=True
    )

    now = datetime.now(
        timezone.utc
    ).isoformat()

    with sqlite3.connect(staging) as db:

        db.execute("""
            ALTER TABLE scan
            ADD COLUMN started_at TEXT
        """)

        db.execute("""
            ALTER TABLE scan
            ADD COLUMN updated_at TEXT
        """)

        db.execute("""
            UPDATE scan
            SET started_at=?, updated_at=?
        """, (now, now))

    publisher = InventoryPublisher(
        reference,
        staging,
        backups,
    )

    return reference, staging, backups, publisher


def count(path):

    with sqlite3.connect(path) as db:

        return db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]


def test_73_dry_run(env):

    ref, staging, backups, publisher = env

    result = publisher.publish()

    assert result["validated"]
    assert not result["published"]
    assert count(ref) == 3
    assert not backups.exists()


def test_74_incomplete_staging(env):

    ref, staging, backups, publisher = env

    modify(staging, """
        UPDATE scan SET completed=0
    """)

    result = publisher.publish(execute=True)

    assert not result["published"]
    assert count(ref) == 3
    assert not backups.exists()


def test_75_successful_publication(env):

    ref, staging, backups, publisher = env

    result = publisher.publish(execute=True)

    assert result["published"]
    assert count(ref) == 4

    backup = Path(result["backup"])

    assert backup.exists()
    assert count(backup) == 3


def test_76_removal_refused(env):

    ref, staging, backups, publisher = env

    modify(staging, """
        DELETE FROM assets
        WHERE amazon_id='A'
    """)

    modify(staging, """
        UPDATE scan
        SET expected_count=3, next_offset=3
    """)

    result = publisher.publish(execute=True)

    assert not result["published"]
    assert result["removed"] == 1
    assert not backups.exists()


def test_77_removal_approved(env):

    ref, staging, backups, publisher = env

    modify(staging, """
        DELETE FROM assets
        WHERE amazon_id='A'
    """)

    modify(staging, """
        UPDATE scan
        SET expected_count=3, next_offset=3
    """)

    result = publisher.publish(
        execute=True,
        allow_removed=True,
    )

    assert result["published"]

    with sqlite3.connect(ref) as db:

        ids = {
            r[0]
            for r in db.execute(
                "SELECT amazon_id FROM assets"
            )
        }

    assert ids == {"B", "C", "D"}


def test_78_expired_staging(env):

    ref, staging, backups, publisher = env

    old = (
        datetime.now(timezone.utc)
        - timedelta(days=2)
    ).isoformat()

    with sqlite3.connect(staging) as db:

        db.execute("""
            UPDATE scan SET started_at=?
        """, (old,))

    with pytest.raises(ProtocolError):

        publisher.publish(execute=True)

    assert count(ref) == 3
    assert not backups.exists()


def test_79_history(env):

    ref, staging, backups, publisher = env

    publisher.publish(execute=True)

    with sqlite3.connect(ref) as db:

        row = db.execute("""
            SELECT previous_count, new_count
            FROM inventory_history
        """).fetchone()

    assert row == (3, 4)


def test_80_transaction_rollback(env):

    ref, staging, backups, publisher = env

    modify(ref, """
        CREATE TRIGGER reject_insert
        BEFORE INSERT ON assets
        BEGIN
            SELECT RAISE(
                ABORT,
                'Simulated publication failure'
            );
        END
    """)

    with pytest.raises(sqlite3.IntegrityError):

        publisher.publish(execute=True)

    assert count(ref) == 3

    with sqlite3.connect(ref) as db:

        ids = {
            row[0]
            for row in db.execute(
                "SELECT amazon_id FROM assets"
            )
        }

    assert ids == {"A", "B", "C"}


def test_155_full_publication_history(env):

    ref, staging, backups, publisher = env

    result = publisher.publish(execute=True)

    assert result["published"]

    with sqlite3.connect(ref) as db:

        row = db.execute("""
            SELECT kind, previous_count, new_count,
                   observed_count, qualified_for_absence
            FROM publication_history
        """).fetchone()

    assert row == ("FULL", 3, 4, 4, 0)


def test_156_full_dry_run_no_history(env):

    ref, staging, backups, publisher = env

    publisher.publish()

    with sqlite3.connect(ref) as db:

        assert not db.execute("""
            SELECT 1 FROM sqlite_master
            WHERE name='publication_history'
        """).fetchone()


def test_157_incomplete_staging_no_history(env):

    ref, staging, backups, publisher = env

    modify(staging, """
        UPDATE scan SET completed=0
    """)

    result = publisher.publish(execute=True)

    assert not result["published"]

    with sqlite3.connect(ref) as db:

        assert not db.execute("""
            SELECT 1 FROM sqlite_master
            WHERE name='publication_history'
        """).fetchone()


def test_158_full_history_rollback(
    env, monkeypatch
):

    ref, staging, backups, publisher = env

    import amazon_sync.inventory_publisher as module

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError(
            "Simulated history failure"
        )

    monkeypatch.setattr(
        module, "record_publication", fail
    )

    with pytest.raises(sqlite3.OperationalError):
        publisher.publish(execute=True)

    assert count(ref) == 3

    with sqlite3.connect(ref) as db:

        ids = {
            row[0] for row in db.execute(
                "SELECT amazon_id FROM assets"
            )
        }

        assert ids == {"A", "B", "C"}

        assert not db.execute("""
            SELECT 1 FROM sqlite_master
            WHERE name='inventory_history'
        """).fetchone()
