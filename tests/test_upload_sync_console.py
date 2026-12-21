"""Console UPLOAD_SYNC qualifiee (L6-07-M01).

Fixtures 100 % temporaires et synthetiques ; aucune base ni photo
reelle, aucun appel Amazon, aucun televersement reel. Client
d'upload facture, plan qualifie publie par plan_sync sur des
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

import plan_sync_console as psconsole
import upload_sync_console as usc

from test_download_sync_console import (
    RecordingProgress,
    add_remote_content,
    write_anchor,
)
from test_plan_sync_console import (
    add_remote,
    add_upload,
    build_env,
    db_hashes,
    insert_arbitration,
    observe_remote,
    publish_remote,
    seed_proof,
    simulate_local_absence,
)

from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import (
    AuthenticationError,
    IntegrityError,
    NotFoundError,
    ProtocolError,
    UploadUncertainError,
    TransientError,
)
from refresh_heritage_console import ConsoleFailure


PAYLOAD_A = b"contenu photo a synthetique"
PAYLOAD_C = b"contenu photo c synthetique plus long"
COMMON = b"contenu photo b commun"
REMOTE_X = b"contenu distant distinct r"
COLLISION = b"contenu distant distinct collide"

TERMINAL_FIELDS = {
    "version", "operation", "status", "plan_id", "plan_digest",
    "mode", "selected_count", "uploaded_count",
    "already_present_count", "refused_count", "failed_count",
    "uncertain_count", "unprocessed_count", "transferred_bytes",
    "finished_at", "error_code",
}

CLOSED_ERROR_CODES = {
    "ENGINE_BUSY",
    "ENGINE_PRECONDITION_FAILED",
    "LOCAL_DISK_UNAVAILABLE",
    "UPLOAD_SYNC_REQUEST_INVALID",
    "UPLOAD_SYNC_CONFIRMATION_REQUIRED",
    "UPLOAD_SYNC_PLAN_REFUSED",
    "PLAN_SOURCE_STALE",
    "PLAN_SOURCE_INCONSISTENT",
    "PLAN_HERITAGE_INCONSISTENT",
    "UPLOAD_SYNC_SUSPENDED",
    "UPLOAD_SYNC_INCOMPLETE",
    "ENGINE_RESULT_UNKNOWN",
}


def default_files():
    return {
        "a.jpg": PAYLOAD_A,
        "b.jpg": COMMON,
        "c.jpg": PAYLOAD_C,
    }


def build_upload_env(tmp_path, monkeypatch, files=None,
                     remote_only=False, expected_uploads=2,
                     **env_kwargs):
    """Environnement synthetique avec plan qualifie publie.

    b.jpg commun local/Amazon (amazon-1) ; a.jpg et c.jpg locaux
    uniquement. remote_only=False : plan attendu, deux UPLOAD ;
    remote_only=True ajoute un contenu distant supplementaire
    (amazon-2) avant publication.
    """
    files = default_files() if files is None else files
    env = build_env(tmp_path, monkeypatch, files=files, **env_kwargs)
    add_remote(env, "amazon-1", "b.jpg")
    observe_remote(env, "amazon-1", "b.jpg")
    if remote_only:
        add_remote_content(env, "amazon-2", "r.jpg", REMOTE_X)
    publish_remote(env)
    seed_proof(env)
    report = psconsole.plan_sync(
        env["data"], env["config"], lambda *args, **kwargs: None
    )
    assert report["status"] == "OK"
    assert report["actions"]["UPLOAD"] == expected_uploads
    monkeypatch.setattr(usc, "DATA", env["data"])
    monkeypatch.setattr(usc, "CONFIG", env["config"])
    write_anchor(env)
    return env, report


def remote_item(env, amazon_id, filename=None, payload=None,
                name=None, md5=None, owner="owner-1"):
    """Actif distant synthetique pour le client facture."""
    if payload is None:
        payload = (env["photos"] / filename).read_bytes()
    md5 = md5 or hashlib.md5(payload).hexdigest()
    return {
        "id": amazon_id,
        "ownerId": owner,
        "name": name if name is not None else (filename or ""),
        "contentProperties": {
            "md5": md5,
            "size": len(payload),
            "contentType": "image/jpeg",
        },
    }


class FakeUploadClient:
    """Client Amazon facture : aucun reseau, payloads synthetiques."""

    def __init__(self, items, owner_id="owner-1", auth_error=None,
                 upload_error=None, count_override=None):
        self.items = [dict(item) for item in items]
        self.owner_id = owner_id
        self.auth_error = auth_error
        self.upload_error = upload_error
        self.count_override = count_override
        self.owner = None
        self.posts = []
        self.search_limits = []
        self.nodes_requested = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def authenticate(self):
        if self.auth_error is not None:
            raise self.auth_error
        return "root-id"

    def _get(self, path, params=None):
        return {"data": [{"id": "root-id", "ownerId": self.owner_id}]}

    def search(self, offset=0, limit=200):
        self.search_limits.append(limit)
        total = (
            len(self.items)
            if self.count_override is None else self.count_override
        )
        return {
            "data": self.items[offset:offset + limit],
            "count": total,
        }

    def get_node(self, amazon_id):
        self.nodes_requested.append(amazon_id)
        for item in self.items:
            if item["id"] == amazon_id:
                return item
        raise NotFoundError(f"Objet {amazon_id} introuvable")

    def upload(self, path, *, execute=False, remote_name=None,
               expected_md5=None, expected_size=None):
        assert execute
        name = remote_name or Path(path).name
        if any(
            item["name"].casefold() == name.casefold()
            for item in self.items
        ):
            # Preuve de non-ecrasement : jamais de meme nom distant.
            raise ProtocolError("Nom distant deja pris")
        if self.upload_error is not None:
            raise self.upload_error
        payload = Path(path).read_bytes()
        md5 = hashlib.md5(payload).hexdigest()
        # F01 : meme contrat que le vrai client — comparaison de
        # l'identite confirmee aux octets lus, avant tout POST.
        if expected_md5 is not None and md5 != expected_md5.lower():
            raise IntegrityError("Contenu divergent avant envoi")
        if expected_size is not None and len(payload) != expected_size:
            raise IntegrityError("Contenu divergent avant envoi")
        amazon_id = f"amazon-{len(self.items) + 1}"
        self.items.append({
            "id": amazon_id,
            "ownerId": self.owner_id,
            "name": name,
            "contentProperties": {
                "md5": md5,
                "size": len(payload),
                "contentType": "image/jpeg",
            },
        })
        self.posts.append({"name": name, "md5": md5, "size": len(payload)})
        return {"status": "uploaded", "amazon_id": amazon_id}


def install_client(monkeypatch, env, items=None, **options):
    state = {"instances": 0, "client": None}
    if items is None:
        items = [remote_item(env, "amazon-1", "b.jpg")]

    def factory(headless=True):
        state["instances"] += 1
        client = FakeUploadClient(items, **options)
        state["client"] = client
        return client

    monkeypatch.setattr(usc, "BrowserUploadClient", factory)
    # Pause inter-televersements neutree pour la qualification.
    monkeypatch.setattr(usc, "UPLOAD_PAUSE_SECONDS", 0)
    return state


def plan_uploads(env):
    pointer = json.loads(
        (env["data"] / "sync-plans" / "current.json").read_text()
    )
    raw = (
        env["data"] / "sync-plans" / pointer["plan_id"] / "plan.csv"
    ).read_bytes()
    rows = list(csv.reader(
        io.StringIO(raw.decode("utf-8"), newline=""), delimiter=";"
    ))
    uploads = [
        row for row in rows[1:]
        if row[0] == "UPLOAD" and int(row[2]) > 0
    ]
    return pointer, uploads


def make_request(env, mode="batch", content=None, **overrides):
    pointer, uploads = plan_uploads(env)
    request = {
        "plan_id": pointer["plan_id"],
        "plan_digest": pointer["plan_digest"],
        "mode": mode,
        "confirmed_count": len(uploads),
        "confirmed_bytes": sum(int(row[2]) for row in uploads),
        "confirm": True,
    }
    if mode == "unit":
        assert content is not None
        request["content"] = content
        request["confirmed_count"] = 1
        request["confirmed_bytes"] = content["size"]
    request.update(overrides)
    return request


def run_sync(env, request):
    progress = RecordingProgress()
    report = usc.upload_sync(
        env["data"], env["config"],
        usc._validate_request(request), progress,
    )
    return report, progress


def read_log(env):
    path = env["data"] / usc.LOG_NAME
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return [
        json.loads(line)
        for line in path.read_text().splitlines() if line.strip()
    ]


def journal_rows(env):
    with closing(sqlite3.connect(env["data"] / "uploads.db")) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT * FROM uploads ORDER BY id"
        )]


def assert_contract(report):
    assert set(report) == TERMINAL_FIELDS
    assert report["version"] == 1
    assert report["operation"] == "UPLOAD_SYNC"
    selected = report["selected_count"]
    assert selected == (
        report["uploaded_count"]
        + report["already_present_count"]
        + report["refused_count"]
        + report["failed_count"]
        + report["uncertain_count"]
        + report["unprocessed_count"]
    )
    if report["error_code"] is not None:
        assert report["error_code"] in CLOSED_ERROR_CODES
    assert len(json.dumps(report).encode()) <= 4096


# ------------------------------------------------------------------
# 1. Lot complet : televersement integral, journaux et tracabilite.
# ------------------------------------------------------------------

def test_upload_sync_001_batch_uploads_all(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    hashes_before = db_hashes(env)
    request = make_request(env)

    report, progress = run_sync(env, request)

    assert_contract(report)
    assert report["status"] == "OK"
    assert report["mode"] == "batch"
    assert report["selected_count"] == 2
    assert report["uploaded_count"] == 2
    assert report["already_present_count"] == 0
    assert report["refused_count"] == 0
    assert report["failed_count"] == 0
    assert report["uncertain_count"] == 0
    assert report["unprocessed_count"] == 0
    assert report["transferred_bytes"] == len(PAYLOAD_A) + len(PAYLOAD_C)
    assert report["error_code"] is None
    assert report["finished_at"] is not None

    client = state["client"]
    assert state["instances"] == 1
    assert {post["name"] for post in client.posts} == {"a.jpg", "c.jpg"}
    assert all(
        post["md5"] == hashlib.md5(
            PAYLOAD_A if post["name"] == "a.jpg" else PAYLOAD_C
        ).hexdigest()
        for post in client.posts
    )
    # Une seule collecte distante paginee par execution normale.
    assert client.search_limits.count(200) == 1

    rows = journal_rows(env)
    by_md5 = {row["md5"]: row for row in rows}
    for filename, payload in (("a.jpg", PAYLOAD_A), ("c.jpg", PAYLOAD_C)):
        row = by_md5[hashlib.md5(payload).hexdigest()]
        assert row["status"] == "DONE"
        assert row["amazon_id"]
        assert row["remote_name"] == filename

    # Aucun inventaire ni patrimoine modifie pendant l'execution.
    assert db_hashes(env) == hashes_before

    # Tracabilite privee : une entree par contenu, journal 0600.
    entries = read_log(env)
    assert [entry["event"] for entry in entries] == [
        "run_start", "item", "item", "run_end",
    ]
    assert {entry["outcome"] for entry in entries[1:3]} == {"uploaded"}
    assert entries[3]["status"] == "OK"
    assert entries[3]["error_code"] is None
    log_text = (env["data"] / usc.LOG_NAME).read_text()
    assert str(env["photos"]) not in log_text

    # Progression reelle : un rapport par contenu traite, distinct
    # de la progression de la collecte distante (F04).
    upload_reports = [
        entry for entry in progress.reports
        if entry[2].get("phase") == "upload"
    ]
    assert [
        processed for processed, _, _ in upload_reports
    ] == [1, 2]
    assert upload_reports[-1][2]["uploaded"] == 2


# ------------------------------------------------------------------
# 2. Mode unitaire.
# ------------------------------------------------------------------

def test_upload_sync_002_unit_upload(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    request = make_request(
        env, "unit",
        content={
            "md5": hashlib.md5(PAYLOAD_A).hexdigest(),
            "size": len(PAYLOAD_A),
        },
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "OK"
    assert report["mode"] == "unit"
    assert report["selected_count"] == 1
    assert report["uploaded_count"] == 1
    assert report["transferred_bytes"] == len(PAYLOAD_A)
    assert [post["name"] for post in state["client"].posts] == ["a.jpg"]


# ------------------------------------------------------------------
# 3. Demandes invalides et confirmation explicite.
# ------------------------------------------------------------------

def run_main(env, monkeypatch, request, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    code = usc.main([])
    captured = capsys.readouterr()
    lines = [
        line for line in captured.out.splitlines() if line.strip()
    ]
    assert len(lines) == 1
    return code, json.loads(lines[0])


def test_upload_sync_003_invalid_request(tmp_path, monkeypatch, capsys):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    request = make_request(env)

    unknown = dict(request, unexpected=True)
    code, report = run_main(env, monkeypatch, unknown, capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "UPLOAD_SYNC_REQUEST_INVALID"

    unconfirmed = dict(request, confirm=False)
    code, report = run_main(env, monkeypatch, unconfirmed, capsys)
    assert code == 1
    assert report["error_code"] == "UPLOAD_SYNC_CONFIRMATION_REQUIRED"

    assert state["instances"] == 0


def test_upload_sync_003b_unit_content_required(
    tmp_path, monkeypatch, capsys
):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    install_client(monkeypatch, env)
    pointer, uploads = plan_uploads(env)
    request = {
        "plan_id": pointer["plan_id"],
        "plan_digest": pointer["plan_digest"],
        "mode": "unit",
        "confirmed_count": 1,
        "confirmed_bytes": int(uploads[0][2]),
        "confirm": True,
    }
    code, report = run_main(env, monkeypatch, request, capsys)
    assert code == 1
    assert report["error_code"] == "UPLOAD_SYNC_REQUEST_INVALID"


# ------------------------------------------------------------------
# 4. Plans perimes, expires et alteres : refus, jamais execution.
# ------------------------------------------------------------------

def test_upload_sync_004_plan_refusals(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)

    # Plan qui n'est plus le pointeur courant.
    request = make_request(env)
    request["plan_digest"] = "0" * 64
    with pytest.raises(ConsoleFailure) as excinfo:
        run_sync(env, request)
    assert excinfo.value.code == usc.PLAN_REFUSED

    # Plan expire.
    pointer, _ = plan_uploads(env)
    manifest_path = (
        env["data"] / "sync-plans" / pointer["plan_id"] / "manifest.json"
    )
    manifest = json.loads(manifest_path.read_text())
    manifest["expires_at"] = "2020-01-01T00:00:00+00:00"
    manifest_path.write_text(json.dumps(manifest))
    request = make_request(env)
    with pytest.raises(ConsoleFailure) as excinfo:
        run_sync(env, request)
    assert excinfo.value.code == usc.PLAN_REFUSED

    assert state["instances"] == 0


def test_upload_sync_004b_plan_csv_altered(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    install_client(monkeypatch, env)
    pointer, _ = plan_uploads(env)
    csv_path = (
        env["data"] / "sync-plans" / pointer["plan_id"] / "plan.csv"
    )
    csv_path.write_bytes(csv_path.read_bytes().replace(
        b"a.jpg", b"z.jpg", 1
    ))
    request = make_request(env)
    with pytest.raises(ConsoleFailure) as excinfo:
        run_sync(env, request)
    assert excinfo.value.code == usc.PLAN_REFUSED


def test_upload_sync_004c_journal_write_invalidates_plan(
    tmp_path, monkeypatch
):
    """Une ecriture dans uploads.db modifie l'empreinte metier :
    le plan anterieur devient non reutilisable (PLAN_REFUSED),
    sans aucune session Amazon."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    add_upload(env, "uploads.db", "a.jpg", "PENDING")
    request = make_request(env)
    with pytest.raises(ConsoleFailure) as excinfo:
        run_sync(env, request)
    assert excinfo.value.code == usc.PLAN_REFUSED
    assert state["instances"] == 0


