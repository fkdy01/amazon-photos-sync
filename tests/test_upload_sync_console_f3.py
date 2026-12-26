"""F3 : reutilisation de l'inventaire qualifie par UPLOAD_SYNC.

Fixtures 100 % temporaires et synthetiques ; aucune base ni photo
reelle, aucun appel Amazon, aucun televersement reel. Couvre la
reutilisation de l'inventaire Amazon complet qualifie issue de
REMOTE_REFRESH (collecte sotee), la publication INCREMENTAL des
presences distantes verifiees, le refus d'une reference divergente,
l'absence de publication en cas de suspension et l'invariance de
l'execution autonome historique.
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

import upload_sync_console as usc

from amazon_sync.exceptions import (
    TransientError,
    UploadUncertainError,
)
from refresh_heritage_console import ConsoleFailure

from test_plan_sync_console import db_hashes
from amazon_sync.inventory_manager import InventoryManager
from test_upload_sync_console import (
    PAYLOAD_A,
    PAYLOAD_C,
    FakeUploadClient,
    build_upload_env,
    install_client,
    make_request,
    read_log,
    remote_item,
    run_sync,
)


CYCLE = "cycle-f3-001"


def publications(env):
    with closing(sqlite3.connect(env["amazon"])) as db:
        return [
            dict(zip(
                ("publication_id", "kind", "new_count",
                 "qualified_for_absence", "report_json"),
                row,
            ))
            for row in db.execute(
                "SELECT publication_id, kind, new_count,"
                " qualified_for_absence, report_json"
                " FROM publication_history"
                " ORDER BY publication_id"
            )
        ]


def latest_publication(env):
    return publications(env)[-1]


def assets(env):
    with closing(sqlite3.connect(env["amazon"])) as db:
        return list(db.execute(
            "SELECT amazon_id, filename, md5, size, mime_type,"
            " raw_json"
            " FROM assets ORDER BY amazon_id"
        ))


def asset_count(env):
    with closing(sqlite3.connect(env["amazon"])) as db:
        return db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]


def qualifie(env, cycle_id=CYCLE):
    return {
        "publication_id": latest_publication(env)["publication_id"],
        "cycle_id": cycle_id,
    }


class ClientInterrupt(FakeUploadClient):
    """Premier televersement reel, puis incident transitoire :
    presence verifiee puis suspension du lot."""

    def upload(self, path, **kwargs):
        if len(self.posts) >= 1:
            raise TransientError("Interruption pendant le lot")
        return super().upload(path, **kwargs)


def install_interrupt_client(monkeypatch, env):
    state = {"instances": 0, "client": None}
    items = [remote_item(env, "amazon-1", "b.jpg")]

    def factory(headless=True):
        state["instances"] += 1
        client = ClientInterrupt(items)
        state["client"] = client
        return client

    monkeypatch.setattr(usc, "BrowserUploadClient", factory)
    monkeypatch.setattr(usc, "UPLOAD_PAUSE_SECONDS", 0)
    return state


# ------------------------------------------------------------------
# 1. Parcours nominal F3 : collecte sotee et publication INCREMENTAL.
# ------------------------------------------------------------------

def test_f3_001_reuse_inventaire_et_publication_incrementale(
    tmp_path, monkeypatch
):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    full = latest_publication(env)
    assert full["kind"] == "FULL"

    request = make_request(env, inventaire_qualifie=qualifie(env))
    report, _ = run_sync(env, request)

    assert report["status"] == "OK"
    assert report["uploaded_count"] == 2

    # Une seule actualisation Amazon exhaustive qualifie suffise :
    # la collecte FullInventoryManager (limit=200) est sotee ; seuls
    # les controles de propagation existants (limit=20) restent.
    limits = state["client"].search_limits
    assert limits
    assert 200 not in limits
    assert all(limit == 20 for limit in limits)

    # Presences verifiees publiees avec identite MD5 + taille et
    # lignes reelles du noeud verifie ; le contenu deja present
    # n'est pas retrace.
    lignes = {row[1]: row for row in assets(env)}
    assert set(lignes) == {"a.jpg", "b.jpg", "c.jpg"}
    assert lignes["a.jpg"][2] == hashlib.md5(PAYLOAD_A).hexdigest()
    assert lignes["a.jpg"][3] == len(PAYLOAD_A)
    assert lignes["c.jpg"][2] == hashlib.md5(PAYLOAD_C).hexdigest()
    assert lignes["c.jpg"][3] == len(PAYLOAD_C)
    assert lignes["a.jpg"][4] == "image/jpeg"
    # raw_json metier : noeud complet, conforme au contrat
    # d'inspection des snapshots (identifiant et proprietaire).
    for nom in ("a.jpg", "c.jpg"):
        row = lignes[nom]
        noeud = json.loads(row[5])
        assert noeud["id"] == row[0]
        assert isinstance(noeud["ownerId"], str) and noeud["ownerId"]
        cp = noeud["contentProperties"]
        assert cp["md5"] == row[2] and cp["size"] == row[3]
        normalise = InventoryManager.normalize(noeud)
        assert (
            normalise[0], normalise[1], normalise[2], normalise[3],
            normalise[4],
        ) == (row[0], row[1], row[2], row[3], row[4])
    assert lignes["b.jpg"][5] is None

    # Publication INCREMENTAL : aucune preuve d'absence, comptage
    # cohérent avec la qualification distante, reference au cycle.
    latest = latest_publication(env)
    assert latest["kind"] == "INCREMENTAL"
    assert latest["qualified_for_absence"] == 0
    assert latest["new_count"] == asset_count(env)
    rapport = json.loads(latest["report_json"])
    assert rapport["source"] == "UPLOAD_SYNC"
    assert rapport["cycle_id"] == CYCLE
    assert rapport["reused_publication_id"] == full["publication_id"]
    assert rapport["verified_count"] == 2

    # La derniere collecte exhaustive FULL est preservee.
    fulls = [
        row for row in publications(env) if row["kind"] == "FULL"
    ]
    assert len(fulls) == 1
    assert fulls[0]["new_count"] == full["new_count"]

    # Tracabilite durable de la publication.
    assert any(
        entry["event"] == "incremental_publication"
        and entry["status"] == "ok"
        and entry["verified_count"] == 2
        for entry in read_log(env)
    )
    entries = read_log(env)
    assert entries[-1]["event"] == "run_end"
    assert entries[-1]["reason"] is None


# ------------------------------------------------------------------
# 2. Reference d'inventaire divergente : refus, aucune execution.
# ------------------------------------------------------------------

def test_f3_002_publication_divergente_refusee(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    divergente = qualifie(env)
    divergente["publication_id"] += 99
    request = make_request(env, inventaire_qualifie=divergente)
    with pytest.raises(ConsoleFailure) as excinfo:
        run_sync(env, request)
    assert excinfo.value.code == usc.PLAN_REFUSED
    assert state["instances"] == 0
    assert [row["kind"] for row in publications(env)] == ["FULL"]
    assert asset_count(env) == 1


# ------------------------------------------------------------------
# 3. Champ de requete invalide : refus strict.
# ------------------------------------------------------------------

@pytest.mark.parametrize("champ", [
    {"publication_id": "1", "cycle_id": CYCLE},
    {"publication_id": 0, "cycle_id": CYCLE},
    {"publication_id": True, "cycle_id": CYCLE},
    {"publication_id": 1, "cycle_id": ""},
    {"publication_id": 1, "cycle_id": "x" * 65},
    {"publication_id": 1, "cycle_id": "cycle/1"},
    {"publication_id": 1},
    {"cycle_id": CYCLE},
    {"publication_id": 1, "cycle_id": CYCLE, "extra": 1},
])
def test_f3_003_champ_invalide_refuse(tmp_path, monkeypatch, champ):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    request = make_request(env, inventaire_qualifie=champ)
    with pytest.raises(ConsoleFailure) as excinfo:
        run_sync(env, request)
    assert excinfo.value.code == usc.REQUEST_INVALID


# ------------------------------------------------------------------
# 4. Upload incertain : aucune presence etablie, aucune publication.
# ------------------------------------------------------------------

def test_f3_004_incertain_aucune_publication(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    install_client(
        monkeypatch, env,
        upload_error=UploadUncertainError("Resultat incertain"),
    )
    request = make_request(
        env, "unit",
        content={
            "md5": hashlib.md5(PAYLOAD_A).hexdigest(),
            "size": len(PAYLOAD_A),
        },
        inventaire_qualifie=qualifie(env),
    )
    report, _ = run_sync(env, request)
    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["uncertain_count"] == 1
    # Un upload incertain n'est jamais une presence etablie.
    assert [row["kind"] for row in publications(env)] == ["FULL"]
    assert not any(
        entry["event"] == "incremental_publication"
        for entry in read_log(env)
    )


# ------------------------------------------------------------------
# 5. Execution autonome historique : strictement inchangee.
# ------------------------------------------------------------------

def test_f3_005_execution_autonome_inchangee(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    hashes_before = db_hashes(env)
    request = make_request(env)
    report, _ = run_sync(env, request)
    assert report["status"] == "OK"
    assert report["uploaded_count"] == 2
    # Collecte exhaustive temporaire conservee (limit=200).
    assert 200 in state["client"].search_limits
    # Aucune ecriture dans amazon.db ni aucune publication.
    assert db_hashes(env) == hashes_before
    assert [row["kind"] for row in publications(env)] == ["FULL"]
    assert not any(
        entry["event"] == "incremental_publication"
        for entry in read_log(env)
    )


# ------------------------------------------------------------------
# 6. Suspension apres presence verifiee : aucune publication.
# ------------------------------------------------------------------

def test_f3_006_suspension_apres_presence_verifiee(
    tmp_path, monkeypatch
):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_interrupt_client(monkeypatch, env)
    request = make_request(env, inventaire_qualifie=qualifie(env))
    report, _ = run_sync(env, request)
    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["uploaded_count"] == 1
    assert report["uncertain_count"] == 1
    entries = read_log(env)
    assert entries[-1]["event"] == "run_end"
    assert entries[-1]["reason"] == "upload_uncertain"
    # Run suspendu : aucune publication, meme avec une presence
    # verifiee ; la prochaine collecte exhaustive FULL la
    # recoverera normalement.
    assert [row["kind"] for row in publications(env)] == ["FULL"]
    assert asset_count(env) == 1
    assert not any(
        entry["event"] == "incremental_publication"
        for entry in entries
    )


# ------------------------------------------------------------------
# 7. Inventaire inspectable : la publication INCREMENTAL conserve un
# snapshot conforme au contrat d'inspection (apres reparation de la
# ligne legacy du contenu deja present).
# ------------------------------------------------------------------

def test_f3_007_inventaire_inspectable_apres_incremental(
    tmp_path, monkeypatch
):
    from amazon_sync.inventory_qualification import inspect_snapshot

    env, _ = build_upload_env(tmp_path, monkeypatch)
    install_client(monkeypatch, env)
    # Reparation de la ligne legacy (colonne deja presentee) :
    # noeud complet et colonnes reelles, comme une collecte
    # exhaustive FULL l'aurait produit.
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

    request = make_request(env, inventaire_qualifie=qualifie(env))
    report, _ = run_sync(env, request)
    assert report["status"] == "OK"

    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute("BEGIN")
        try:
            snapshot = inspect_snapshot(db)
        finally:
            db.execute("ROLLBACK")
    assert snapshot["assets"] == 3
