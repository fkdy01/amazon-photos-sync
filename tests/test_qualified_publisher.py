import sqlite3
from contextlib import closing

import pytest

from test_full_inventory import FakeAmazon, asset

from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.exceptions import ProtocolError
from amazon_sync.inventory_qualification import qualify, fingerprint
from amazon_sync.inventory_manager import InventoryManager
from amazon_sync.account_identity import enroll_anchor
from amazon_sync.qualification_history import qualification_attempt
from amazon_sync.qualified_publisher import (
    QualifiedInventoryPublisher,
    inventory_rows,
)


def build_env(tmp_path, drop_last=True):

    ref = tmp_path / "amazon.db"
    stage = tmp_path / "staging.db"
    anchor = tmp_path / "identity.json"
    history = tmp_path / "history.db"

    client = FakeAmazon()

    for item in client.items:
        item["ownerId"] = "owner-test"

    client._get = lambda endpoint, params: {
        "data": [{
            "id": "root-test",
            "ownerId": "owner-test",
        }]
    }

    with FullInventoryManager(
        client, stage, page_size=2, delay=0
    ) as manager:

        manager.run()

        with closing(sqlite3.connect(ref)) as db:

            manager.db.backup(db)

            with db:

                if drop_last:
                    db.execute("""
                        DELETE FROM assets
                        WHERE amazon_id='id-10'
                    """)

                db.execute("""
                    CREATE TABLE scan_state (
                        id INTEGER PRIMARY KEY,
                        next_offset INTEGER,
                        expected_count INTEGER,
                        started_at TEXT,
                        updated_at TEXT,
                        completed INTEGER
                    )
                """)

                kept = 9 if drop_last else 10
                db.execute("""
                    INSERT INTO scan_state
                    VALUES (1,?,?,NULL,NULL,1)
                """, (kept, kept))

    publisher = QualifiedInventoryPublisher(
        ref, stage, tmp_path / "backups"
    )

    with closing(sqlite3.connect(ref)) as db:

        db.execute("BEGIN")

        enroll_anchor(
            anchor,
            client,
            db,
            fingerprint(("root-test", "owner-test")),
        )

    return publisher, client, anchor, history


@pytest.fixture
def env(tmp_path):

    return build_env(tmp_path)


@pytest.fixture
def no_change_env(tmp_path):

    """Reference identique au staging : inventaire NO_CHANGE."""

    return build_env(tmp_path, drop_last=False)


def tables(path):

    with closing(sqlite3.connect(path)) as db:

        return {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }


def rows(path):

    with closing(sqlite3.connect(path)) as db:

        return inventory_rows(db)


def make_evidence(env):

    publisher, client, anchor, history = env

    with qualification_attempt(history) as attempt:

        with closing(sqlite3.connect(
            publisher.reference
        )) as ref:

            with closing(sqlite3.connect(
                publisher.staging
            )) as stage:

                ref.execute("BEGIN")
                stage.execute("BEGIN")

                evidence = qualify(
                    client, ref, stage, delay=0
                )

                evidence["attempt_id"] = attempt.attempt_id

                attempt.complete(evidence)

    return evidence


def publish(env, evidence, execute=False):

    publisher, client, anchor, history = env

    return publisher.publish(
        evidence=evidence,
        anchor_path=anchor,
        history_path=history,
        execute=execute,
    )


def count(path):

    with closing(sqlite3.connect(path)) as db:

        return db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]


def test_229_dry_run(env):

    publisher, *_ = env

    result = publish(env, make_evidence(env))

    assert result["added"] == 1
    assert not result["published"]
    assert count(publisher.reference) == 9
    assert not publisher.backup_dir.exists()


def test_230_publication(env):

    publisher, *_ = env

    result = publish(
        env, make_evidence(env), execute=True
    )

    assert result["published"]
    assert count(publisher.reference) == 10
    assert count(result["backup"]) == 9
    assert not result["qualified_for_absence"]

    with closing(sqlite3.connect(
        publisher.reference
    )) as db:

        assert db.execute("""
            SELECT expected_count FROM scan_state
        """).fetchone()[0] == 10


