"""F3 : qualification d'integration UPLOAD_SYNC puis REMOTE_REFRESH.

Le cycle global reel : televersement qualifie avec publication
INCREMENTAL des presences verifiees, puis collecte exhaustive
REMOTE_REFRESH sur la meme base amazon.db, qualification par
inspect_snapshot et ancrage de la qualification distante sur la
derniere collecte FULL. Fixtures 100 % temporaires et
synthetiques ; aucun appel Amazon, aucun transfert ni suppression
reel.
"""

import json
import os
import sqlite3
import sys
from contextlib import ExitStack, closing
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

import refresh_remote_inventory as engine
import refresh_remote_inventory_console as remote_console

from amazon_sync.inventory_manager import InventoryManager
from refresh_heritage_console import _qualify_remote

from test_upload_sync_console import (
    PAYLOAD_A,
    PAYLOAD_C,
    FakeUploadClient,
    build_upload_env,
    install_client,
    make_request,
    remote_item,
    run_sync,
)

CYCLE = "cycle-f3-integration"


def _publications(env):
    with closing(sqlite3.connect(env["amazon"])) as db:
        return [
            dict(zip(("publication_id", "kind", "new_count"), row))
            for row in db.execute(
                "SELECT publication_id, kind, new_count"
                " FROM publication_history ORDER BY publication_id"
            )
        ]


def _last_publication(env):
    return _publications(env)[-1]


def _reparer_legacy(env):
    """Remet la ligne legacy du contenu deja present au niveau du
    contrat d'inspection (noeud complet et colonnes reelles)."""
    noeud = remote_item(env, "amazon-1", "b.jpg")
    normalise = InventoryManager.normalize(noeud)
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "UPDATE assets SET filename = ?, md5 = ?, size = ?,"
            " mime_type = ?, created_date = ?, modified_date = ?,"
            " capture_date = ?, raw_json = ?, indexed_at = ?"
            " WHERE amazon_id = ?",
            (*normalise[1:9], normalise[9], "amazon-1"),
        )
        db.commit()


def _ajouter_scan_state(env, count):
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS scan_state (
                id INTEGER PRIMARY KEY,
                next_offset INTEGER,
                expected_count INTEGER,
                started_at TEXT,
                updated_at TEXT,
                completed INTEGER
            )
        """)
        db.execute(
            "INSERT OR REPLACE INTO scan_state"
            " VALUES (1, ?, ?, NULL, NULL, 1)",
            (count, count),
        )
        db.commit()


def _lancer_refresh(monkeypatch, env, client, capsys):
    monkeypatch.setattr(engine, "DATA", env["data"])
    monkeypatch.setattr(
        engine, "BrowserAmazonClient",
        lambda headless=False: client,
    )
    previous = os.umask(0o022)
    try:
        code = remote_console.main([])
    finally:
        os.umask(previous)
    report = json.loads(capsys.readouterr().out)
    return code, report


def _noeuds_reference(env, exclure=None):
    """Noeuds distants synthetiques reconstruits depuis la reference
    publiee : le client FACTICE reflète exactement l'inventaire
    qualifie, quel que soit l'ordre reel des televersements."""
    with closing(sqlite3.connect(env["amazon"])) as db:
        if exclure is None:
            return [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT raw_json FROM assets ORDER BY amazon_id"
                )
            ]
        return [
            json.loads(row[0])
            for row in db.execute(
                "SELECT raw_json FROM assets"
                " WHERE filename != ? ORDER BY amazon_id",
                (exclure,),
            )
        ]