# ------------------------------------------------------------------
# 5. Formats et tailles non pris en charge : refus individuel trace.
# ------------------------------------------------------------------

def test_upload_sync_005_unsupported_format_refused(
    tmp_path, monkeypatch
):
    files = default_files()
    files["d.cr2"] = b"CR2 synthetique" * 4
    env, _ = build_upload_env(
        tmp_path, monkeypatch, files=files,
        expected_uploads=3,
        photo_extensions=[".jpg", ".cr2"],
    )
    state = install_client(monkeypatch, env)
    request = make_request(env)
    report, _ = run_sync(env, request)

    assert_contract(report)
    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.INCOMPLETE
    assert report["selected_count"] == 3
    assert report["refused_count"] == 1
    assert report["uploaded_count"] == 2
    assert report["unprocessed_count"] == 0

    posts = {post["name"] for post in state["client"].posts}
    assert "d.cr2" not in posts
    entries = read_log(env)
    refusals = [
        entry for entry in entries
        if entry.get("outcome") == "refused"
    ]
    assert len(refusals) == 1
    assert refusals[0]["detail"] == "unsupported_format"


def test_upload_sync_006_oversize_refused(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    monkeypatch.setattr(usc, "MAX_UPLOAD_BYTES", len(PAYLOAD_C) - 1)
    request = make_request(env)
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.INCOMPLETE
    assert report["refused_count"] == 1
    assert report["uploaded_count"] == 1
    entries = read_log(env)
    refusals = [
        entry for entry in entries
        if entry.get("outcome") == "refused"
    ]
    assert refusals[0]["detail"] == "unsupported_size"
    assert "c.jpg" not in {
        post["name"] for post in state["client"].posts
    }


# ------------------------------------------------------------------
# 6. Fichier local modifie apres qualification : echec isole.
# ------------------------------------------------------------------

def test_upload_sync_007_local_file_changed_failed(
    tmp_path, monkeypatch
):
    """Fichier modifie apres qualification : l'integrite locale est
    revérifiee avant tout enqueue ; echec isole, sans POST."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    original_execute = usc._execute

    def execute_after_modification(*args, **kwargs):
        # Modification sitree entre qualification et lecture.
        (env["photos"] / "a.jpg").write_bytes(b"contenu remplace")
        return original_execute(*args, **kwargs)

    monkeypatch.setattr(usc, "_execute", execute_after_modification)
    request = make_request(env)
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.INCOMPLETE
    assert report["failed_count"] == 1
    assert report["uploaded_count"] == 1
    assert report["unprocessed_count"] == 0

    posts = {post["name"] for post in state["client"].posts}
    assert posts == {"c.jpg"}
    entries = read_log(env)
    failures = [
        entry for entry in entries
        if entry.get("outcome") == "failed"
    ]
    assert len(failures) == 1
    assert failures[0]["detail"] == "local_file_unavailable"


# ------------------------------------------------------------------
# 7. Contenu deja distant : jamais de re-envoi.
# ------------------------------------------------------------------

def test_upload_sync_008_already_present_remote(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    items = [
        remote_item(env, "amazon-1", "b.jpg"),
        remote_item(env, "amazon-9", payload=PAYLOAD_A, name="a.jpg"),
    ]
    state = install_client(monkeypatch, env, items=items)
    request = make_request(env)
    report, _ = run_sync(env, request)

    assert report["status"] == "OK"
    assert report["already_present_count"] == 1
    assert report["uploaded_count"] == 1
    # transferred_bytes : octets reellement televerses uniquement.
    assert report["transferred_bytes"] == len(PAYLOAD_C)
    assert [post["name"] for post in state["client"].posts] == ["c.jpg"]


# ------------------------------------------------------------------
# 8. Collision de nom : renommage deterministe, jamais d'ecrasement.
# ------------------------------------------------------------------

def test_upload_sync_009_collision_renamed(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    items = [
        remote_item(env, "amazon-1", "b.jpg"),
        remote_item(
            env, "amazon-9", payload=COLLISION, name="a.jpg"
        ),
    ]
    state = install_client(monkeypatch, env, items=items)
    request = make_request(env)
    report, _ = run_sync(env, request)

    md5_a = hashlib.md5(PAYLOAD_A).hexdigest()
    expected_name = f"a_{md5_a}.jpg"
    assert report["status"] == "OK"
    assert report["uploaded_count"] == 2
    names = {post["name"] for post in state["client"].posts}
    assert names == {expected_name, "c.jpg"}

    # Contenu distant preexistant intact (non-ecrasement).
    client_item = next(
        item for item in state["client"].items
        if item["id"] == "amazon-9"
    )
    assert client_item["contentProperties"]["md5"] == hashlib.md5(
        COLLISION
    ).hexdigest()

    row = next(
        entry for entry in journal_rows(env)
        if entry["md5"] == md5_a
    )
    assert row["remote_name"] == expected_name


# ------------------------------------------------------------------
# 9. Creation distante incertaine : suspension prudente, sans rejeu.
# ------------------------------------------------------------------

def test_upload_sync_010_uncertain_suspends(tmp_path, monkeypatch):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(
        monkeypatch, env,
        upload_error=UploadUncertainError("Resultat incertain"),
    )
    request = make_request(
        env, "unit",
        content={
            "md5": hashlib.md5(PAYLOAD_A).hexdigest(),
            "size": len(PAYLOAD_A),
        },
    )
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["selected_count"] == 1
    assert report["uncertain_count"] == 1
    assert report["unprocessed_count"] == 0

    entries = read_log(env)
    assert entries[-1]["event"] == "run_end"
    assert entries[-1]["reason"] == "upload_uncertain"
    row = journal_rows(env)[0]
    assert row["status"] == "UNCERTAIN"


# ------------------------------------------------------------------
# 10. Collecte distante incomplete ou divergente : suspension.
# ------------------------------------------------------------------

def test_upload_sync_011_incomplete_inventory_suspends(
    tmp_path, monkeypatch
):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env, count_override=5)
    request = make_request(env)
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["selected_count"] == 2
    assert report["unprocessed_count"] == 2
    assert state["client"].posts == []
    entries = read_log(env)
    assert entries[-1]["reason"] == "remote_inventory"


def test_upload_sync_012_known_ids_divergence(
    tmp_path, monkeypatch
):
    """Objet deja publie absent de la collecte distante : divergence,
    suspension, aucun televersement."""
    env, _ = build_upload_env(tmp_path, monkeypatch, remote_only=True)
    state = install_client(monkeypatch, env)
    request = make_request(env)
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["unprocessed_count"] == 2
    assert state["client"].posts == []
    entries = read_log(env)
    assert entries[-1]["reason"] == "remote_divergence"


def test_upload_sync_013_identity_mismatch_suspends(
    tmp_path, monkeypatch
):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env, owner_id="owner-2")
    request = make_request(env)
    report, _ = run_sync(env, request)

    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["unprocessed_count"] == 2
    assert state["client"].posts == []
    entries = read_log(env)
    assert entries[-1]["reason"] == "identity"


# ------------------------------------------------------------------
# 11. Verrous moteur : occupation = ENGINE_BUSY, aucune execution.
# ------------------------------------------------------------------

def test_upload_sync_014_engine_busy(tmp_path, monkeypatch, capsys):
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    request = make_request(env)
    with execution_lock(env["data"] / "inventory.lock"):
        code, report = run_main(env, monkeypatch, request, capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "ENGINE_BUSY"
    assert state["instances"] == 0


# ------------------------------------------------------------------
# L6-07-M01-FIX01 : corrections de revue independante.
# ------------------------------------------------------------------

def unit_request_a(env):
    return make_request(
        env, "unit",
        content={
            "md5": hashlib.md5(PAYLOAD_A).hexdigest(),
            "size": len(PAYLOAD_A),
        },
    )


def test_upload_sync_015_pending_suspension_consistent(
    tmp_path, monkeypatch
):
    """F02 (reproduction) : un etat non concluant (PENDING apres
    lookup indisponible) suspend sans casser la coherence du
    bilan ; le contenu reste non traite, jamais compte ailleurs."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)

    def unavailable(*args, **kwargs):
        raise TransientError("Recherche distante indisponible")

    monkeypatch.setattr(
        usc.upload_flow, "check_propagation", unavailable
    )
    report, _ = run_sync(env, unit_request_a(env))

    assert_contract(report)
    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["selected_count"] == 1
    assert report["unprocessed_count"] == 1
    assert report["uploaded_count"] == 0
    assert report["uncertain_count"] == 0
    assert state["client"].posts == []
    entries = read_log(env)
    assert entries[-1]["reason"] == "upload_state"
    row = journal_rows(env)[0]
    assert row["status"] == "PENDING"


def test_upload_sync_016_done_then_session_error_counted(
    tmp_path, monkeypatch
):
    """F02 (reproduction) : erreur de verification apres DONE —
    l'ecriture etablie est comptabilisee et tracee avant la
    suspension ulterieure."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    install_client(monkeypatch, env)
    factory = usc.BrowserUploadClient

    def factory_flaky(headless=True):
        client = factory(headless)
        original = client.get_node
        calls = {"n": 0}

        def flaky(amazon_id):
            calls["n"] += 1
            if calls["n"] == 2:
                # Premier appel : verification du gestionnaire ;
                # deuxieme : verification console post-DONE.
                raise TransientError("Verification indisponible")
            return original(amazon_id)

        client.get_node = flaky
        return client

    monkeypatch.setattr(
        usc, "BrowserUploadClient", factory_flaky
    )
    report, _ = run_sync(env, unit_request_a(env))

    assert_contract(report)
    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["selected_count"] == 1
    assert report["uploaded_count"] == 1
    assert report["transferred_bytes"] == len(PAYLOAD_A)
    assert report["unprocessed_count"] == 0
    entries = read_log(env)
    assert entries[-1]["reason"] == "session"
    items = [
        entry for entry in entries
        if entry.get("event") == "item"
    ]
    assert items[0]["outcome"] == "uploaded"
    row = journal_rows(env)[0]
    assert row["status"] == "DONE"


def test_upload_sync_017_auth_after_checkpoint_counted(
    tmp_path, monkeypatch
):
    """F02 (reproduction) : AuthenticationError apres le
    checkpoint UPLOADING — la creation potentielle non confirmee
    apparait incertaine au bilan, jamais comme non traitee."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(
        monkeypatch, env,
        upload_error=AuthenticationError("Session expiree"),
    )
    report, _ = run_sync(env, unit_request_a(env))

    assert_contract(report)
    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["selected_count"] == 1
    assert report["uncertain_count"] == 1
    assert report["unprocessed_count"] == 0
    entries = read_log(env)
    assert entries[-1]["reason"] == "authentication"
    row = journal_rows(env)[0]
    assert row["status"] == "UNCERTAIN"