def test_231_changed_reference(env):

    publisher, *_ = env
    evidence = make_evidence(env)

    with closing(sqlite3.connect(
        publisher.reference
    )) as db:

        with db:
            db.execute("""
                DELETE FROM assets WHERE amazon_id='id-9'
            """)

    with pytest.raises(
        ProtocolError, match="Reference digest mismatch"
    ):
        publish(env, evidence, execute=True)


def test_232_failed_qualification(env):

    _, _, _, history = env

    evidence = make_evidence(env)

    with pytest.raises(RuntimeError):
        with qualification_attempt(history):
            raise RuntimeError("Simulated failure")

    with pytest.raises(
        ProtocolError, match="Latest qualification unsuccessful"
    ):
        publish(env, evidence, execute=True)


def test_233_removal_refused(env):

    publisher, *_ = env

    item = asset(11)
    item["ownerId"] = "owner-test"

    with closing(sqlite3.connect(
        publisher.reference
    )) as db:

        with db:
            db.execute("""
                INSERT INTO assets
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, InventoryManager.normalize(item))

    evidence = make_evidence(env)

    with pytest.raises(
        ProtocolError, match="Removed assets forbidden"
    ):
        publish(env, evidence, execute=True)


def test_234_rollback(env, monkeypatch):

    publisher, *_ = env
    evidence = make_evidence(env)

    import amazon_sync.qualified_publisher as module

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("Simulated failure")

    monkeypatch.setattr(module, "record_publication", fail)

    with pytest.raises(sqlite3.OperationalError):
        publish(env, evidence, execute=True)

    assert count(publisher.reference) == 9


def test_256_dry_run_no_change(no_change_env):

    publisher, *_ = no_change_env

    result = publish(no_change_env, make_evidence(no_change_env))

    assert result["added"] == 0
    assert not result["published"]
    assert "publication_id" not in result
    assert count(publisher.reference) == 10
    assert not publisher.backup_dir.exists()
    assert "publication_history" not in tables(
        publisher.reference
    )


def test_257_execute_no_change_publishes(no_change_env):

    publisher, *_ = no_change_env
    before = rows(publisher.reference)

    result = publish(
        no_change_env, make_evidence(no_change_env), execute=True
    )

    assert result["published"]
    assert result["added"] == 0
    assert result["publication_id"] > 0
    assert result["published_at"]
    assert not result["qualified_for_absence"]

    # Assets integralement identiques, aucune ligne ajoutee.
    assert rows(publisher.reference) == before
    assert count(publisher.reference) == 10
    assert count(result["backup"]) == 10

    with closing(sqlite3.connect(
        publisher.reference
    )) as db:

        state = db.execute("""
            SELECT next_offset, expected_count, completed
            FROM scan_state WHERE id=1
        """).fetchone()

        publication = db.execute("""
            SELECT kind, previous_count, new_count,
                   observed_count, qualified_for_absence,
                   published_at
            FROM publication_history
        """).fetchone()

    assert state[:2] == (10, 10)
    assert state[2] == 1
    assert publication[0] == "FULL"
    assert publication[1:4] == (10, 10, 10)
    assert publication[4] == 0
    assert publication[5] == result["published_at"]


def test_258_no_change_transaction_failure(no_change_env, monkeypatch):

    publisher, *_ = no_change_env

    import amazon_sync.qualified_publisher as module

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("Simulated failure")

    monkeypatch.setattr(module, "record_publication", fail)

    with pytest.raises(sqlite3.OperationalError):
        publish(
            no_change_env, make_evidence(no_change_env), execute=True
        )

    assert count(publisher.reference) == 10
    assert "publication_history" not in tables(
        publisher.reference
    )


def test_259_publication_evidence_expired(env, monkeypatch):

    publisher, *_ = env

    import amazon_sync.qualified_publisher as module

    monkeypatch.setattr(module, "MAX_EVIDENCE_AGE", -1)

    with pytest.raises(
        ProtocolError, match="Publication evidence expired"
    ):
        publish(env, make_evidence(env), execute=True)

    assert count(publisher.reference) == 9
    assert "publication_history" not in tables(
        publisher.reference
    )
