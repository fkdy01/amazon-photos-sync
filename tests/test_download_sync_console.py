"""Console DOWNLOAD_SYNC qualifiee (L6-06-M01).

Fixtures 100 % temporaires et synthetiques ; aucune base ni photo
reelle, aucun appel Amazon, aucun transfert reel. Client de
telechargement facture, plan qualifie publie par plan_sync sur des
sources synthetiques.
"""

import csv
import hashlib
import io
import json
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

import download_sync_console as dsc
import plan_sync_console as psconsole

from test_plan_sync_console import (
    add_remote,
    build_env,
    db_hashes,
    iso_now,
    observe_remote,
    publish_remote,
    seed_proof,
    simulate_local_absence,
)

from amazon_sync.client import AmazonClient
from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import (
    AuthenticationError,
    IntegrityError,
    NotFoundError,
    ProtocolError,
)
from amazon_sync.heritage_store import HeritageStore
from amazon_sync.inventory_qualification import fingerprint


REMOTE_A = b"xyzabcd"
REMOTE_B = b"1234567"

TERMINAL_FIELDS = {
    "version", "operation", "status", "plan_id", "plan_digest",
    "mode", "selected_count", "downloaded_count",
    "already_present_count", "refused_count", "failed_count",
    "unprocessed_count", "transferred_bytes", "finished_at",
    "error_code",
}

CLOSED_ERROR_CODES = {
    "ENGINE_BUSY",
    "ENGINE_PRECONDITION_FAILED",
    "LOCAL_DISK_UNAVAILABLE",
    "DOWNLOAD_SYNC_REQUEST_INVALID",
    "DOWNLOAD_SYNC_CONFIRMATION_REQUIRED",
    "DOWNLOAD_SYNC_PLAN_REFUSED",
    "PLAN_SOURCE_STALE",
    "PLAN_SOURCE_INCONSISTENT",
    "PLAN_HERITAGE_INCONSISTENT",
    "DOWNLOAD_SYNC_SUSPENDED",
    "DOWNLOAD_SYNC_INCOMPLETE",
    "ENGINE_RESULT_UNKNOWN",
}

PHASES = {"qualification", "download", "summary"}


def add_remote_content(env, amazon_id, filename, payload):
    """Actif distant synthetique sans fichier local equivalent."""
    md5 = hashlib.md5(payload).hexdigest()
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "INSERT INTO assets (amazon_id, filename, md5, size, "
            "capture_date, indexed_at) VALUES (?, ?, ?, ?, NULL, ?)",
            (amazon_id, filename, md5, len(payload), iso_now()),
        )
        db.commit()
    with HeritageStore(env["heritage"]) as store:
        store.observe(
            md5, len(payload), "AMAZON", amazon_id, filename, None,
        )
    return md5


def build_sync_env(tmp_path, monkeypatch):
    """Environnement synthetique avec plan qualifie publie.

    a.jpg disparu localement et present sur Amazon (amazon-2,
    contenu REMOTE_A) ; b.jpg commun local/Amazon (amazon-1,
    COMMON) et b.jpg distant au contenu distinct (amazon-3,
    REMOTE_B). Plan attendu : deux DOWNLOAD.
    """
    env = build_env(tmp_path, monkeypatch)
    simulate_local_absence(env, "a.jpg")
    add_remote(env, "amazon-1", "b.jpg")
    observe_remote(env, "amazon-1", "b.jpg")
    md5_a = add_remote_content(env, "amazon-2", "a.jpg", REMOTE_A)
    md5_b = add_remote_content(env, "amazon-3", "b.jpg", REMOTE_B)
    publish_remote(env)
    seed_proof(env)
    report = psconsole.plan_sync(
        env["data"], env["config"], lambda *args, **kwargs: None
    )
    assert report["status"] == "OK"
    assert report["actions"]["DOWNLOAD"] == 2
    monkeypatch.setattr(dsc, "DATA", env["data"])
    monkeypatch.setattr(dsc, "CONFIG", env["config"])
    return env, md5_a, md5_b


def write_anchor(env):
    """Ancre d'identite du compte correspondant au client facture."""
    anchor = env["data"] / "account-identity.json"
    anchor.write_text(json.dumps({
        "version": 1,
        "account_fingerprint": fingerprint(("root-id", "owner-1")),
        "owner_fingerprint": fingerprint("owner-1"),
    }))
    anchor.chmod(0o600)
    return anchor


class FakeBrowserClient:
    """Client Amazon facture : aucun reseau, payloads synthetiques."""

    def __init__(self, payloads, missing=(), bad_md5=(),
                 auth_error=None, download_errors=None,
                 enter_error=None, exit_error=None):
        self.payloads = payloads
        self.missing = set(missing)
        self.bad_md5 = set(bad_md5)
        self.auth_error = auth_error
        self.download_errors = dict(download_errors or {})
        self.enter_error = enter_error
        self.exit_error = exit_error
        self.nodes_requested = []
        self.downloaded = []

    def __enter__(self):
        if self.enter_error is not None:
            raise self.enter_error
        return self

    def __exit__(self, *exc_info):
        if self.exit_error is not None:
            raise self.exit_error
        return False

    def authenticate(self):
        if self.auth_error is not None:
            raise self.auth_error
        return "root-id"

    def _get(self, path, params=None):
        return {"data": [{"id": "root-id", "ownerId": "owner-1"}]}

    def get_node(self, amazon_id):
        self.nodes_requested.append(amazon_id)
        if amazon_id in self.missing:
            raise NotFoundError(f"Objet {amazon_id} introuvable")
        payload = self.payloads[amazon_id]
        md5 = hashlib.md5(payload).hexdigest()
        if amazon_id in self.bad_md5:
            md5 = "f" * 32
        name = {
            "amazon-2": "a.jpg",
            "amazon-3": "b.jpg",
        }[amazon_id]
        return {
            "id": amazon_id,
            "ownerId": "owner-1",
            "name": name,
            "contentProperties": {
                "size": len(payload),
                "md5": md5,
                "contentType": "image/jpeg",
            },
        }

    def download(self, amazon_id, target, metadata=None):
        error = self.download_errors.get(amazon_id)
        if error is not None:
            raise error
        payload = self.payloads[amazon_id]
        Path(target).write_bytes(payload)
        self.downloaded.append(amazon_id)
        return {
            "status": "OK",
            "size": len(payload),
            "md5": hashlib.md5(payload).hexdigest(),
        }