def test_upload_sync_018_previous_uncertain_blocks(
    tmp_path, monkeypatch
):
    """F03 : upload anterieur non resolu — aucune nouvelle ecriture
    ni aucun POST, meme apres recover() ; blocage historique
    preserve."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    original_execute = usc._execute

    def execute_with_previous(*args, **kwargs):
        # Upload anterieur laisse non resolu dans le journal.
        add_upload(env, "uploads.db", "b.jpg", "UNCERTAIN")
        return original_execute(*args, **kwargs)

    monkeypatch.setattr(
        usc, "_execute", execute_with_previous
    )
    report, _ = run_sync(env, unit_request_a(env))

    assert_contract(report)
    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["selected_count"] == 1
    assert report["unprocessed_count"] == 1
    assert state["client"].posts == []
    rows = journal_rows(env)
    assert [row["status"] for row in rows] == ["UNCERTAIN"]
    entries = read_log(env)
    assert not [
        entry for entry in entries
        if entry.get("event") == "item"
    ]


def test_upload_sync_019_remote_inventory_progress(
    tmp_path, monkeypatch
):
    """F04 : la progression de la collecte distante est distincte
    de celle des televersements ; aucun melange des compteurs."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    install_client(monkeypatch, env)
    report, progress = run_sync(env, make_request(env))

    assert report["status"] == "OK"

    inventory_reports = [
        entry for entry in progress.reports
        if entry[2].get("phase") == "remote_inventory"
    ]
    upload_reports = [
        entry for entry in progress.reports
        if entry[2].get("phase") == "upload"
    ]
    assert inventory_reports
    assert upload_reports

    for processed, total, counters in inventory_reports:
        # Objets Amazon collectes : jamais de compteurs d'upload.
        assert "uploaded" not in counters
        assert "transferred_bytes" not in counters
        assert total == 1
    for processed, total, counters in upload_reports:
        assert total == 2


