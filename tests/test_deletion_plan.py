"""L8-01 — Qualification synthetique du plan de suppression BOTH.

Fixtures 100 % temporaires et synthetiques ; aucune base ni photo
reelle, aucun appel Amazon, aucune suppression, aucune ecriture
dans les bases operationnelles.
"""

import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

import deletion_plan as dp

from refresh_heritage_console import ConsoleFailure
from test_plan_sync_console import (
    add_remote,
    build_env,
    db_hashes,
    insert_proof,
    observe_remote,
    publish_remote,
    seed_proof,
    stale_iso,
)

from amazon_sync.heritage_store import HeritageStore
from amazon_sync.inventory_qualification import fingerprint


COPIES = {
    "a.jpg": b"photo a",
    "a2.jpg": b"photo a",
    "b.jpg": b"photo b",
}


def make_env(tmp_path, monkeypatch, files=None, remote=("a.jpg",),
             proof=True):
    env = build_env(tmp_path, monkeypatch, files=files)
    for index, filename in enumerate(remote, 1):
        add_remote(env, f"amazon-{index}", filename)
        observe_remote(env, f"amazon-{index}", filename)
    if remote:
        publish_remote(env)
    if proof:
        seed_proof(env)
    return env


def content_id(env, filename):
    with closing(sqlite3.connect(env["heritage"])) as db:
        row = db.execute(
            "SELECT content_id FROM contents WHERE lower(md5) = ?",
            (env["md5"][filename].lower(),),
        ).fetchone()
    assert row is not None
    return row[0]


def payload_of(plan):
    return {
        key: value
        for key, value in plan.items()
        if key not in ("plan_digest", "plan_id")
    }