def install_client(monkeypatch, env, missing=(), bad_md5=(),
                   auth_error=None, download_errors=None,
                   enter_error=None, exit_error=None):
    """Installe le client facture ; classement chronologique figure."""
    state = {"instances": 0, "client": None}
    payloads = {"amazon-2": REMOTE_A, "amazon-3": REMOTE_B}

    def factory(headless=True):
        state["instances"] += 1
        client = FakeBrowserClient(
            payloads, missing=missing, bad_md5=bad_md5,
            auth_error=auth_error,
            download_errors=download_errors,
            enter_error=enter_error,
            exit_error=exit_error,
        )
        state["client"] = client
        return client

    monkeypatch.setattr(dsc, "BrowserDownloadClient", factory)
    monkeypatch.setattr(
        dsc.download_flow, "classify",
        lambda path, captured: ("2026-12", "TEST"),
    )
    return state


def prepare(tmp_path, monkeypatch, **client_options):
    env, md5_a, md5_b = build_sync_env(tmp_path, monkeypatch)
    write_anchor(env)
    state = install_client(monkeypatch, env, **client_options)
    return env, md5_a, md5_b, state


def plan_rows(env):
    plans = env["data"] / "sync-plans"
    pointer = json.loads((plans / "current.json").read_text())
    raw = (plans / pointer["plan_id"] / "plan.csv").read_bytes()
    rows = list(csv.reader(
        io.StringIO(raw.decode("utf-8"), newline=""), delimiter=";"
    ))
    return pointer, rows[0], rows[1:]


def plan_downloads(env):
    pointer, _, rows = plan_rows(env)
    downloads = [
        row for row in rows
        if row[0] == "DOWNLOAD" and int(row[2]) > 0
    ]
    return pointer, downloads


def make_request(env, mode="batch", content=None, **overrides):
    pointer, downloads = plan_downloads(env)
    request = {
        "plan_id": pointer["plan_id"],
        "plan_digest": pointer["plan_digest"],
        "mode": mode,
        "confirmed_count": len(downloads),
        "confirmed_bytes": sum(int(row[2]) for row in downloads),
        "confirm": True,
    }
    if mode == "unit":
        assert content is not None
        request["content"] = content
        request["confirmed_count"] = 1
        request["confirmed_bytes"] = content["size"]
    request.update(overrides)
    return request


class RecordingProgress:
    """Progression enregistree pour assertions."""

    def __init__(self):
        self.events = []
        self.reports = []

    def emit(self, phase, status, **counters):
        self.events.append((phase, status, counters))

    def fail_open_phase(self):
        pass

    def report(self, processed, total, **counters):
        self.reports.append((processed, total, counters))


def run_sync(env, request):
    progress = RecordingProgress()
    report = dsc.download_sync(
        env["data"], env["config"],
        dsc._validate_request(request), progress,
    )
    return report, progress


def read_log(env):
    path = env["data"] / dsc.LOG_NAME
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return [
        json.loads(line)
        for line in path.read_text().splitlines() if line.strip()
    ]


def plan_dir(env):
    pointer = json.loads(
        (env["data"] / "sync-plans" / "current.json").read_text()
    )
    return env["data"] / "sync-plans" / pointer["plan_id"]


# ------------------------------------------------------------------
# 1. Telechargement unitaire autorise avec integrite verifiee.
# ------------------------------------------------------------------

def test_download_sync_001_unit_verified(tmp_path, monkeypatch):
    env, md5_a, _, state = prepare(tmp_path, monkeypatch)
    hashes_before = db_hashes(env)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    report, progress = run_sync(env, request)

    assert report["version"] == 1
    assert report["operation"] == "DOWNLOAD_SYNC"
    assert report["status"] == "OK"
    assert report["mode"] == "unit"
    assert report["plan_id"] == request["plan_id"]
    assert report["plan_digest"] == request["plan_digest"]
    assert report["selected_count"] == 1
    assert report["downloaded_count"] == 1
    assert report["already_present_count"] == 0
    assert report["refused_count"] == 0
    assert report["failed_count"] == 0
    assert report["unprocessed_count"] == 0
    assert report["transferred_bytes"] == len(REMOTE_A)
    assert report["error_code"] is None
    assert report["finished_at"] is not None

    destination = env["photos"] / "2026-12" / "a.jpg"
    assert destination.read_bytes() == REMOTE_A
    assert AmazonClient.verify_file(
        destination, len(REMOTE_A), md5_a
    )
    assert state["instances"] == 1
    assert state["client"].downloaded == ["amazon-2"]

    # Progression reelle : un rapport par contenu traite.
    assert [processed for processed, _, _ in progress.reports] == [1]

    # Aucun inventaire ni patrimoine modifie pendant le
    # telechargement (D55).
    assert db_hashes(env) == hashes_before

    # Tracabilite privee : une entree par contenu, journal 0600.
    entries = read_log(env)
    assert [entry["event"] for entry in entries] == [
        "run_start", "item", "run_end",
    ]
    assert entries[0]["selected_count"] == 1
    assert entries[0]["confirmed_count"] == 1
    assert entries[0]["confirmed_bytes"] == len(REMOTE_A)
    item = entries[1]
    assert item["outcome"] == "downloaded"
    assert item["md5"] == md5_a
    assert item["amazon_id"] == "amazon-2"
    assert item["bytes"] == len(REMOTE_A)
    assert item["destination"] == "2026-12/a.jpg"
    assert entries[2]["status"] == "OK"
    assert entries[2]["error_code"] is None
    log_text = (env["data"] / dsc.LOG_NAME).read_text()
    assert str(env["photos"]) not in log_text