# ------------------------------------------------------------------
# 20. Regression R01 (FIX04) : le plan publie avec un arbitrage
#     patrimonial applicable est correctement requalifie.
# ------------------------------------------------------------------


def test_upload_sync_020_plan_with_applicable_arbitration(
    tmp_path, monkeypatch
):
    """R01 : c.jpg disparu des deux cotes avec une decision
    ACCEPT_DISAPPEARANCE applicable. L'empreinte metier du plan
    doit etre recalculee avec les triplets
    observations["arbitration_entries"] ; avec le mapping de
    decisions (cles d'identite), la qualification echouait a tort
    avec UPLOAD_SYNC_PLAN_REFUSED.
    """
    env = build_env(tmp_path, monkeypatch, files=default_files())
    add_remote(env, "amazon-1", "b.jpg")
    observe_remote(env, "amazon-1", "b.jpg")
    publish_remote(env)
    simulate_local_absence(env, "c.jpg")
    insert_arbitration(
        env, "c.jpg", "ACCEPT_DISAPPEARANCE",
        situation="BOTH_ABSENT",
    )
    seed_proof(env)
    plan_report = psconsole.plan_sync(
        env["data"], env["config"], lambda *args, **kwargs: None
    )
    assert plan_report["status"] == "OK"
    assert plan_report["actions"] == {
        "COMMON": 1,
        "ACCEPTED_DISAPPEARANCE": 1,
        "UPLOAD": 1,
    }

    monkeypatch.setattr(usc, "DATA", env["data"])
    monkeypatch.setattr(usc, "CONFIG", env["config"])
    write_anchor(env)
    state = install_client(monkeypatch, env)
    hashes_before = db_hashes(env)

    report, _ = run_sync(env, make_request(env))

    assert_contract(report)
    assert report["status"] == "OK"
    assert report["error_code"] is None
    assert report["selected_count"] == 1
    assert report["uploaded_count"] == 1
    assert report["transferred_bytes"] == len(PAYLOAD_A)
    assert [post["name"] for post in state["client"].posts] == ["a.jpg"]
    # L'arbitrage ne modifie que le plan : aucun inventaire ni
    # patrimoine touche pendant l'execution.
    assert db_hashes(env) == hashes_before


