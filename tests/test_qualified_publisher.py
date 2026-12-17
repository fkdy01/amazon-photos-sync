import sqlite3
import json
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
    ABSENCE_REASON,
    inventory_rows,
)


def build_env(tmp_path, drop_last=True, total=10, extra=()):

    ref = tmp_path / "amazon.db"
    stage = tmp_path / "staging.db"
    anchor = tmp_path / "identity.json"
    history = tmp_path / "history.db"

    client = FakeAmazon(total=total)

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

                for number in extra:
                    item = asset(number)
                    item["ownerId"] = "owner-test"
                    db.execute("""
                        INSERT INTO assets
                        VALUES (?,?,?,?,?,?,?,?,?,?)
                    """, InventoryManager.normalize(item))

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

                kept = (
                    total - (1 if drop_last else 0) + len(extra)
                )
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


def absence_rows(path):

    with closing(sqlite3.connect(path)) as db:

        return db.execute("""
            SELECT publication_id, amazon_id, filename,
                   md5, size, reason, qualified_at, evidence_id
            FROM absence_evidence ORDER BY absence_id
        """).fetchall()


@pytest.fixture
def removal_only_env(tmp_path):

    """Reference complete avec id-1..10, staging qualifie a 9."""

    return build_env(
        tmp_path, drop_last=False, total=9, extra=(10,)
    )


@pytest.fixture
def added_and_removed_env(tmp_path):

    """Reference : id-1..9 et id-11 ; staging : id-1..10."""

    return build_env(tmp_path, drop_last=True, extra=(11,))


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


def test_233_removal_published(removal_only_env):

    """Disparition seule : ligne d'inventaire retiree, preuve
    persistante, aucune autre modification."""

    publisher, *_ = removal_only_env
    before = rows(publisher.reference)
    evidence = make_evidence(removal_only_env)

    result = publish(
        removal_only_env, evidence, execute=True
    )

    assert result["published"]
    assert result["added"] == 0
    assert result["removed"] == 1
    assert result["unchanged"] == 9
    assert not result["qualified_for_absence"]
    assert count(publisher.reference) == 9
    assert count(result["backup"]) == 10

    after = rows(publisher.reference)
    assert set(after) == set(before) - {"id-10"}
    for aid, row in before.items():
        if aid != "id-10":
            assert after[aid] == row

    proof = absence_rows(publisher.reference)
    assert len(proof) == 1
    assert proof[0][0] == result["publication_id"]
    assert proof[0][1] == "id-10"
    assert proof[0][2] == before["id-10"][0]
    assert proof[0][3] == before["id-10"][1]
    assert proof[0][4] == before["id-10"][2]
    assert proof[0][5] == ABSENCE_REASON
    assert proof[0][6] == evidence["finished_at"]
    assert proof[0][7] == evidence["evidence_id"]


def test_233b_removal_dry_run(removal_only_env):

    publisher, *_ = removal_only_env

    result = publish(
        removal_only_env, make_evidence(removal_only_env)
    )

    assert result["removed"] == 1
    assert result["published"] is False
    assert count(publisher.reference) == 10
    assert not publisher.backup_dir.exists()


def test_233c_added_and_removed(added_and_removed_env):

    publisher, *_ = added_and_removed_env
    evidence = make_evidence(added_and_removed_env)

    result = publish(
        added_and_removed_env, evidence, execute=True
    )

    assert result["published"]
    assert result["reference_count"] == 10
    assert result["added"] == 1
    assert result["removed"] == 1
    assert result["unchanged"] == 9
    assert count(publisher.reference) == 10
    assert "id-10" in rows(publisher.reference)
    assert "id-11" not in rows(publisher.reference)

    proof = absence_rows(publisher.reference)
    assert [row[1] for row in proof] == ["id-11"]


def test_233d_changed_asset_still_refused(env):

    """Modification incoherente d'un objet existant : refus
    conserve, meme en presence d'ajouts."""

    publisher, *_ = env
    evidence = make_evidence(env)

    with closing(sqlite3.connect(
        publisher.reference
    )) as db:

        raw = db.execute(
            "SELECT raw_json FROM assets WHERE amazon_id='id-5'"
        ).fetchone()[0]

        item = json.loads(raw)
        item["contentProperties"]["md5"] = "a" * 32

        with db:
            db.execute(
                "DELETE FROM assets WHERE amazon_id='id-5'"
            )
            db.execute("""
                INSERT INTO assets
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, InventoryManager.normalize(item))

    with pytest.raises(
        ProtocolError, match="Reference digest mismatch"
    ):
        publish(env, evidence, execute=True)

    # Nouvelle evidence sur la reference modifiee : la
    # modification d'objet existant est refusee.
    with pytest.raises(
        ProtocolError, match="Changed assets forbidden"
    ):
        publish(env, make_evidence(env), execute=True)


def test_233e_absence_persists_after_no_change(
    removal_only_env
):

    publisher, *_ = removal_only_env

    first = publish(
        removal_only_env,
        make_evidence(removal_only_env),
        execute=True,
    )

    assert first["removed"] == 1

    # Reference desormais identique au staging qualifie.
    second = publish(
        removal_only_env,
        make_evidence(removal_only_env),
        execute=True,
    )

    assert second["published"]
    assert second["added"] == 0
    assert second["removed"] == 0
    assert second["publication_id"] > first["publication_id"]

    proof = absence_rows(publisher.reference)
    assert [row[1] for row in proof] == ["id-10"]
    assert proof[0][0] == first["publication_id"]


def test_233f_removal_rollback(removal_only_env, monkeypatch):

    publisher, *_ = removal_only_env
    evidence = make_evidence(removal_only_env)

    import amazon_sync.qualified_publisher as module

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("Simulated failure")

    monkeypatch.setattr(module, "record_publication", fail)

    with pytest.raises(sqlite3.OperationalError):
        publish(
            removal_only_env, evidence, execute=True
        )

    assert count(publisher.reference) == 10
    assert "absence_evidence" not in tables(
        publisher.reference
    )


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
