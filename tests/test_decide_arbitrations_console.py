"""Tests synthetiques L6-05-P02-M03 : console d'enregistrement des
arbitrages (decide_arbitrations_console).

Environnement 100 % synthetique hors base operationnelle, en reutili-
sant les establishements de test_heritage_absence (P02-M01/M02).
Aucun appel Amazon, aucune base metier reelle, aucun transfert,
aucune suppression physique, aucune restauration.
"""

import io
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

import decide_arbitrations_console as dconsole
import test_heritage_absence as m02

from amazon_sync import heritage_absence
from amazon_sync.download_manager import execution_lock


TERMINAL_FIELDS = {
    "version", "operation", "status", "outcome", "replayed",
    "idempotency_key", "request_fingerprint", "recorded",
    "arbitration_ids", "finished_at", "backup_verified",
    "error_code",
}

CLOSED_ERROR_CODES = {
    "ENGINE_BUSY",
    "ENGINE_PRECONDITION_FAILED",
    "HERITAGE_SOURCE_STALE",
    "ARBITRATION_REQUEST_INVALID",
    "ARBITRATION_CONFIRMATION_REQUIRED",
    "ARBITRATION_STATE_CONFLICT",
    "ARBITRATION_SITUATION_FORBIDDEN",
    "IDEMPOTENCY_CONFLICT",
    "HERITAGE_BACKUP_FAILED",
    "HERITAGE_INCONSISTENT",
    "ENGINE_RESULT_UNKNOWN",
}

SEED = ("c1.jpg", "c2.jpg", "c8.jpg")


def situation_key_of(row):
    return row["situation_key"]


def setup_env(tmp_path, monkeypatch, capsys, removed_local=(),
              removed_remote=()):
    env = m02.build_env(tmp_path, monkeypatch, seed_files=SEED)
    m02.prepare(env, remote=SEED)
    m02.publish_env(env, capsys)
    if removed_local:
        m02.remove_local_content(env, removed_local)
        m02.publish_env(env, capsys)
    if removed_remote:
        m02.remove_remote_content(env, removed_remote)
        m02.publish_env(env, capsys)
    monkeypatch.setattr(dconsole, "DATA", env["data"])
    return env


def run_decide(capsys, request=None, raw=None):
    payload = raw if raw is not None else json.dumps(request)
    previous = sys.stdin
    sys.stdin = io.StringIO(payload)
    try:
        code = dconsole.main([])
    finally:
        sys.stdin = previous
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0]), captured


def assert_terminal(report, code, status):
    assert set(report) == TERMINAL_FIELDS
    assert report["version"] == 1
    assert report["operation"] == "HERITAGE_ARBITRATION_DECISION"
    assert report["status"] == status
    assert (code == 0) == (status == "OK")
    if report["error_code"] is not None:
        assert report["error_code"] in CLOSED_ERROR_CODES
    assert len(json.dumps(report).encode()) <= 4096


def select(env, rows=None):
    rows = (
        m02.arbitration_rows(env) if rows is None else rows
    )
    return [
        {
            "arbitration_id": row["arbitration_id"],
            "situation_key": situation_key_of(row),
        }
        for row in rows
    ]


def request_for(env, decision, key="cle-test-0001", rows=None,
                confirm=False):
    request = {
        "idempotency_key": key,
        "decision": decision,
        "arbitrations": select(env, rows),
    }
    if decision == "REQUEST_DELETION":
        request["confirm_deletion"] = confirm
    return request


def pending_rows(env):
    return [
        row for row in m02.arbitration_rows(env)
        if row["status"] == "PENDING"
    ]


def idempotency_rows(env):
    with closing(sqlite3.connect(env["heritage"])) as db:
        if "arbitration_idempotency" not in {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }:
            return []
        db.row_factory = sqlite3.Row
        return db.execute(
            "SELECT * FROM arbitration_idempotency"
        ).fetchall()


def decided_events(env):
    return m02.events_of_type(env, "ARBITRATION_DECIDED")


