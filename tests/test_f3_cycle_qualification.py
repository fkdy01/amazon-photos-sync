"""F3 — C05 : scenario offline complet du cycle global qualification.

Traverse reellement l'orchestrateur UPLOAD_SYNC (televersement
qualifie avec publication INCREMENTAL), l'orchestrateur patrimoine
refresh_heritage_console (reconciliation finale) et plan_sync
(plan final qualifie), sur des bases 100 % temporaires avec reseau
Amazon simule par client facture. Demontre : premier cycle avec
upload, reconciliation finale, plan final qualifie sans transfert
residuel, deuxieme cycle sans transfert, absence de collecte
exhaustive redondante en nominal et aucune suppression.
"""

import hashlib
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

import plan_sync_console as psconsole
import refresh_heritage_console as rhc

from test_upload_sync_console import (
    build_upload_env,
    install_client,
    make_request,
    plan_uploads,
    run_sync,
)

CYCLE = "cycle-f3-c05"


def _publications(env):
    with closing(sqlite3.connect(env["amazon"])) as db:
        return [
            dict(zip(("publication_id", "kind", "new_count"), row))
            for row in db.execute(
                "SELECT publication_id, kind, new_count"
                " FROM publication_history ORDER BY publication_id"
            )
        ]


def _photos_hash(env):
    return {
        path.name: hashlib.md5(path.read_bytes()).hexdigest()
        for path in sorted(env["photos"].iterdir())
    }


def _count(env, base, table, colonne=None):
    with closing(sqlite3.connect(env[base])) as db:
        colonne = colonne or "*"
        return db.execute(
            f"SELECT COUNT({colonne}) FROM {table}"
        ).fetchone()[0]


def _event_types(env):
    with closing(sqlite3.connect(env["heritage"])) as db:
        return sorted(
            row[0] for row in db.execute(
                "SELECT DISTINCT event_type FROM events"
            )
        )


def _assert_aucun_transfert(env, report):
    assert report["status"] == "OK"
    assert "UPLOAD" not in report["actions"]
    assert "DOWNLOAD" not in report["actions"]
    assert report["plan_id"] and report["plan_digest"]
    _, transferts = plan_uploads(env)
    assert transferts == []


def test_f3_c05_cycle_complet_upload_reconciliation_sans_residu(
    tmp_path, monkeypatch
):
    photos_avant = None
    env, plan_initial = build_upload_env(tmp_path, monkeypatch)
    assert plan_initial["actions"]["UPLOAD"] == 2
    state = install_client(monkeypatch, env)
    photos_avant = _photos_hash(env)

    full = _publications(env)[0]
    assert full["kind"] == "FULL"

    # 1. Premier cycle avec upload : televersement qualifie,
    # publication INCREMENTAL des presences verifiees.
    request = make_request(env, inventaire_qualifie={
        "publication_id": full["publication_id"],
        "cycle_id": CYCLE,
    })
    report, _ = run_sync(env, request)
    assert report["status"] == "OK"
    assert report["uploaded_count"] == 2
    assert len(state["client"].posts) == 2

    publications = _publications(env)
    assert [row["kind"] for row in publications] == [
        "FULL", "INCREMENTAL"
    ]
    assert publications[1]["new_count"] == 3
    posts_apres_cycle1 = list(state["client"].posts)
    instances_apres_cycle1 = state["instances"]

    # 2. Reconciliation finale via l'orchestrateur patrimoine,
    # hors reseau : ancrage sur la collecte FULL, chaine continue.
    evenements = []
    previous_umask = os.umask(0o022)
    try:
        refresh_report = rhc.refresh(
            env["data"], env["config"],
            lambda phase, status, **compteurs: evenements.append(
                (phase, status)
            ),
        )
    finally:
        os.umask(previous_umask)
    assert refresh_report["status"] == "OK"
    assert refresh_report["published"] is True
    assert refresh_report["outcome"] == "PUBLISHED"
    assert refresh_report["contents_after"] == 3
    assert refresh_report["amazon_publication_id"] == (
        full["publication_id"]
    )
    phases = [phase for phase, status in evenements
              if status == "ok"]
    assert phases == ["qualification", "backup", "observation",
                      "publication"]

    # 3. Plan final qualifie, sans aucun transfert residuel.
    plan_final = psconsole.plan_sync(
        env["data"], env["config"], lambda *args, **kwargs: None
    )
    _assert_aucun_transfert(env, plan_final)

    # 4. Deuxieme cycle : toujours sans transfert, sans re-invoquer
    # le client et sans collecte exhaustive redondante.
    plan_cycle2 = psconsole.plan_sync(
        env["data"], env["config"], lambda *args, **kwargs: None
    )
    _assert_aucun_transfert(env, plan_cycle2)
    assert state["client"].posts == posts_apres_cycle1
    assert state["instances"] == instances_apres_cycle1
    assert [row["kind"] for row in _publications(env)] == [
        "FULL", "INCREMENTAL"
    ]

    # 5. Aucune suppression : inventaires, preuves et photos intacts.
    assert _count(env, "local", "assets") == 3
    assert _count(env, "amazon", "assets") == 3
    assert _photos_hash(env) == photos_avant
    assert _count(env, "heritage", "contents") == 3
    assert _count(env, "heritage", "deletion_requests") == 0
    assert not any(
        "DELET" in event for event in _event_types(env)
    )