# ------------------------------------------------------------------
# 21. Regression R01 (FIX05) : le parcours CLI redirige stdout et
#     stderr vers _Sink ; FullInventoryManager imprime chaque page
#     avec flush=True. Sans flush(), l'execution reelle etait
#     suspendue avec reason="technical" (AttributeError masque).
# ------------------------------------------------------------------


def test_upload_sync_021_cli_main_collect_flush(
    tmp_path, monkeypatch, capsys
):
    """Parcours CLI complet : redirection effective des sorties
    vers _Sink et veritable collecteur FullInventoryManager sur
    transport Amazon simule. Avant FIX05, le premier
    print(..., flush=True) de la collecte distante levait
    AttributeError sur _Sink ; l'exception etait masquee par le
    except Exception externe (reason "technical") et l'execution
    se suspendait sans transfert."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    request = make_request(env)

    code, report = run_main(env, monkeypatch, request, capsys)

    assert_contract(report)
    assert code == 0
    assert report["status"] == "OK"
    assert report["error_code"] is None
    assert report["selected_count"] == 2
    assert report["uploaded_count"] == 2
    assert report["transferred_bytes"] == len(PAYLOAD_A) + len(PAYLOAD_C)
    # Le veritable FullInventoryManager a collecte via le client
    # facture : la redirection _Sink n'a pas interrompu la phase.
    assert state["instances"] == 1
    assert state["client"].search_limits


# ------------------------------------------------------------------
# 14. FIX06 : interruption transitoire de la collecte distante.
# ------------------------------------------------------------------

def test_upload_sync_022_transient_collection_incident_crossed(
    tmp_path, monkeypatch
):
    """FIX06 : deux incidents transitoires sans delai impose sur
    les GET de collecte sont franchis par la reprise bornee au
    meme offset ; l'execution se termine sans aucun rejeu de POST
    (les deux televersements ont lieu une seule fois)."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    install_client(monkeypatch, env)
    factory = usc.BrowserUploadClient
    failures = {"n": 0}

    def factory_flaky(headless=True):
        client = factory(headless)
        original = client.search

        def flaky(offset=0, limit=200):
            if failures["n"] < 2:
                failures["n"] += 1
                raise TransientError("Temporary error: HTTP 503")
            return original(offset=offset, limit=limit)

        client.search = flaky
        return client

    monkeypatch.setattr(
        usc, "BrowserUploadClient", factory_flaky
    )
    report, _ = run_sync(env, make_request(env))

    assert_contract(report)
    assert report["status"] == "OK"
    assert report["error_code"] is None
    assert report["uploaded_count"] == 2
    assert failures["n"] == 2

    entries = read_log(env)
    assert entries[-1]["event"] == "run_end"
    assert entries[-1]["status"] == "OK"
    # Chemin nominal : aucune trace de suspension ajoutee.
    assert "detail" not in entries[-1]
    uploaded_items = [
        entry for entry in entries
        if entry["event"] == "item"
        and entry["outcome"] == "uploaded"
    ]
    assert len(uploaded_items) == 2