def _preparer_apres_upload(tmp_path, monkeypatch):
    """Environnement upload synchrone avec publication INCREMENTAL
    des presences verifiees, puis reference inspectable."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    install_client(monkeypatch, env)
    full = _last_publication(env)
    assert full["kind"] == "FULL"

    request = make_request(env, inventaire_qualifie={
        "publication_id": full["publication_id"],
        "cycle_id": CYCLE,
    })
    report, _ = run_sync(env, request)
    assert report["status"] == "OK"
    assert report["uploaded_count"] == 2

    incremental = _last_publication(env)
    assert incremental["kind"] == "INCREMENTAL"
    assert incremental["new_count"] == 3

    # La reference ne devient entierement inspectable qu'apres
    # reparation de la ligne legacy et pose du checkpoint.
    _reparer_legacy(env)
    _ajouter_scan_state(env, 3)
    return env


# ------------------------------------------------------------------
# 1. Parcours nominal : INCREMENTAL des televersements puis collecte
#    exhaustive FULL sans changement ; la qualification distante
#    s'ancre sur la publication FULL du refresh.
# ------------------------------------------------------------------

def test_f3_integration_upload_puis_remote_refresh(
    tmp_path, monkeypatch, capsys
):
    env = _preparer_apres_upload(tmp_path, monkeypatch)

    client = FakeUploadClient(_noeuds_reference(env))
    code, refresh_report = _lancer_refresh(
        monkeypatch, env, client, capsys
    )
    assert code == 0
    assert refresh_report["status"] == "OK"
    assert refresh_report["outcome"] == "NO_CHANGE"
    assert refresh_report["published"] is True
    assert refresh_report["qualified"] is True
    assert refresh_report["reference_count"] == 3
    assert refresh_report["error_code"] is None

    # La chaine de publications reste coherente : FULL initiale,
    # INCREMENTAL des televersements, FULL du refresh.
    kinds = [row["kind"] for row in _publications(env)]
    assert kinds == ["FULL", "INCREMENTAL", "FULL"]

    # Qualification distante : ancre = publication FULL du refresh,
    # chaine de comptage intacte jusqu'au comptage courant.
    with ExitStack() as stack:
        qualifie = _qualify_remote(stack, env["data"])
    assert qualifie["publication_id"] == (
        refresh_report["publication_id"]
    )
    assert qualifie["count"] == 3


# ------------------------------------------------------------------
# 2. Disparition qualifiee apres televersements : la collecte FULL
#    retire la ligne, la preuve d'absence persiste, la qualification
#    distante s'ancre sur cette FULL.
# ------------------------------------------------------------------

def test_f3_integration_disparition_qualifiee_apres_upload(
    tmp_path, monkeypatch, capsys
):
    env = _preparer_apres_upload(tmp_path, monkeypatch)

    client = FakeUploadClient(_noeuds_reference(env, exclure="a.jpg"))
    with closing(sqlite3.connect(env["amazon"])) as db:
        disparu = db.execute(
            "SELECT amazon_id FROM assets WHERE filename='a.jpg'"
        ).fetchone()[0]
    code, refresh_report = _lancer_refresh(
        monkeypatch, env, client, capsys
    )
    assert code == 0
    assert refresh_report["status"] == "OK"
    assert refresh_report["outcome"] == "PUBLISHED"
    assert refresh_report["published"] is True
    assert refresh_report["reference_count"] == 3
    assert refresh_report["observed_count"] == 2
    assert refresh_report["added"] == 0
    assert refresh_report["removed"] == 1

    with closing(sqlite3.connect(env["amazon"])) as db:
        preuve = db.execute(
            "SELECT publication_id, amazon_id, reason"
            " FROM absence_evidence"
        ).fetchall()
        present = db.execute(
            "SELECT 1 FROM assets WHERE amazon_id=?", (disparu,)
        ).fetchone()

    assert present is None
    assert len(preuve) == 1
    assert preuve[0][0] == refresh_report["publication_id"]
    assert preuve[0][1] == disparu
    assert preuve[0][2] == "DISAPPEARED_FROM_QUALIFIED_INVENTORY"

    with ExitStack() as stack:
        qualifie = _qualify_remote(stack, env["data"])
    assert qualifie["publication_id"] == (
        refresh_report["publication_id"]
    )
    assert qualifie["count"] == 2