def test_plan_both_copies_digest_and_relative_paths(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    add_remote(env, "amazon-2", "a.jpg")
    observe_remote(env, "amazon-2", "a.jpg")
    publish_remote(env)
    insert_proof(env)
    selection = [
        content_id(env, "a.jpg"),
        content_id(env, "b.jpg"),
    ]
    plan = dp.build_deletion_plan(env["data"], env["config"],
                                  selection)
    assert plan["contract_version"] == dp.VERSION
    assert plan["operation"] == dp.OPERATION
    assert plan["scope"] == dp.SCOPE_BOTH
    assert [
        entry["content_id"] for entry in plan["entries"]
    ] == sorted(selection)
    entry_a = next(
        entry for entry in plan["entries"]
        if entry["content_id"] == content_id(env, "a.jpg")
    )
    assert entry_a["local_copies"] == [
        "Photos totales/a.jpg", "Photos totales/a2.jpg",
    ]
    assert entry_a["amazon_ids"] == ["amazon-1", "amazon-2"]
    assert entry_a["md5"] == env["md5"]["a.jpg"].lower()
    assert entry_a["desired_state"] == "KEEP"
    entry_b = next(
        entry for entry in plan["entries"]
        if entry["content_id"] == content_id(env, "b.jpg")
    )
    assert entry_b["local_copies"] == ["Photos totales/b.jpg"]
    assert entry_b["amazon_ids"] == []
    assert entry_b["scope"] == dp.SCOPE_BOTH
    assert entry_b["desired_state"] == "KEEP"
    # Aucun chemin absolu ni racine operationnelle dans le plan.
    rendered = json.dumps(plan)
    assert str(env["root"]) not in rendered
    assert str(env["photos"]) not in rendered
    for entry in plan["entries"]:
        for copy in entry["local_copies"]:
            assert copy.startswith("Photos totales/")
    # Digest canonique stable sur le payload hors champs derives.
    assert fingerprint(payload_of(plan)) == plan["plan_digest"]
    assert plan["plan_id"].startswith(
        "{}-{}-{}".format(
            plan["generations"]["local_scan_id"],
            plan["generations"]["amazon_publication_id"],
            plan["plan_digest"][:16],
        )
    )
    # Selection d'un ordre different : plan strictement identique.
    rebuilt = dp.build_deletion_plan(
        env["data"], env["config"], list(reversed(selection)),
    )
    assert rebuilt == plan


def test_revalidation_stable_then_generation_change(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    assert dp.revalidate_deletion_plan(
        env["data"], env["config"], plan,
    ) == plan
    # Nouvelle generation distante + preuve coherente : le plan
    # n'est plus le meme, la revalidation refuse.
    publish_remote(env)
    insert_proof(env)
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.revalidate_deletion_plan(env["data"], env["config"], plan)
    assert excinfo.value.code == dp.PLAN_STALE


def test_revalidation_refuses_desired_state_change(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    cid = content_id(env, "a.jpg")
    plan = dp.build_deletion_plan(env["data"], env["config"], [cid])
    assert dp.revalidate_deletion_plan(
        env["data"], env["config"], plan,
    ) == plan
    # Changement d'etat patrimonial apres apercu : le payload et
    # le digest changent, la revalidation refuse.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE contents SET desired_state = 'DELETE' "
            "WHERE content_id = ?",
            (cid,),
        )
        db.commit()
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.revalidate_deletion_plan(env["data"], env["config"], plan)
    assert excinfo.value.code == dp.PLAN_STALE


@pytest.mark.parametrize("malformed", [
    {},
    {"entries": "a.jpg"},
    {"entries": []},
    {"entries": ["a.jpg"]},
    {"entries": [42]},
    {"entries": [{"md5": "a" * 32, "size": 1}]},
    {"entries": [{"content_id": None}]},
    {"entries": [{"content_id": "1"}]},
    {"entries": [{"content_id": 0}]},
    {"entries": [{"content_id": True}]},
])
def test_revalidation_refuses_malformed_plan(
    tmp_path, monkeypatch, malformed
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.revalidate_deletion_plan(
            env["data"], env["config"], malformed,
        )
    assert excinfo.value.code == dp.PLAN_STALE


def test_revalidation_refuses_tampered_plan(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    tampered = json.loads(json.dumps(plan))
    tampered["plan_digest"] = "0" * 64
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.revalidate_deletion_plan(
            env["data"], env["config"], tampered,
        )
    assert excinfo.value.code == dp.PLAN_STALE
    tampered = json.loads(json.dumps(plan))
    tampered["entries"][0]["md5"] = "f" * 32
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.revalidate_deletion_plan(
            env["data"], env["config"], tampered,
        )
    assert excinfo.value.code == dp.PLAN_STALE
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.revalidate_deletion_plan(env["data"], env["config"], {})
    assert excinfo.value.code == dp.PLAN_STALE


@pytest.mark.parametrize("selection", [
    [],
    [1, 1],
    [0],
    [-3],
    [True],
    ["1"],
    [1.0],
    list(range(1, 102)),
])
def test_invalid_selection(tmp_path, monkeypatch, selection):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.build_deletion_plan(env["data"], env["config"], selection)
    assert excinfo.value.code == dp.SELECTION_INVALID


def test_unknown_content_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.build_deletion_plan(env["data"], env["config"], [9999])
    assert excinfo.value.code == dp.CONTENT_REFUSED


def test_unobserved_content_refused(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, files=COPIES)
    unseen = hashlib.md5(b"unseen").hexdigest()
    with HeritageStore(env["heritage"]) as store:
        store.observe(
            unseen, 6, "LOCAL",
            str(env["photos"] / "unseen.jpg"), "unseen.jpg", None,
        )
    add_remote(env, "amazon-1", "a.jpg")
    observe_remote(env, "amazon-1", "a.jpg")
    publish_remote(env)
    seed_proof(env)
    with closing(sqlite3.connect(env["heritage"])) as db:
        row = db.execute(
            "SELECT content_id FROM contents WHERE md5 = ?",
            (unseen,),
        ).fetchone()
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.build_deletion_plan(env["data"], env["config"], [row[0]])
    assert excinfo.value.code == dp.CONTENT_REFUSED


def test_unknown_location_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "INSERT INTO locations (content_id, backend, locator, "
            "observed_state, first_seen, last_seen) "
            "VALUES (?, 'LOCAL', ?, 'UNKNOWN', 'x', 'x')",
            (content_id(env, "a.jpg"),
             str(env["photos"] / "ghost.jpg")),
        )
        db.commit()
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.build_deletion_plan(
            env["data"], env["config"], [content_id(env, "a.jpg")],
        )
    assert excinfo.value.code == dp.CONTENT_REFUSED


def test_unbacked_present_location_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "INSERT INTO locations (content_id, backend, locator, "
            "observed_state, first_seen, last_seen) "
            "VALUES (?, 'LOCAL', ?, 'PRESENT', 'x', 'x')",
            (content_id(env, "a.jpg"),
             str(env["photos"] / "ghost.jpg")),
        )
        db.commit()
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.build_deletion_plan(
            env["data"], env["config"], [content_id(env, "a.jpg")],
        )
    assert excinfo.value.code == dp.CONTENT_REFUSED


def test_stale_local_scan_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(
            "UPDATE scan_history SET finished_at = ?",
            (stale_iso(),),
        )
        db.commit()
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.build_deletion_plan(
            env["data"], env["config"], [content_id(env, "a.jpg")],
        )
    assert excinfo.value.code == "HERITAGE_SOURCE_STALE"


def test_unqualified_scan_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(
            "UPDATE scan_history SET qualified_for_absence = 1"
        )
        db.commit()
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.build_deletion_plan(
            env["data"], env["config"], [content_id(env, "a.jpg")],
        )
    assert excinfo.value.code == "HERITAGE_SOURCE_INCONSISTENT"


def test_unpublished_remote_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES,
                   remote=(), proof=False)
    with pytest.raises(ConsoleFailure) as excinfo:
        dp.build_deletion_plan(
            env["data"], env["config"], [content_id(env, "a.jpg")],
        )
    assert excinfo.value.code == "HERITAGE_SOURCE_INCONSISTENT"


def test_databases_untouched(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    before = db_hashes(env)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    dp.revalidate_deletion_plan(env["data"], env["config"], plan)
    assert db_hashes(env) == before


def test_corrupt_database_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    (env["data"] / "amazon.db").write_bytes(b"not a database")
    with pytest.raises(ConsoleFailure):
        dp.build_deletion_plan(
            env["data"], env["config"], [content_id(env, "a.jpg")],
        )