def test_upload_sync_023_transient_collection_exhaustion_traced(
    tmp_path, monkeypatch
):
    """FIX06 : incidents transitoires persistants au-dela du
    budget : suspension propre sur la collecte, tracabilite
    precise (categorie, dernier offset, tentatives), aucun
    televersement et aucun POST."""
    env, _ = build_upload_env(tmp_path, monkeypatch)
    state = install_client(monkeypatch, env)
    factory = usc.BrowserUploadClient

    def factory_flaky(headless=True):
        client = factory(headless)

        def always_fails(offset=0, limit=200):
            raise TransientError("Temporary error: HTTP 503")

        client.search = always_fails
        return client

    monkeypatch.setattr(
        usc, "BrowserUploadClient", factory_flaky
    )
    report, _ = run_sync(env, make_request(env))

    assert_contract(report)
    assert report["status"] == "FAIL"
    assert report["error_code"] == usc.SUSPENDED
    assert report["uploaded_count"] == 0
    assert report["unprocessed_count"] == 2
    assert state["client"].posts == []

    entries = read_log(env)
    assert entries[-1]["event"] == "run_end"
    assert entries[-1]["reason"] == "remote_inventory"
    assert entries[-1]["detail"] == {
        "category": "transient",
        "last_offset": 0,
        "attempts": usc.upload_flow.COLLECTION_MAX_ATTEMPTS,
    }