def backups(env):
    folder = Path(env["data"]) / "backups"
    if not folder.exists():
        return []
    return sorted(
        path for path in folder.iterdir()
        if path.name.startswith("heritage-before-arbitration-")
    )


# ----------------------------------------------------------------------
# Decisions individuelles et groupees, trois decisions humaines.
# ----------------------------------------------------------------------

def test_400_single_restore_is_intention_only(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    expected_id = pending_rows(env)[0]["arbitration_id"]
    code, report, captured = run_decide(
        capsys, request_for(env, "RESTORE", key="cle-restore-0001")
    )
    assert code == 0
    assert_terminal(report, code, "OK")
    assert report["outcome"] == "RECORDED"
    assert report["replayed"] is False
    assert report["recorded"] == 1
    assert report["arbitration_ids"] == [expected_id]
    assert report["backup_verified"] is True
    row = m02.arbitration_rows(env)[0]
    assert row["status"] == "DECIDED"
    assert row["decision"] == "RESTORE"
    assert row["decided_by"] == dconsole.OPERATOR
    # La restauration n'est qu'une intention : aucun fichier recree,
    # aucun etat patrimonial modifie, aucune demande de suppression.
    assert not (env["photos"] / "c1.jpg").exists()
    assert m02.heritage_dump(env)["deletion_requests"] == []
    assert len(decided_events(env)) == 1
    for line in captured.err.splitlines():
        event = json.loads(line)
        assert event["phase"] in {
            "qualification", "backup", "recording"
        }
        assert event["status"] in {"started", "ok", "failed"}


def test_401_group_accept_gap_records_every_selection(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg", "c2.jpg"))
    rows = pending_rows(env)
    assert len(rows) == 2
    code, report, _ = run_decide(
        capsys,
        request_for(env, "ACCEPT_GAP", key="cle-gap-00000001", rows=rows),
    )
    assert code == 0
    assert_terminal(report, code, "OK")
    assert report["outcome"] == "RECORDED"
    assert report["recorded"] == 2
    assert report["arbitration_ids"] == sorted(
        row["arbitration_id"] for row in rows
    )
    decided = m02.arbitration_rows(env)
    assert all(
        row["status"] == "DECIDED" and row["decision"] == "ACCEPT_GAP"
        for row in decided
    )
    assert len(idempotency_rows(env)) == 1


def test_402_group_request_deletion_pending_review_only(
    tmp_path, monkeypatch, capsys
):
    # c1 absent cote local (Amazon conserve), c2 absent cote Amazon
    # (local conserve) : deux arbitrages unilateraux distincts.
    env = setup_env(
        tmp_path, monkeypatch, capsys,
        removed_local=("c1.jpg",), removed_remote=("c2.jpg",),
    )
    rows = pending_rows(env)
    assert len(rows) == 2
    situations = {row["situation"] for row in rows}
    assert situations == {"LOCAL_ABSENT", "AMAZON_ABSENT"}
    code, report, _ = run_decide(
        capsys,
        request_for(
            env, "REQUEST_DELETION", key="cle-suppr-00000001",
            rows=rows, confirm=True,
        ),
    )
    assert code == 0
    assert_terminal(report, code, "OK")
    assert report["recorded"] == 2
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        requests = db.execute(
            "SELECT * FROM deletion_requests ORDER BY request_id"
        ).fetchall()
    assert len(requests) == 2
    assert all(
        request["status"] == "PENDING_REVIEW"
        and request["requested_by"] == "HERITAGE_ARBITRATION"
        for request in requests
    )
    # Aucune operation physique : les copies restantes existent,
    # aucun inventaire source n'est touche.
    assert (env["photos"] / "c8.jpg").exists()
    assert (env["photos"] / "c2.jpg").exists()
    assert not (env["photos"] / "c1.jpg").exists()
    with closing(sqlite3.connect(env["amazon"])) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0] == 2


def test_403_bilateral_absence_refuses_any_human_decision(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    row = m02.arbitration_rows(env)[0]
    # Un BOTH_ABSENT ne peut pas etre decide par un humain ; on
    # synthetise ici un BOTH_ABSENT PENDING pour verifier le refus.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE arbitrations SET situation='BOTH_ABSENT',"
            " situation_key=? WHERE arbitration_id=?",
            ("b" * 64, row["arbitration_id"]),
        )
        db.commit()
    request = request_for(env, "ACCEPT_GAP", key="cle-bilat-00000001")
    request["arbitrations"][0]["situation_key"] = "b" * 64
    code, report, _ = run_decide(capsys, request)
    assert code == 1
    assert_terminal(report, code, "FAIL")
    assert report["error_code"] == "ARBITRATION_SITUATION_FORBIDDEN"
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"
    assert idempotency_rows(env) == []
    # La decision automatique ACCEPT_DISAPPEARANCE n'est pas une
    # decision humaine : refusee egalement.
    code, report, _ = run_decide(capsys, raw=json.dumps({
        "idempotency_key": "cle-auto-00000001",
        "decision": "ACCEPT_DISAPPEARANCE",
        "arbitrations": select(env),
    }))
    assert code == 1
    assert report["error_code"] == "ARBITRATION_REQUEST_INVALID"


# ----------------------------------------------------------------------
# Arbitrages perimes, inconnus, deja decides, situation_key erronee.
# ----------------------------------------------------------------------

def test_404_unknown_and_already_decided_refused(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg", "c2.jpg"))
    rows = pending_rows(env)
    # c2 deja decide hors console : refus, sans effet sur c1.
    m02.decide(env, rows[1]["arbitration_id"], "ACCEPT_GAP")
    code, report, _ = run_decide(
        capsys, request_for(env, "RESTORE", key="cle-dec-0000000001",
                            rows=rows)
    )
    assert code == 1
    assert report["error_code"] == "ARBITRATION_STATE_CONFLICT"
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"
    assert idempotency_rows(env) == []
    # Identifiant inconnu : refus, groupe entier annule.
    unknown = select(env)[0]
    unknown["arbitration_id"] = 9999
    code, report, _ = run_decide(
        capsys, request_for(env, "RESTORE", key="cle-inconnu-00000001",
                            rows=[unknown])
    )
    assert code == 1
    assert report["error_code"] == "ARBITRATION_STATE_CONFLICT"
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"


def test_405_changed_situation_key_refused(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    request = request_for(env, "RESTORE", key="cle-sitkey-000000001")
    request["arbitrations"][0]["situation_key"] = "f" * 64
    code, report, _ = run_decide(capsys, request)
    assert code == 1
    assert report["error_code"] == "ARBITRATION_STATE_CONFLICT"
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"
    assert idempotency_rows(env) == []


def test_406_obsolete_arbitration_refused(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    row = m02.arbitration_rows(env)[0]
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE arbitrations SET status='OBSOLETE'"
            " WHERE arbitration_id=?",
            (row["arbitration_id"],),
        )
        db.commit()
    code, report, _ = run_decide(
        capsys, request_for(env, "RESTORE", key="cle-obsolete-000001")
    )
    assert code == 1
    assert report["error_code"] == "ARBITRATION_STATE_CONFLICT"
    assert idempotency_rows(env) == []


# ----------------------------------------------------------------------
# Confirmation de suppression et entrees invalides.
# ----------------------------------------------------------------------

def test_407_deletion_confirmation_required(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    code, report, _ = run_decide(
        capsys, request_for(env, "REQUEST_DELETION",
                            key="cle-sans-conf-0001", confirm=False)
    )
    assert code == 1
    assert_terminal(report, code, "FAIL")
    assert report["error_code"] == \
        "ARBITRATION_CONFIRMATION_REQUIRED"
    code, report, _ = run_decide(capsys, raw=json.dumps({
        "idempotency_key": "cle-sans-champ-1",
        "decision": "REQUEST_DELETION",
        "arbitrations": select(env),
    }))
    assert code == 1
    assert report["error_code"] == \
        "ARBITRATION_CONFIRMATION_REQUIRED"
    # La confirmation refusée ne lie pas la cle d'idempotence.
    assert idempotency_rows(env) == []
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"
    # Et la meme cle reste disponible pour une requete valide.
    code, report, _ = run_decide(
        capsys, request_for(env, "ACCEPT_GAP",
                            key="cle-sans-conf-0001")
    )
    assert code == 0
    assert report["outcome"] == "RECORDED"


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(arbitrations=[]),
    lambda r: r.update(arbitrations=[
        {"arbitration_id": index, "situation_key": "a" * 64}
        for index in range(1, 102)
    ]),
    lambda r: r["arbitrations"].append(dict(r["arbitrations"][0])),
    lambda r: r["arbitrations"][0].update(arbitration_id=True),
    lambda r: r["arbitrations"][0].update(arbitration_id=0),
    lambda r: r["arbitrations"][0].update(arbitration_id="1"),
    lambda r: r["arbitrations"][0].update(situation_key="pas-une-cle"),
    lambda r: r["arbitrations"][0].update(extra=1),
    lambda r: r.update(decided_by="client"),
    lambda r: r.update(base_path="/tmp"),
    lambda r: r.update(sql="DROP TABLE arbitrations"),
    lambda r: r.update(idempotency_key="courte"),
    lambda r: r.update(idempotency_key="cle avec espace impossible"),
    lambda r: r.update(confirm_deletion=True),
    lambda r: r.update(decision=["RESTORE"]),
    lambda r: r.update(decision={"nom": "RESTORE"}),
    lambda r: r["arbitrations"][0].update(arbitration_id=2**63),
])
def test_408_invalid_entries_refused(
    tmp_path, monkeypatch, capsys, mutate
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    request = request_for(env, "RESTORE", key="cle-invalide-0001")
    mutate(request)
    code, report, _ = run_decide(capsys, request)
    assert code == 1
    assert_terminal(report, code, "FAIL")
    assert report["error_code"] in {
        "ARBITRATION_REQUEST_INVALID",
        "ARBITRATION_CONFIRMATION_REQUIRED",
    }
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"
    assert idempotency_rows(env) == []


def test_409_malformed_documents_refused(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    for raw in (
        "",
        "pas du json",
        "[1, 2]",
        '{"idempotency_key": "c" * 16, "idempotency_key": "d" * 16,'
        ' "decision": "RESTORE", "arbitrations": []}',
        "{" + " " * 70000 + "}",
        # Imbrication JSON excessive : refusee avant analyse.
        "{" + '"a":' * 40 + "1" + "}" * 40 + "}",
    ):
        code, report, _ = run_decide(capsys, raw=raw)
        assert code == 1
        assert report["error_code"] == "ARBITRATION_REQUEST_INVALID"
    # Arguments inattendus : aucune decision, meme avec stdin valide.
    previous = sys.stdin
    sys.stdin = io.StringIO(json.dumps(
        request_for(env, "RESTORE", key="cle-argv-0000000001")
    ))
    try:
        code = dconsole.main(["--aide"])
    finally:
        sys.stdin = previous
    captured = capsys.readouterr()
    report = json.loads(captured.out.strip())
    assert code == 1
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"
    assert idempotency_rows(env) == []


# ----------------------------------------------------------------------
# Idempotence : rejeu et collision de cle.
# ----------------------------------------------------------------------

def test_410_replay_returns_stored_result_without_new_write(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    request = request_for(env, "RESTORE", key="cle-rejeu-000001")
    code, first, _ = run_decide(capsys, request)
    assert code == 0
    assert first["outcome"] == "RECORDED"
    events_after_first = len(decided_events(env))
    code, replay, _ = run_decide(capsys, request)
    assert code == 0
    assert_terminal(replay, code, "OK")
    assert replay["outcome"] == "REPLAYED"
    assert replay["replayed"] is True
    assert replay["recorded"] == first["recorded"]
    assert replay["arbitration_ids"] == first["arbitration_ids"]
    assert replay["request_fingerprint"] == first["request_fingerprint"]
    # Un rejeu ne produit aucune sauvegarde : backup_verified faux.
    assert replay["backup_verified"] is False
    # Aucune nouvelle ecriture metier : meme etat, meme journal.
    assert len(decided_events(env)) == events_after_first
    assert len(idempotency_rows(env)) == 1
    assert m02.arbitration_rows(env)[0]["status"] == "DECIDED"


def test_411_key_collision_refused(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg", "c2.jpg"))
    rows = pending_rows(env)
    code, first, _ = run_decide(
        capsys, request_for(env, "RESTORE", key="cle-collide-00000001",
                            rows=[rows[0]])
    )
    assert code == 0
    assert first["outcome"] == "RECORDED"
    events = len(decided_events(env))
    # Meme cle, requete differente : refus integral.
    code, report, _ = run_decide(
        capsys, request_for(env, "ACCEPT_GAP", key="cle-collide-00000001",
                            rows=[rows[1]])
    )
    assert code == 1
    assert report["error_code"] == "IDEMPOTENCY_CONFLICT"
    assert m02.arbitration_rows(env)[1]["status"] == "PENDING"
    assert len(decided_events(env)) == events
    assert len(idempotency_rows(env)) == 1


# ----------------------------------------------------------------------
# Concurrence, verrou occupe, rollback integral, base absente.
# ----------------------------------------------------------------------

def test_412_held_lock_reports_busy(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    data = Path(env["data"])
    with execution_lock(data / "heritage.lock"):
        code, report, _ = run_decide(
            capsys, request_for(env, "RESTORE", key="cle-occupe-000000001")
        )
    assert code == 1
    assert report["error_code"] == "ENGINE_BUSY"
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"


def test_413_mid_group_failure_rolls_back_everything(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg", "c2.jpg"))
    rows = pending_rows(env)
    dump_before = m02.heritage_dump(env)
    # c2 decide hors console entre-temps : l'enfantement de c1 dans
    # la meme transaction doit disparaitre integralement.
    m02.decide(env, rows[1]["arbitration_id"], "REQUEST_DELETION")
    requests_before = len(dump_before["deletion_requests"])
    with closing(sqlite3.connect(env["heritage"])) as db:
        events_before = db.execute(
            "SELECT COUNT(*) FROM events"
        ).fetchone()[0]
    code, report, _ = run_decide(
        capsys,
        request_for(env, "ACCEPT_GAP", key="cle-rollback-0000001",
                    rows=rows),
    )
    assert code == 1
    assert report["error_code"] == "ARBITRATION_STATE_CONFLICT"
    # Rollback integral : c1 toujours PENDING, aucune demande liee
    # supplementaire, aucun evenement supplementaire, aucune cle.
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"
    assert len(idempotency_rows(env)) == 0
    with closing(sqlite3.connect(env["heritage"])) as db:
        events_after = db.execute(
            "SELECT COUNT(*) FROM events"
        ).fetchone()[0]
        requests_after = db.execute(
            "SELECT COUNT(*) FROM deletion_requests"
        ).fetchone()[0]
    assert events_after == events_before
    assert requests_after == requests_before + 1  # liee au c2 hors console
    # La cle d'idempotence n'a pas ete consommee par l'echec.
    code, report, _ = run_decide(
        capsys,
        request_for(env, "ACCEPT_GAP", key="cle-rollback-0000001",
                    rows=[rows[0]]),
    )
    assert code == 0
    assert report["outcome"] == "RECORDED"


def test_414_missing_heritage_database_is_not_created(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    request = request_for(env, "RESTORE", key="cle-absente-0000001")
    (env["data"] / "heritage.db").unlink()
    code, report, _ = run_decide(capsys, request)
    assert code == 1
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"
    assert not (env["data"] / "heritage.db").exists()


def test_415_group_of_one_hundred_is_within_contract(
    tmp_path, monkeypatch, capsys
):
    # Limite haute du contrat : 100 selections syntetiques validees
    # syntaxiquement, refusees etat (inconnues) sans aucune ecriture.
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    items = [
        {"arbitration_id": index, "situation_key": "a" * 64}
        for index in range(1, 101)
    ]
    code, report, _ = run_decide(capsys, {
        "idempotency_key": "cle-cent-00000001",
        "decision": "RESTORE",
        "arbitrations": items,
    })
    assert code == 1
    assert report["error_code"] == "ARBITRATION_STATE_CONFLICT"
    assert idempotency_rows(env) == []


# ----------------------------------------------------------------------
# B1 : fraicheur du patrimoine avant toute nouvelle decision.
# ----------------------------------------------------------------------

def test_416_heritage_older_than_local_generation_refused(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    # Nouvelle generation locale qualifiee sans actualisation
    # patrimoniale : toute nouvelle decision est refusee.
    with closing(sqlite3.connect(env["local"])) as db:
        m02.insert_scan_generation(db)
        db.commit()
    code, report, _ = run_decide(
        capsys,
        request_for(env, "RESTORE", key="cle-perimee-locale01"),
    )
    assert code == 1
    assert_terminal(report, code, "FAIL")
    assert report["error_code"] == "HERITAGE_SOURCE_STALE"
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"
    assert idempotency_rows(env) == []
    assert backups(env) == []


def test_417_heritage_older_than_publication_refused(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    # Nouvelle publication Amazon sans actualisation patrimoniale.
    m02.publish_remote(env)
    code, report, _ = run_decide(
        capsys,
        request_for(env, "RESTORE", key="cle-perimee-amazon01"),
    )
    assert code == 1
    assert_terminal(report, code, "FAIL")
    assert report["error_code"] == "HERITAGE_SOURCE_STALE"
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"
    assert idempotency_rows(env) == []
    assert backups(env) == []


def test_418_replay_possible_after_inventory_evolution(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    request = request_for(env, "RESTORE", key="cle-rejeu-apres-ev01")
    code, first, _ = run_decide(capsys, request)
    assert code == 0
    assert first["outcome"] == "RECORDED"
    # Evolution des inventaires apres la decision enregistree.
    with closing(sqlite3.connect(env["local"])) as db:
        m02.insert_scan_generation(db)
        db.commit()
    m02.publish_remote(env)
    # Le rejeu authentique reste possible, sans sauvegarde.
    code, replay, _ = run_decide(capsys, request)
    assert code == 0
    assert_terminal(replay, code, "OK")
    assert replay["outcome"] == "REPLAYED"
    assert replay["arbitration_ids"] == first["arbitration_ids"]
    assert replay["backup_verified"] is False
    assert len(backups(env)) == 1
    # Toute nouvelle decision est desormais refusee : patrimoine
    # plus ancien que les generations publiees.
    stale_item = {
        "arbitration_id": 9999, "situation_key": "a" * 64,
    }
    code, report, _ = run_decide(
        capsys,
        request_for(env, "ACCEPT_GAP", key="cle-neuve-apres-ev01",
                    rows=[stale_item]),
    )
    assert code == 1
    assert report["error_code"] == "HERITAGE_SOURCE_STALE"
    assert len(idempotency_rows(env)) == 1


# ----------------------------------------------------------------------
# B2 : integrite du resultat d'idempotence avant restitution.
# ----------------------------------------------------------------------

@pytest.mark.parametrize("corrupt", [
    lambda results: json.dumps(
        [{**results[0], "decision": "ACCEPT_GAP"}]
    ),
    lambda results: json.dumps(
        [{**results[0], "inattendu": 1}]
    ),
    lambda results: json.dumps(
        [{**results[0], "status": "OPEN"}]
    ),
    lambda results: json.dumps([]),
    lambda results: json.dumps(
        [{**results[0], "arbitration_id": True}]
    ),
    lambda results: json.dumps(results + [results[0]]),
    lambda results: json.dumps(results)[:8],
    lambda results: "pas du json",
])
def test_419_corrupted_stored_result_refused(
    tmp_path, monkeypatch, capsys, corrupt
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    request = request_for(env, "RESTORE", key="cle-corrompu-000001")
    code, first, _ = run_decide(capsys, request)
    assert code == 0
    assert first["outcome"] == "RECORDED"
    stored = idempotency_rows(env)[0]["result_json"]
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE arbitration_idempotency SET result_json=?"
            " WHERE idempotency_key=?",
            (corrupt(json.loads(stored)), request["idempotency_key"]),
        )
        db.commit()
    backups_before = len(backups(env))
    code, report, _ = run_decide(capsys, request)
    assert code == 1
    assert_terminal(report, code, "FAIL")
    assert report["error_code"] == "HERITAGE_INCONSISTENT"
    # Aucun succes, aucune nouvelle ecriture, aucune sauvegarde.
    assert len(backups(env)) == backups_before
    assert len(idempotency_rows(env)) == 1
    assert idempotency_rows(env)[0]["result_json"] == corrupt(
        json.loads(stored)
    )
    assert m02.arbitration_rows(env)[0]["status"] == "DECIDED"
    assert len(decided_events(env)) == 1


# ----------------------------------------------------------------------
# B3 : capacite des identifiants SQLite.
# ----------------------------------------------------------------------

def test_420_identifier_beyond_sqlite_capacity_refused(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    request = request_for(env, "RESTORE", key="cle-capacite-000001")
    request["arbitrations"][0]["arbitration_id"] = 2**63
    code, report, _ = run_decide(capsys, request)
    assert code == 1
    assert_terminal(report, code, "FAIL")
    assert report["error_code"] == "ARBITRATION_REQUEST_INVALID"
    # Borne haute exacte : syntaxiquement acceptable, puis refusee
    # etat (arbitrage inconnu) sans aucune ecriture.
    request["arbitrations"][0]["arbitration_id"] = 2**63 - 1
    code, report, _ = run_decide(capsys, request)
    assert code == 1
    assert report["error_code"] == "ARBITRATION_STATE_CONFLICT"
    assert m02.arbitration_rows(env)[0]["status"] == "PENDING"
    assert idempotency_rows(env) == []


# ----------------------------------------------------------------------
# B4 : aucune sauvegarde supplementaire au rejeu ou a la collision.
# ----------------------------------------------------------------------

def test_421_replay_and_collision_add_no_backup(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg", "c2.jpg"))
    rows = pending_rows(env)
    code, first, _ = run_decide(
        capsys,
        request_for(env, "RESTORE", key="cle-sauvegardes-0001",
                    rows=[rows[0]]),
    )
    assert code == 0
    assert first["backup_verified"] is True
    assert len(backups(env)) == 1
    # Rejeu : aucune sauvegarde supplementaire.
    code, replay, _ = run_decide(
        capsys,
        request_for(env, "RESTORE", key="cle-sauvegardes-0001",
                    rows=[rows[0]]),
    )
    assert code == 0
    assert replay["outcome"] == "REPLAYED"
    assert replay["backup_verified"] is False
    assert len(backups(env)) == 1
    # Collision de cle : aucune sauvegarde supplementaire.
    code, report, _ = run_decide(
        capsys,
        request_for(env, "ACCEPT_GAP", key="cle-sauvegardes-0001",
                    rows=[rows[1]]),
    )
    assert code == 1
    assert report["error_code"] == "IDEMPOTENCY_CONFLICT"
    assert len(backups(env)) == 1
    # Toute nouvelle decision dispose d'une sauvegarde verifiee.
    code, report, _ = run_decide(
        capsys,
        request_for(env, "ACCEPT_GAP", key="cle-sauvegardes-0002",
                    rows=[rows[1]]),
    )
    assert code == 0
    assert report["outcome"] == "RECORDED"
    assert report["backup_verified"] is True
    assert len(backups(env)) == 2


# ----------------------------------------------------------------------
# B5 : groupe reel de 100 arbitrages et panne moteur en milieu de
# groupe (rollback integral).
# ----------------------------------------------------------------------

def test_422_real_group_of_one_hundred_arbitrations(
    tmp_path, monkeypatch, capsys
):
    extra = {
        f"c{index}.jpg": f"contenu {index}".encode() * 7
        for index in range(9, 109)
    }
    monkeypatch.setattr(m02, "FILES", {**m02.FILES, **extra})
    env = m02.build_env(
        tmp_path, monkeypatch, seed_files=tuple(m02.FILES)
    )
    m02.prepare(env, remote=tuple(m02.FILES))
    m02.publish_env(env, capsys)
    m02.remove_local_content(env, tuple(extra))
    m02.publish_env(env, capsys)
    monkeypatch.setattr(dconsole, "DATA", env["data"])
    rows = pending_rows(env)
    assert len(rows) == 100
    code, report, _ = run_decide(
        capsys,
        request_for(env, "ACCEPT_GAP", key="cle-cent-reel-000001",
                    rows=rows),
    )
    assert code == 0
    assert_terminal(report, code, "OK")
    assert report["outcome"] == "RECORDED"
    assert report["recorded"] == 100
    assert report["arbitration_ids"] == sorted(
        row["arbitration_id"] for row in rows
    )
    decided = m02.arbitration_rows(env)
    assert len(decided) == 100
    assert all(
        row["status"] == "DECIDED" and row["decision"] == "ACCEPT_GAP"
        for row in decided
    )
    assert len(decided_events(env)) == 100
    assert len(idempotency_rows(env)) == 1


def test_423_engine_failure_second_call_rolls_back_everything(
    tmp_path, monkeypatch, capsys
):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg", "c2.jpg"))
    rows = pending_rows(env)
    assert len(rows) == 2
    dump_before = m02.heritage_dump(env)
    events_before = len(dump_before["events"])
    requests_before = len(dump_before["deletion_requests"])
    original = heritage_absence.decide_arbitration
    calls = {"count": 0}

    def failing(store, arbitration_id, decision, decided_by="humain"):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("panne injectee")
        return original(store, arbitration_id, decision, decided_by)

    monkeypatch.setattr(
        heritage_absence, "decide_arbitration", failing
    )
    code, report, _ = run_decide(
        capsys,
        request_for(env, "REQUEST_DELETION",
                    key="cle-panne-injectee-1", rows=rows,
                    confirm=True),
    )
    assert code == 1
    assert_terminal(report, code, "FAIL")
    assert report["error_code"] == "HERITAGE_INCONSISTENT"
    assert calls["count"] == 2
    # Rollback integral : decisions, evenements, demandes de
    # suppression et cle d'idempotence.
    assert all(
        row["status"] == "PENDING"
        for row in m02.arbitration_rows(env)
    )
    assert len(decided_events(env)) == 0
    assert idempotency_rows(env) == []
    dump_after = m02.heritage_dump(env)
    assert len(dump_after["events"]) == events_before
    assert len(dump_after["deletion_requests"]) == requests_before
    assert dump_after["arbitrations"] == dump_before["arbitrations"]


def test_424_replay_reordered_selection(tmp_path, monkeypatch, capsys):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg", "c2.jpg"))
    request = request_for(env, "REQUEST_DELETION", key="cle-ordre-00000001",
                          rows=pending_rows(env), confirm=True)
    assert len(request["arbitrations"]) == 2
    code, first, _ = run_decide(capsys, request)
    assert code == 0
    before = m02.heritage_dump(env)
    request["arbitrations"].reverse()
    code, replay, _ = run_decide(capsys, request)
    assert code == 0
    assert replay["outcome"] == "REPLAYED"
    assert replay["arbitration_ids"] == first["arbitration_ids"]
    assert replay["backup_verified"] is False
    assert len(backups(env)) == 1
    assert m02.heritage_dump(env) == before


@pytest.mark.parametrize("sql", [
    "ALTER TABLE assets RENAME TO missing_assets",
    "UPDATE scan_history SET stats_json='{}'",
])
def test_425_invalid_local_source(tmp_path, monkeypatch, capsys, sql):
    env = setup_env(tmp_path, monkeypatch, capsys,
                    removed_local=("c1.jpg",))
    request = request_for(env, "RESTORE", key="cle-local-invalide-001")
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(sql)
        db.commit()
    code, report, _ = run_decide(capsys, request)
    assert code == 1
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"
    assert backups(env) == []
    assert idempotency_rows(env) == []
    assert len(pending_rows(env)) == 1