# ------------------------------------------------------------------
# 2. Execution du lot DOWNLOAD exclusivement.
# ------------------------------------------------------------------

def test_download_sync_002_batch_downloads_only(tmp_path, monkeypatch):
    env, _, _, state = prepare(tmp_path, monkeypatch)
    request = make_request(env, "batch")
    assert request["confirmed_count"] == 2
    assert request["confirmed_bytes"] == (
        len(REMOTE_A) + len(REMOTE_B)
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "OK"
    assert report["selected_count"] == 2
    assert report["downloaded_count"] == 2
    assert report["transferred_bytes"] == (
        len(REMOTE_A) + len(REMOTE_B)
    )
    assert (
        env["photos"] / "2026-12" / "a.jpg"
    ).read_bytes() == REMOTE_A
    assert (
        env["photos"] / "2026-12" / "b.jpg"
    ).read_bytes() == REMOTE_B

    # Exclusivite : seuls les DOWNLOAD du plan sont demandes ;
    # l'actif COMMON (amazon-1) n'est jamais touche.
    assert set(state["client"].nodes_requested) == {
        "amazon-2", "amazon-3",
    }
    assert "amazon-1" not in state["client"].nodes_requested


def _republish_self_consistent_tampered(env, mutate):
    """Plan altere puis republie avec digest CSV, manifeste et
    pointeur entierement recalcules : auto-coherent mais divergent
    des sources qualifiees."""
    _, header, rows = plan_rows(env)
    directory = plan_dir(env)
    tampered = [mutate(list(row)) for row in rows]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(header)
    writer.writerows(tampered)
    csv_bytes = buffer.getvalue().encode("utf-8")
    (directory / "plan.csv").write_bytes(csv_bytes)

    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["plan_digest"] = dsc.plan_digest(csv_bytes)
    recount = {}
    volumes = {}
    for row in tampered:
        recount[row[0]] = recount.get(row[0], 0) + 1
        volumes[row[0]] = volumes.get(row[0], 0) + int(row[2])
    manifest["actions"] = recount
    manifest["volumes_octets"] = volumes
    manifest_path.write_text(json.dumps(manifest, sort_keys=True))

    pointer_path = env["data"] / "sync-plans" / "current.json"
    pointer_new = json.loads(pointer_path.read_text())
    pointer_new["plan_digest"] = manifest["plan_digest"]
    pointer_path.write_text(json.dumps(pointer_new))


def _tamper_action(row):
    if row[6] == "amazon-3":
        row[0] = "UPLOAD"
    return row


def _tamper_review_to_download(row):
    if row[0] == "REVIEW_MISSING_BOTH":
        row[0] = "DOWNLOAD"
        row[6] = "amazon-9"
    return row


@pytest.mark.parametrize(
    "mutate",
    [_tamper_action, _tamper_review_to_download],
    ids=["download-transforme-en-upload",
          "review-transforme-en-download"],
)
def test_download_sync_002b_self_consistent_tampered_plan(
    tmp_path, monkeypatch, mutate
):
    """B1 : plan publie mais altere, meme dont digest, manifeste et
    pointeur sont entierement coherents, est refuse par recalcul
    du resultat metier attendu depuis les sources qualifiees.
    Aucune session Amazon n'est ouverte, aucun fichier publie."""
    env, _, _, state = prepare(tmp_path, monkeypatch)
    _republish_self_consistent_tampered(env, mutate)
    request = make_request(env, "batch")
    with pytest.raises(dsc.ConsoleFailure) as exc_info:
        run_sync(env, request)
    assert exc_info.value.code == dsc.PLAN_REFUSED
    assert state["instances"] == 0
    assert not (env["photos"] / "2026-12").exists()


# ------------------------------------------------------------------
# 3. Refus d'un plan perime, modifie ou incoherent.
# ------------------------------------------------------------------

def _tamper_csv(env):
    path = plan_dir(env) / "plan.csv"
    path.write_bytes(path.read_bytes() + b"\n")


def _expire_plan(env):
    path = plan_dir(env) / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["expires_at"] = "2020-01-01T00:00:00+00:00"
    path.write_text(json.dumps(manifest))


def _diverge_pointer(env):
    path = env["data"] / "sync-plans" / "current.json"
    pointer = json.loads(path.read_text())
    pointer["plan_digest"] = "0" * 64
    path.write_text(json.dumps(pointer))


@pytest.mark.parametrize(
    "mutate",
    [_tamper_csv, _expire_plan, _diverge_pointer],
    ids=["csv-modifie", "plan-perime", "pointeur-divergent"],
)
def test_download_sync_003_plan_refused(
    tmp_path, monkeypatch, mutate
):
    env, _, _, _ = prepare(tmp_path, monkeypatch)
    request = make_request(env, "batch")
    mutate(env)
    with pytest.raises(dsc.ConsoleFailure) as exc_info:
        run_sync(env, request)
    assert exc_info.value.code == dsc.PLAN_REFUSED


# ------------------------------------------------------------------
# 4. Refus apres changement de generation, d'empreinte metier ou
#    de perimetre confirme.
# ------------------------------------------------------------------

def test_download_sync_004_generation_change_refused(
    tmp_path, monkeypatch
):
    env, _, _, _ = prepare(tmp_path, monkeypatch)
    request = make_request(env, "batch")
    manifest_path = plan_dir(env) / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["local_scan_id"] += 1
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(dsc.ConsoleFailure) as exc_info:
        run_sync(env, request)
    assert exc_info.value.code == dsc.PLAN_REFUSED


def test_download_sync_004b_fingerprint_change_refused(
    tmp_path, monkeypatch
):
    env, _, _, _ = prepare(tmp_path, monkeypatch)
    request = make_request(env, "batch")
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("UPDATE contents SET desired_state='DELETE'")
        db.commit()
    with pytest.raises(dsc.ConsoleFailure) as exc_info:
        run_sync(env, request)
    assert exc_info.value.code == dsc.PLAN_REFUSED


def test_download_sync_004c_confirmed_scope_refused(
    tmp_path, monkeypatch
):
    env, md5_a, _, _ = prepare(tmp_path, monkeypatch)
    with pytest.raises(dsc.ConsoleFailure) as exc_info:
        run_sync(env, make_request(env, "batch", confirmed_count=1))
    assert exc_info.value.code == dsc.PLAN_REFUSED

    with pytest.raises(dsc.ConsoleFailure) as exc_info:
        run_sync(
            env,
            make_request(
                env, "unit", content={"md5": "e" * 32, "size": 7}
            ),
        )
    assert exc_info.value.code == dsc.PLAN_REFUSED


# ------------------------------------------------------------------
# 5. Contenu deja present : absence de doublon, aucune session.
# ------------------------------------------------------------------

def test_download_sync_005_already_present(tmp_path, monkeypatch):
    env, md5_a, _, state = prepare(tmp_path, monkeypatch)
    folder = env["photos"] / "2026-12"
    folder.mkdir()
    (folder / "a.jpg").write_bytes(REMOTE_A)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "OK"
    assert report["already_present_count"] == 1
    assert report["downloaded_count"] == 0
    assert report["transferred_bytes"] == 0
    assert report["unprocessed_count"] == 0

    # Presence physique verifiee par MD5 + taille : aucune session
    # de telechargement n'est ouverte.
    assert state["instances"] == 0
    assert state["client"] is None

    # B4 : contenu deja present trace individuellement, meme
    # lorsqu'aucune session Amazon n'est necessaire.
    entries = read_log(env)
    assert [entry["event"] for entry in entries] == [
        "run_start", "item", "run_end",
    ]
    assert entries[1]["outcome"] == "already_present"
    assert entries[1]["detail"] == "physically_present"
    assert entries[1]["bytes"] == 0
    assert entries[1]["amazon_id"] == "amazon-2"
    assert entries[2]["status"] == "OK"


# ------------------------------------------------------------------
# 6. Collision de nom sans ecrasement.
# ------------------------------------------------------------------

def test_download_sync_006_collision_without_overwrite(
    tmp_path, monkeypatch
):
    env, md5_a, _, state = prepare(tmp_path, monkeypatch)
    folder = env["photos"] / "2026-12"
    folder.mkdir()
    original = b"contenu local distinct"
    (folder / "a.jpg").write_bytes(original)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "OK"
    assert report["downloaded_count"] == 1

    # Photo utilisateur existante intacte ; publication sous nom
    # distinct (D52).
    assert (folder / "a.jpg").read_bytes() == original
    assert (folder / "a_01.jpg").read_bytes() == REMOTE_A
    entries = read_log(env)
    assert entries[1]["destination"] == "2026-12/a_01.jpg"


# ------------------------------------------------------------------
# 7. Disque indisponible et destination non conforme.
# ------------------------------------------------------------------

def test_download_sync_007_disk_unavailable(
    tmp_path, monkeypatch, capsys
):
    env, md5_a, _, state = prepare(tmp_path, monkeypatch)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    monkeypatch.setattr(Path, "is_mount", lambda self: False)
    code = dsc.main([])
    captured = capsys.readouterr()

    assert code == 1
    lines = [
        line for line in captured.out.splitlines() if line.strip()
    ]
    assert len(lines) == 1
    report = json.loads(lines[0])
    assert report["status"] == "FAIL"
    assert report["error_code"] == "LOCAL_DISK_UNAVAILABLE"
    assert state["instances"] == 0
    assert not (env["photos"] / "2026-12").exists()


def test_download_sync_007b_month_symlink_suspends(
    tmp_path, monkeypatch
):
    """Dossier de mois non conforme : suspension, contenu non
    traite."""
    env, md5_a, _, state = prepare(tmp_path, monkeypatch)
    (env["photos"] / "2026-12").symlink_to(env["data"] / "absent")
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.SUSPENDED
    assert report["unprocessed_count"] == 1
    assert report["downloaded_count"] == 0
    assert report["failed_count"] == 0
    entries = read_log(env)
    assert [entry["event"] for entry in entries] == [
        "run_start", "run_end",
    ]
    assert entries[1]["reason"] == "storage"


# ------------------------------------------------------------------
# 8. Objet Amazon introuvable : echec individuel, poursuite du lot.
# ------------------------------------------------------------------

def test_download_sync_008_not_found_continues(
    tmp_path, monkeypatch
):
    env, _, _, state = prepare(
        tmp_path, monkeypatch, missing=["amazon-2"]
    )
    report, _ = run_sync(env, make_request(env, "batch"))

    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.INCOMPLETE
    assert report["selected_count"] == 2
    assert report["failed_count"] == 1
    assert report["downloaded_count"] == 1
    assert report["unprocessed_count"] == 0
    assert set(state["client"].nodes_requested) == {
        "amazon-2", "amazon-3",
    }
    assert (
        env["photos"] / "2026-12" / "b.jpg"
    ).read_bytes() == REMOTE_B

    entries = read_log(env)
    failures = [
        entry for entry in entries
        if entry["event"] == "item" and entry["outcome"] == "failed"
    ]
    assert len(failures) == 1
    assert failures[0]["amazon_id"] == "amazon-2"
    assert failures[0]["detail"] == "not_found"


# ------------------------------------------------------------------
# 9. Suspensions : metadonnees, authentification, identite.
# ------------------------------------------------------------------

def test_download_sync_009a_metadata_suspension(
    tmp_path, monkeypatch
):
    env, _, _ = build_sync_env(tmp_path, monkeypatch)
    write_anchor(env)
    _, downloads = plan_downloads(env)
    state = install_client(
        monkeypatch, env, bad_md5=[downloads[0][6]]
    )
    report, _ = run_sync(env, make_request(env, "batch"))

    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.SUSPENDED
    assert report["selected_count"] == 2
    assert report["unprocessed_count"] == 2
    assert report["downloaded_count"] == 0
    assert report["failed_count"] == 0
    assert state["instances"] == 1


def test_download_sync_009b_authentication_suspension(
    tmp_path, monkeypatch
):
    env, md5_a, _ = build_sync_env(tmp_path, monkeypatch)
    write_anchor(env)
    state = install_client(
        monkeypatch, env,
        auth_error=AuthenticationError("Session expiree"),
    )
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.SUSPENDED
    assert report["selected_count"] == 1
    assert report["unprocessed_count"] == 1
    assert report["downloaded_count"] == 0
    assert state["instances"] == 1
    assert not (env["photos"] / "2026-12").exists()


def test_download_sync_009c_identity_suspension(
    tmp_path, monkeypatch
):
    env, md5_a, _ = build_sync_env(tmp_path, monkeypatch)
    anchor = env["data"] / "account-identity.json"
    anchor.write_text(json.dumps({
        "version": 1,
        "account_fingerprint": fingerprint(("root-id", "other-owner")),
        "owner_fingerprint": fingerprint("other-owner"),
    }))
    anchor.chmod(0o600)
    install_client(monkeypatch, env)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.SUSPENDED
    assert report["unprocessed_count"] == 1
    assert not (env["photos"] / "2026-12").exists()


# ------------------------------------------------------------------
# 10. Resultat partiel coherent et reprise explicite sans
#     duplication.
# ------------------------------------------------------------------

def test_download_sync_010_partial_replay_no_duplication(
    tmp_path, monkeypatch
):
    env, _, md5_b, state = prepare(
        tmp_path, monkeypatch, missing=["amazon-2"]
    )
    report, _ = run_sync(env, make_request(env, "batch"))
    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.INCOMPLETE
    assert report["downloaded_count"] == 1
    assert report["failed_count"] == 1
    assert report["unprocessed_count"] == 0

    # Rejeu explicite du contenu deja telecharge : deja present,
    # aucune duplication, aucune seconde session.
    replay = make_request(
        env, "unit", content={"md5": md5_b, "size": len(REMOTE_B)}
    )
    report2, _ = run_sync(env, replay)
    assert report2["status"] == "OK"
    assert report2["already_present_count"] == 1
    assert report2["downloaded_count"] == 0
    assert report2["transferred_bytes"] == 0
    assert state["instances"] == 1

    matching = [
        path for path in env["photos"].rglob("*.jpg")
        if hashlib.md5(path.read_bytes()).hexdigest() == md5_b
    ]
    assert len(matching) == 1
    assert matching[0] == env["photos"] / "2026-12" / "b.jpg"


# ------------------------------------------------------------------
# 11. Exclusivite des opérations : verrou de telechargement.
# ------------------------------------------------------------------

def test_download_sync_011_engine_busy(tmp_path, monkeypatch, capsys):
    env, md5_a, _, state = prepare(tmp_path, monkeypatch)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    with execution_lock(env["data"] / "download.lock"):
        code = dsc.main([])
    captured = capsys.readouterr()

    assert code == 1
    lines = [
        line for line in captured.out.splitlines() if line.strip()
    ]
    assert len(lines) == 1
    report = json.loads(lines[0])
    assert report["status"] == "FAIL"
    assert report["error_code"] == "ENGINE_BUSY"
    assert state["instances"] == 0
    assert not (env["photos"] / "2026-12").exists()


# ------------------------------------------------------------------
# 12. Progression et resultat terminal conformes.
# ------------------------------------------------------------------

def test_download_sync_012_terminal_contract(
    tmp_path, monkeypatch, capsys
):
    env, md5_a, _, _ = prepare(tmp_path, monkeypatch)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    code = dsc.main([])
    captured = capsys.readouterr()

    assert code == 0
    lines = [
        line for line in captured.out.splitlines() if line.strip()
    ]
    assert len(lines) == 1
    report = json.loads(lines[0])
    assert set(report) == TERMINAL_FIELDS
    assert report["version"] == 1
    assert report["operation"] == "DOWNLOAD_SYNC"
    assert report["status"] == "OK"
    assert report["mode"] == "unit"
    assert report["selected_count"] == 1
    assert report["downloaded_count"] == 1
    assert len(json.dumps(report).encode("utf-8")) <= (
        dsc.STDOUT_LIMIT_BYTES
    )

    events = [
        json.loads(line)
        for line in captured.err.splitlines() if line.strip()
    ]
    assert events
    for event in events:
        assert event["phase"] in PHASES
        assert event["status"] in {
            "started", "ok", "failed", "progress",
        }
        assert str(env["root"]) not in json.dumps(event)
    assert events[0]["phase"] == "qualification"
    assert events[0]["status"] == "started"
    phases = [event["phase"] for event in events]
    assert phases[-1] == "summary"
    assert "qualification" in phases
    assert "download" in phases
    assert (
        env["photos"] / "2026-12" / "a.jpg"
    ).read_bytes() == REMOTE_A


def test_download_sync_012b_progress_stream():
    class AlwaysAllow:
        def allow(self):
            return True

    stream = io.StringIO()
    progress = dsc._SyncProgress(stream=stream, gate=AlwaysAllow())
    progress.emit("qualification", "started")
    progress.report(
        1, 2, downloaded=1, already_present=0, refused=0,
        failed=0, transferred_bytes=7,
    )
    progress.fail_open_phase()
    progress.emit("summary", "ok")
    events = [
        json.loads(line) for line in stream.getvalue().splitlines()
    ]
    assert events[0] == {
        "phase": "qualification", "status": "started",
    }
    assert events[1] == {
        "phase": "download", "status": "progress",
        "processed": 1, "total": 2, "downloaded": 1,
        "already_present": 0, "refused": 0, "failed": 0,
        "transferred_bytes": 7,
    }
    assert events[2] == {
        "phase": "qualification", "status": "failed",
    }
    assert events[3] == {"phase": "summary", "status": "ok"}


# ------------------------------------------------------------------
# 13. Préservation des contrats moteur, dont DOWNLOAD_SYNC.
# ------------------------------------------------------------------

def test_download_sync_013_interface_contracts():
    root = Path(__file__).resolve().parents[1]
    contracts = json.loads(
        (root / "interface_contracts.json").read_text()
    )
    assert contracts == {
        "AMAZON_SESSION_CHECK": 1,
        "REMOTE_REFRESH": 1,
        "LOCAL_REFRESH": 1,
        "HERITAGE_REFRESH": 1,
        "HERITAGE_ARBITRATION_DECISION": 1,
        "PLAN_SYNC": 1,
        "DOWNLOAD_SYNC": 1,
        "UPLOAD_SYNC": 2,
        "DELETION_SYNC": 1,
    }


# ------------------------------------------------------------------
# Divers : arguments, demande invalide, hygiene stdin.
# ------------------------------------------------------------------

def test_download_sync_014_unexpected_arguments(capsys):
    code = dsc.main(["--help"])
    captured = capsys.readouterr()
    assert code == 1
    lines = [
        line for line in captured.out.splitlines() if line.strip()
    ]
    assert len(lines) == 1
    report = json.loads(lines[0])
    assert report["status"] == "FAIL"
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"
    assert report["error_code"] in CLOSED_ERROR_CODES


def test_download_sync_015_invalid_requests(tmp_path, monkeypatch):
    env, md5_a, _, _ = prepare(tmp_path, monkeypatch)
    base = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    batch = make_request(env, "batch")
    cases = [
        (
            {**base, "destination": str(env["photos"])},
            dsc.REQUEST_INVALID,
        ),
        ({**base, "confirm": False}, dsc.CONFIRMATION_REQUIRED),
        ({**base, "confirm": "true"}, dsc.CONFIRMATION_REQUIRED),
        (
            {
                key: value for key, value in base.items()
                if key != "plan_digest"
            },
            dsc.REQUEST_INVALID,
        ),
        (
            {
                key: value for key, value in base.items()
                if key != "content"
            },
            dsc.REQUEST_INVALID,
        ),
        ({**base, "mode": "full"}, dsc.REQUEST_INVALID),
        ({**base, "plan_id": "plan-1"}, dsc.REQUEST_INVALID),
        ({**base, "plan_digest": "A" * 64}, dsc.REQUEST_INVALID),
        ({**base, "confirmed_count": -1}, dsc.REQUEST_INVALID),
        ({**base, "confirmed_bytes": 1.5}, dsc.REQUEST_INVALID),
        (
            {**base, "content": {"md5": "Z" * 32, "size": 7}},
            dsc.REQUEST_INVALID,
        ),
        ({**base, "content": {"md5": md5_a}}, dsc.REQUEST_INVALID),
        (
            {**batch, "content": {"md5": md5_a, "size": 7}},
            dsc.REQUEST_INVALID,
        ),
    ]
    for request, code in cases:
        with pytest.raises(dsc.ConsoleFailure) as exc_info:
            run_sync(env, request)
        assert exc_info.value.code == code


def test_download_sync_016_stdin_hygiene(tmp_path, monkeypatch, capsys):
    env, md5_a, _, _ = prepare(tmp_path, monkeypatch)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    raw = json.dumps(request)

    # Cle dupliquee : JSON strict refuse.
    duplicated = raw[:-1] + ',"confirm":true}'
    monkeypatch.setattr(sys, "stdin", io.StringIO(duplicated))
    code = dsc.main([])
    captured = capsys.readouterr()
    assert code == 1
    report = json.loads(
        [
            line for line in captured.out.splitlines()
            if line.strip()
        ][0]
    )
    assert report["error_code"] == dsc.REQUEST_INVALID

    # Entree au-dela de la borne : refusee sans lecture complete.
    monkeypatch.setattr(
        sys, "stdin",
        io.StringIO(raw + " " * (dsc.STDIN_LIMIT_BYTES + 1)),
    )
    code = dsc.main([])
    captured = capsys.readouterr()
    assert code == 1
    report = json.loads(
        [
            line for line in captured.out.splitlines()
            if line.strip()
        ][0]
    )
    assert report["error_code"] == dsc.REQUEST_INVALID


# ------------------------------------------------------------------
# B2 : authentification interrompue pendant le telechargement,
# erreur d'integrite, contexte client, already_present publication.
# ------------------------------------------------------------------

def test_download_sync_017_auth_interrupted_mid_download(
    tmp_path, monkeypatch
):
    """B2 : session perdue pendant le telechargement : bilan des
    deja realises conserve, lot suspendu, invariante respectee."""
    env, md5_a, md5_b = build_sync_env(tmp_path, monkeypatch)
    write_anchor(env)
    _, downloads = plan_downloads(env)
    first, second = downloads[0], downloads[1]
    payloads = {md5_a: REMOTE_A, md5_b: REMOTE_B}
    install_client(
        monkeypatch, env,
        download_errors={second[6]: AuthenticationError("Session perdue")},
    )
    report, progress = run_sync(env, make_request(env, "batch"))

    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.SUSPENDED
    assert report["downloaded_count"] == 1
    assert report["already_present_count"] == 0
    assert report["refused_count"] == 0
    assert report["failed_count"] == 0
    assert report["unprocessed_count"] == 1
    assert report["selected_count"] == (
        report["downloaded_count"]
        + report["already_present_count"]
        + report["refused_count"]
        + report["failed_count"]
        + report["unprocessed_count"]
    )
    assert (
        env["photos"] / "2026-12" / first[3]
    ).read_bytes() == payloads[first[1]]

    entries = read_log(env)
    assert entries[-1]["event"] == "run_end"
    assert entries[-1]["reason"] == "authentication"
    assert entries[-1]["downloaded_count"] == 1

    # Coherence de la progression avec le resultat terminal.
    terminal = [
        event for event in progress.events
        if event[0] == "download" and event[1] in ("ok", "failed")
    ]
    assert len(terminal) == 1
    assert terminal[0][1] == "failed"
    assert terminal[0][2]["downloaded"] == 1
    assert terminal[0][2]["unprocessed"] == 1


def test_download_sync_018_integrity_error_during_download(
    tmp_path, monkeypatch
):
    """B2 : erreur d'integrite pendant le telechargement : lot
    suspendu, contenu deja telecharge conserve au bilan."""
    env, md5_a, md5_b = build_sync_env(tmp_path, monkeypatch)
    write_anchor(env)
    _, downloads = plan_downloads(env)
    payloads = {md5_a: REMOTE_A, md5_b: REMOTE_B}
    install_client(
        monkeypatch, env,
        download_errors={
            downloads[1][6]: IntegrityError("MD5 non conforme")
        },
    )
    report, _ = run_sync(env, make_request(env, "batch"))

    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.SUSPENDED
    assert report["downloaded_count"] == 1
    assert report["failed_count"] == 0
    assert report["unprocessed_count"] == 1
    assert (
        env["photos"] / "2026-12" / downloads[0][3]
    ).read_bytes() == payloads[downloads[0][1]]
    entries = read_log(env)
    assert entries[-1]["event"] == "run_end"
    assert entries[-1]["reason"] == "integrity"


def test_download_sync_019_already_present_at_publication(
    tmp_path, monkeypatch
):
    """B2 : destination deja presente a la publication : issue
    already_present comptee, octets transferes comptes (vrai
    telechargement verifie), statut OK."""
    env, md5_a, _, state = prepare(tmp_path, monkeypatch)
    folder = env["photos"] / "2026-12"
    folder.mkdir()
    (folder / "a.jpg").write_bytes(REMOTE_A)
    real_scan = dsc.download_flow.scan_photos

    def scan_without_known(mount, photos, extensions, cache):
        contents, paths, stats = real_scan(
            mount, photos, extensions, cache
        )
        contents.discard((md5_a, len(REMOTE_A)))
        return contents, paths, stats

    monkeypatch.setattr(
        dsc.download_flow, "scan_photos", scan_without_known
    )
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "OK"
    assert report["downloaded_count"] == 0
    assert report["already_present_count"] == 1
    assert report["unprocessed_count"] == 0
    assert report["transferred_bytes"] == len(REMOTE_A)
    assert state["instances"] == 1
    entries = read_log(env)
    items = [
        entry for entry in entries if entry["event"] == "item"
    ]
    assert len(items) == 1
    assert items[0]["outcome"] == "already_present"
    assert items[0]["bytes"] == len(REMOTE_A)
    assert items[0]["destination"] == "2026-12/a.jpg"


def test_download_sync_020_client_enter_error(tmp_path, monkeypatch):
    """B2 : erreur d'ouverture du contexte client : suspension,
    bilan conserve, aucune publication."""
    env, md5_a, _ = build_sync_env(tmp_path, monkeypatch)
    write_anchor(env)
    install_client(
        monkeypatch, env,
        enter_error=ProtocolError("Browser profile missing"),
    )
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.SUSPENDED
    assert report["downloaded_count"] == 0
    assert report["unprocessed_count"] == 1
    assert not (env["photos"] / "2026-12").exists()
    entries = read_log(env)
    assert entries[-1]["event"] == "run_end"
    assert entries[-1]["reason"] == "session"


def test_download_sync_021_client_exit_error(tmp_path, monkeypatch):
    """B2 : erreur de fermeture du contexte client : resultat
    incertain jamais OK ; contenu deja telecharge conserve."""
    env, md5_a, _ = build_sync_env(tmp_path, monkeypatch)
    write_anchor(env)
    install_client(
        monkeypatch, env,
        exit_error=ProtocolError("Browser cleanup failed"),
    )
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == dsc.SUSPENDED
    assert report["downloaded_count"] == 1
    assert report["unprocessed_count"] == 0
    assert (
        env["photos"] / "2026-12" / "a.jpg"
    ).read_bytes() == REMOTE_A
    entries = read_log(env)
    assert entries[-1]["event"] == "run_end"
    assert entries[-1]["reason"] == "session"


# ------------------------------------------------------------------
# B3 : stockage non conforme (montage/sonde en lecture seule).
# ------------------------------------------------------------------

def test_download_sync_022_readonly_scope_refused(
    tmp_path, monkeypatch
):
    """B3 : perimetre photographique non inscriptible : refuse par
    erreur normalisee avant toute session Amazon."""
    env, md5_a, _, state = prepare(tmp_path, monkeypatch)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    env["photos"].chmod(0o555)
    try:
        with pytest.raises(dsc.ConsoleFailure) as exc_info:
            run_sync(env, request)
    finally:
        env["photos"].chmod(0o755)

    assert exc_info.value.code == dsc.DISK
    assert state["instances"] == 0
    assert not (env["photos"] / "2026-12").exists()


# ------------------------------------------------------------------
# B4 : journal existant non regular, symbolique ou mal protege.
# ------------------------------------------------------------------

def _make_log_0644(env):
    path = env["data"] / dsc.LOG_NAME
    path.write_text("")
    path.chmod(0o644)


def _make_log_symlink(env):
    path = env["data"] / dsc.LOG_NAME
    target = env["data"] / "outside.log"
    target.write_text("")
    target.chmod(0o600)
    path.symlink_to(target)


def _make_log_directory(env):
    (env["data"] / dsc.LOG_NAME).mkdir()


@pytest.mark.parametrize(
    "prepare_log",
    [_make_log_0644, _make_log_symlink, _make_log_directory],
    ids=["permissions-0644", "lien-symbolique", "repertoire"],
)
def test_download_sync_023_invalid_journal_refused(
    tmp_path, monkeypatch, prepare_log
):
    """B4 : journal existant non regular, symbolique ou insuffisamment
    protege : refuse avant tout transfert, sans session Amazon."""
    env, md5_a, _, state = prepare(tmp_path, monkeypatch)
    prepare_log(env)
    request = make_request(
        env, "unit", content={"md5": md5_a, "size": len(REMOTE_A)}
    )
    with pytest.raises(dsc.ConsoleFailure) as exc_info:
        run_sync(env, request)

    assert exc_info.value.code == dsc.SUSPENDED
    assert state["instances"] == 0
    assert not (env["photos"] / "2026-12").exists()


# ------------------------------------------------------------------
# FIX01 (recette reelle R01) : plan valide contenant simultane-
# ment une ligne DOWNLOAD et une ligne REVIEW_INVALID_CONTENT de
# zero octet ; volumes et comptages du CSV exactement au manifeste.
# ------------------------------------------------------------------


def _build_mixed_volume_plan(tmp_path, volume_overrides=None):
    """Plan synthetique : une ligne DOWNLOAD (taille > 0) et une
    ligne REVIEW_INVALID_CONTENT de zero octet ; manifeste et
    pointeur auto-coherents. Retourne (data, pointer)."""
    data = tmp_path / "data"
    plan_id = "20261220T000000000000Z-0123456789abcdef"
    directory = data / "sync-plans" / plan_id
    directory.mkdir(parents=True)
    md5_download = hashlib.md5(REMOTE_A).hexdigest()
    md5_invalid = hashlib.md5(b"contenu-invalide").hexdigest()
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=dsc.CSV_DELIMITER)
    writer.writerow(dsc.PLAN_COLUMNS)
    writer.writerow([
        "DOWNLOAD", md5_download, str(len(REMOTE_A)),
        "a.jpg", "2026-12-01T00:00:00+00:00",
        "/local/a.jpg", "amazon-9",
    ])
    writer.writerow([
        "REVIEW_INVALID_CONTENT", md5_invalid, "0",
        "corrupt.bin", "", "/local/corrupt.bin", "",
    ])
    csv_bytes = buffer.getvalue().encode("utf-8")
    (directory / "plan.csv").write_bytes(csv_bytes)
    digest = dsc.plan_digest(csv_bytes)
    volumes = {
        "DOWNLOAD": len(REMOTE_A),
        "REVIEW_INVALID_CONTENT": 0,
    }
    volumes.update(volume_overrides or {})
    manifest = {
        "contract_version": 1,
        "plan_id": plan_id,
        "generated_at": iso_now(),
        "engine_revision": "87e35d7",
        "local_scan_id": 1,
        "local_finished_at": iso_now(),
        "amazon_publication_id": 1,
        "amazon_published_at": iso_now(),
        "heritage_refresh_id": 1,
        "heritage_finished_at": iso_now(),
        "qualified": True,
        "qualified_for_absence": False,
        "plan_digest": digest,
        "row_count": 2,
        "actions": {"DOWNLOAD": 1, "REVIEW_INVALID_CONTENT": 1},
        "volumes_octets": volumes,
        "business_fingerprint": "0" * 64,
        "expires_at": "2999-12-31T00:00:00+00:00",
    }
    (directory / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True)
    )
    pointer = {
        "plan_id": plan_id,
        "plan_digest": digest,
        "generated_at": iso_now(),
    }
    return data, pointer


def test_download_sync_024_download_and_zero_byte_invalid_content(
    tmp_path
):
    """FIX01 recette R01 : plan valide avec une ligne DOWNLOAD et
    une ligne REVIEW_INVALID_CONTENT de zero octet : la
    qualification accepte le plan et ne retient que le DOWNLOAD.
    """
    data, pointer = _build_mixed_volume_plan(tmp_path)
    manifest, downloads = dsc._qualify_manifest(data, pointer)
    assert manifest["volumes_octets"]["REVIEW_INVALID_CONTENT"] == 0
    assert len(downloads) == 1
    assert downloads[0]["amazon_id"] == "amazon-9"
    assert downloads[0]["size"] == len(REMOTE_A)


def test_download_sync_025_underestimated_volume_still_refused(
    tmp_path
):
    """FIX01 : la protection contre un volume manifeste sous-evalue
    reste operationnelle : refus normalise."""
    data, pointer = _build_mixed_volume_plan(
        tmp_path, {"DOWNLOAD": len(REMOTE_A) - 1}
    )
    with pytest.raises(dsc.ConsoleFailure) as exc_info:
        dsc._qualify_manifest(data, pointer)
    assert exc_info.value.code == dsc.PLAN_REFUSED
    assert "Manifest volumes inconsistent" in str(exc_info.value)
