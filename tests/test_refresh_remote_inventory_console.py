import fcntl
import json
import os
import sqlite3
import sys
import io
from contextlib import closing, redirect_stdout
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

import refresh_remote_inventory as engine
import refresh_remote_inventory_console as console

from amazon_sync.exceptions import (
    AuthenticationError,
    ProtocolError,
    TransientError,
)
from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.inventory_manager import InventoryManager
from amazon_sync.inventory_qualification import fingerprint
from test_full_inventory import FakeAmazon, asset

ROOT_ID = "root-test"
OWNER = "owner-test"


class ConsoleClient(FakeAmazon):

    def __init__(self, total=10, owner=OWNER):
        super().__init__(total=total)
        self.identity = (ROOT_ID, owner)
        for item in self.items:
            item["ownerId"] = owner
        self.enter_error = None
        self.search_error = None
        self.close_error = None
        self.limits = []

    def authenticate(self):
        return self.identity[0]

    def _get(self, endpoint, params):
        return {
            "data": [{
                "id": self.identity[0],
                "ownerId": self.identity[1],
            }]
        }

    def search(self, offset=0, limit=200):
        if self.search_error is not None:
            raise self.search_error
        self.limits.append(limit)
        return super().search(offset=offset, limit=limit)

    def __enter__(self):
        if self.enter_error is not None:
            raise self.enter_error
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        if self.close_error is not None:
            raise self.close_error


def write_anchor(tmp_path, identity=(ROOT_ID, OWNER)):

    anchor = {
        "version": 1,
        "account_fingerprint": fingerprint(identity),
        "owner_fingerprint": fingerprint(identity[1]),
    }
    path = tmp_path / "account-identity.json"
    path.write_text(json.dumps(anchor))
    path.chmod(0o600)
    return path


def build_reference(tmp_path, client, drop_last=True):

    build = tmp_path / "build"
    build.mkdir()
    path = build / "staging.db"

    with FullInventoryManager(
        client, path, page_size=2, delay=0
    ) as manager:

        with redirect_stdout(io.StringIO()):
            manager.run()

        reference = tmp_path / "amazon.db"

        with closing(sqlite3.connect(reference)) as db:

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
                db.execute(
                    "INSERT INTO scan_state VALUES (1,?,?,NULL,NULL,1)",
                    (kept, kept),
                )

    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)

    return reference


def run_console(monkeypatch, tmp_path, client):

    monkeypatch.setattr(engine, "DATA", tmp_path)
    monkeypatch.setattr(
        engine, "BrowserAmazonClient",
        lambda headless=False: client,
    )

    previous = os.umask(0o022)
    try:
        return console.main([])
    finally:
        os.umask(previous)


def test_235_publication_with_additions(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 0
    assert report["version"] == 1
    assert report["operation"] == "REMOTE_REFRESH"
    assert report["status"] == "OK"
    assert report["outcome"] == "PUBLISHED"
    assert report["identity_verified"] is True
    assert report["qualified"] is True
    assert report["published"] is True
    assert report["qualified_for_absence"] is False
    assert report["reference_count"] == 9
    assert report["observed_count"] == 10
    assert report["added"] == 1
    assert report["removed"] == 0
    assert report["modified"] == 0
    assert isinstance(report["publication_id"], int)
    assert isinstance(report["published_at"], str)
    assert isinstance(report["qualified_at"], str)
    assert report["error_code"] is None
    assert report["retry_after_seconds"] is None

    with closing(sqlite3.connect(tmp_path / "amazon.db")) as db:

        assets = db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]

        publications = db.execute(
            "SELECT COUNT(*) FROM publication_history"
        ).fetchone()[0]

        stored_published_at = db.execute(
            "SELECT published_at FROM publication_history "
            "WHERE publication_id=?",
            (report["publication_id"],),
        ).fetchone()[0]

    assert assets == 10
    assert publications == 1
    assert stored_published_at == report["published_at"]
    assert list((tmp_path / "backups").glob("*.db"))


def test_236_qualification_without_additions(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    write_anchor(tmp_path)
    reference = build_reference(tmp_path, client, drop_last=False)

    with closing(sqlite3.connect(reference)) as db:

        assets_before = db.execute(
            "SELECT * FROM assets ORDER BY amazon_id"
        ).fetchall()

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 0
    assert report["status"] == "OK"
    assert report["outcome"] == "NO_CHANGE"
    assert report["qualified"] is True
    # D36 : NO_CHANGE execute porte desormais une publication
    # persistante ; published/publication_id/published_at sont
    # renseignes, contrairement a l'ancien contrat.
    assert report["published"] is True
    assert report["added"] == 0
    assert report["removed"] == 0
    assert report["modified"] == 0
    assert report["reference_count"] == 10
    assert report["observed_count"] == 10
    assert type(report["publication_id"]) is int
    assert report["publication_id"] > 0
    assert isinstance(report["published_at"], str)
    assert isinstance(report["qualified_at"], str)
    assert report["error_code"] is None
    assert report["retry_after_seconds"] is None

    with closing(sqlite3.connect(reference)) as db:

        assets_after = db.execute(
            "SELECT * FROM assets ORDER BY amazon_id"
        ).fetchall()

        state = db.execute(
            "SELECT next_offset, expected_count "
            "FROM scan_state WHERE id=1"
        ).fetchone()

        publications = db.execute("""
            SELECT publication_id, previous_count, new_count,
                   observed_count, published_at
            FROM publication_history
        """).fetchall()

    # Assets integralement identiques avant/apres publication.
    assert assets_after == assets_before
    assert state == (10, 10)
    assert len(publications) == 1
    assert publications[0][0] == report["publication_id"]
    assert publications[0][1:4] == (10, 10, 10)
    assert publications[0][4] == report["published_at"]
    assert list((tmp_path / "backups").glob("*.db"))


def test_237_qualified_removal_published(
    tmp_path, monkeypatch, capsys
):

    """Disparition qualifiee : la ligne d'inventaire id-11 est
    retiree, la preuve persistante est enregistree, le contrat
    terminal reste strict."""

    client = ConsoleClient()
    write_anchor(tmp_path)
    reference = build_reference(tmp_path, client, drop_last=False)

    item = dict(asset(11), ownerId=OWNER)

    with closing(sqlite3.connect(reference)) as db:
        with db:
            db.execute(
                "INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?,?)",
                InventoryManager.normalize(item),
            )

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 0
    assert report["status"] == "OK"
    assert report["outcome"] == "PUBLISHED"
    assert report["identity_verified"] is True
    assert report["qualified"] is True
    assert report["published"] is True
    assert report["qualified_for_absence"] is False
    assert report["reference_count"] == 11
    assert report["observed_count"] == 10
    assert report["added"] == 0
    assert report["removed"] == 1
    assert report["modified"] == 0
    assert report["retry_after_seconds"] is None

    with closing(sqlite3.connect(reference)) as db:

        assets = db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]

        present = db.execute(
            "SELECT 1 FROM assets WHERE amazon_id='id-11'"
        ).fetchone()

        proof = db.execute("""
            SELECT publication_id, amazon_id, md5, size,
                   reason, qualified_at, evidence_id
            FROM absence_evidence
        """).fetchall()

    assert assets == 10
    assert present is None
    assert len(proof) == 1
    assert proof[0][0] == report["publication_id"]
    assert proof[0][1] == "id-11"
    assert proof[0][4] == "DISAPPEARED_FROM_QUALIFIED_INVENTORY"


def test_238_modification_refused(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    write_anchor(tmp_path)
    reference = build_reference(tmp_path, client, drop_last=False)

    with closing(sqlite3.connect(reference)) as db:

        raw = db.execute(
            "SELECT raw_json FROM assets WHERE amazon_id='id-5'"
        ).fetchone()[0]

        item = json.loads(raw)
        item["contentProperties"]["md5"] = "a" * 32

        with db:
            db.execute("DELETE FROM assets WHERE amazon_id='id-5'")
            db.execute(
                "INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?,?)",
                InventoryManager.normalize(item),
            )

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == "INVENTORY_INCONSISTENT"
    assert report["published"] is False
    assert report["retry_after_seconds"] is None

    with closing(sqlite3.connect(reference)) as db:

        md5 = db.execute(
            "SELECT md5 FROM assets WHERE amazon_id='id-5'"
        ).fetchone()[0]

    assert md5 == "a" * 32


INCIDENT_CASES = [
    (
        "auth_missing_header", "search",
        AuthenticationError("Missing session header"),
        "AUTH_REQUIRED",
    ),
    (
        "auth_http_401", "search",
        AuthenticationError("Access denied: HTTP 401"),
        "AUTH_REQUIRED",
    ),
    (
        "auth_http_403", "search",
        AuthenticationError("Access denied: HTTP 403"),
        "AUTH_REQUIRED",
    ),
    (
        "auth_profile_missing", "enter",
        AuthenticationError("Browser profile missing"),
        "AUTH_REQUIRED",
    ),
    (
        "auth_unproven", "search",
        AuthenticationError("Session expired"),
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "transient_unmapped", "search",
        TransientError("Temporary error: HTTP 500"),
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "protocol_unmapped", "search",
        ProtocolError("Unexpected protocol answer"),
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "rate_limited", "search",
        TransientError("Temporary error: HTTP 429"),
        "REMOTE_RATE_LIMITED",
    ),
    (
        "transient_http_503", "search",
        TransientError("Temporary error: HTTP 503"),
        "REMOTE_TRANSIENT",
    ),
    (
        "account_owner_other", "identity",
        "owner-other",
        "ACCOUNT_MISMATCH",
    ),
    (
        "account_item_owner", "item_owner",
        "owner-x",
        "ACCOUNT_MISMATCH",
    ),
    (
        "inconsistent_empty_page", "mode",
        "empty_page",
        "INVENTORY_INCONSISTENT",
    ),
    (
        "precondition_no_anchor", "no_anchor",
        None,
        "ENGINE_PRECONDITION_FAILED",
    ),
]


@pytest.mark.parametrize(
    "identifier, hook, value, expected",
    INCIDENT_CASES,
    ids=[case[0] for case in INCIDENT_CASES],
)
def test_239_incident_mapping(
    tmp_path, monkeypatch, capsys,
    identifier, hook, value, expected,
):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    if hook == "search":
        client.search_error = value
    elif hook == "enter":
        client.enter_error = value
    elif hook == "identity":
        client.identity = (ROOT_ID, value)
    elif hook == "item_owner":
        for item in client.items:
            item["ownerId"] = value
    elif hook == "mode":
        client.mode = value
    elif hook == "no_anchor":
        (tmp_path / "account-identity.json").unlink()
    else:
        raise AssertionError(f"unknown hook {hook}")

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == expected
    assert report["published"] is False
    assert report["retry_after_seconds"] is None


def test_240_engine_busy(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    with (tmp_path / "inventory.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = run_console(monkeypatch, tmp_path, client)

    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == "ENGINE_BUSY"
    assert report["qualified"] is None
    assert report["identity_verified"] is None
    assert report["published"] is False
    assert report["observed_count"] is None
    assert report["retry_after_seconds"] is None


def test_241_publication_uncertain(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    class UncertainPublisher:

        def __init__(self, reference, staging, backups):
            pass

        def publish(self, **kwargs):
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        engine, "QualifiedInventoryPublisher", UncertainPublisher
    )

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert report["published"] is None
    assert report["qualified"] is True
    assert report["identity_verified"] is True
    assert report["qualified_for_absence"] is False
    assert report["publication_id"] is None
    assert report["published_at"] is None
    assert report["retry_after_seconds"] is None

    with closing(sqlite3.connect(tmp_path / "amazon.db")) as db:

        assets = db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]

    assert assets == 9


def test_242_unknown_during_collection(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)
    client.search_error = AuthenticationError("Session expired")

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert report["published"] is False
    assert report["qualified"] is None
    assert report["identity_verified"] is None
    assert report["observed_count"] is None
    assert report["reference_count"] is None
    assert report["qualified_at"] is None
    assert report["retry_after_seconds"] is None


def test_243_json_contract_and_progression(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    code = run_console(monkeypatch, tmp_path, client)
    captured = capsys.readouterr()

    assert code == 0

    payload = captured.out.encode("utf-8")
    assert len(payload) <= 4096
    assert len(captured.out.strip().splitlines()) == 1

    report = json.loads(captured.out)

    assert set(report) == {
        "version",
        "operation",
        "status",
        "outcome",
        "identity_verified",
        "qualified",
        "published",
        "qualified_for_absence",
        "reference_count",
        "observed_count",
        "added",
        "removed",
        "modified",
        "qualified_at",
        "publication_id",
        "published_at",
        "error_code",
        "retry_after_seconds",
    }

    assert type(report["version"]) is int
    assert type(report["operation"]) is str
    assert type(report["status"]) is str
    assert type(report["outcome"]) is str
    assert type(report["identity_verified"]) is bool
    assert type(report["qualified"]) is bool
    assert type(report["published"]) is bool
    assert type(report["qualified_for_absence"]) is bool
    assert type(report["reference_count"]) is int
    assert type(report["observed_count"]) is int
    assert type(report["added"]) is int
    assert type(report["removed"]) is int
    assert type(report["modified"]) is int
    assert type(report["qualified_at"]) is str
    assert type(report["publication_id"]) is int
    assert type(report["published_at"]) is str
    assert report["error_code"] is None
    assert report["retry_after_seconds"] is None

    assert report["status"] == "OK"
    assert report["outcome"] == "PUBLISHED"

    for marker in (
        "Staging",
        "COLLECTION_OK",
        "Qualification",
        "Progress=",
        "Offset=",
        "REMOTE_REFRESH_OK",
    ):
        assert marker not in captured.out

    err_bytes = captured.err.encode("utf-8")
    assert len(err_bytes) <= 65536

    events = [
        json.loads(line)
        for line in captured.err.strip().splitlines()
    ]

    assert [
        (event["phase"], event["status"])
        for event in events
    ] == [
        ("collection", "started"),
        ("collection", "ok"),
        ("qualification", "started"),
        ("qualification", "ok"),
        ("publication", "started"),
        ("publication", "ok"),
    ]

    allowed = {
        "phase", "status", "observed", "reference",
        "qualified_at", "added", "removed", "published",
        "published_at",
    }

    for event in events:
        assert set(event) <= allowed
        assert event["phase"] in (
            "collection", "qualification", "publication"
        )
        assert event["status"] in ("started", "ok")

    assert str(tmp_path) not in captured.err
    assert ROOT_ID not in captured.err
    assert OWNER not in captured.err
    assert "/home/" not in captured.err


def test_244_historical_cli_preserved(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    client.limits.clear()

    monkeypatch.setattr(engine, "DATA", tmp_path)
    monkeypatch.setattr(
        engine, "BrowserAmazonClient",
        lambda headless=False: client,
    )

    previous = os.umask(0o022)
    try:
        result = engine.refresh(
            tmp_path / "amazon-refresh-20261216T000000000000Z.db",
            headed=False,
            execute=True,
        )
    finally:
        os.umask(previous)

    output = capsys.readouterr().out

    assert "Staging :" in output
    assert "COLLECTION_OK 10" in output
    assert "REMOTE_REFRESH_OK" in output

    # CLI historique : taille de page par defaut preservee a 200.
    assert client.limits
    assert set(client.limits) == {200}

    assert result["report"]["published"] is True
    assert result["report"]["added"] == 1
    assert result["report"]["removed"] == 0
    assert result["report"]["publication_id"] is not None


class _FailingStderr:

    """stderr factice qui echoue sur l'evenement publication/ok."""

    def __init__(self):
        self.written = []
        self.publication_ok_attempted = False

    def write(self, data):
        event = json.loads(data.strip())
        if (event.get("phase"), event.get("status")) == (
            "publication", "ok",
        ):
            self.publication_ok_attempted = True
            raise OSError("stderr failure on publication/ok")
        self.written.append(data)
        return len(data)

    def flush(self):
        pass


def test_245_stderr_failure_after_commit(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    failing = _FailingStderr()
    monkeypatch.setattr(sys, "stderr", failing)

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert failing.publication_ok_attempted
    assert code == 0
    assert report["status"] == "OK"
    assert report["outcome"] == "PUBLISHED"
    assert report["published"] is True

    with closing(sqlite3.connect(tmp_path / "amazon.db")) as db:
        publications = db.execute(
            "SELECT COUNT(*) FROM publication_history"
        ).fetchone()[0]

    assert publications == 1


@pytest.mark.parametrize("arguments", [["--help"], ["--unknown"]])
def test_246_unexpected_arguments(monkeypatch, capsys, arguments):

    def forbidden(*args, **kwargs):
        raise AssertionError("engine.refresh must not run")

    monkeypatch.setattr(engine, "refresh", forbidden)

    code = console.main(arguments)
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"
    assert report["retry_after_seconds"] is None


@pytest.mark.parametrize(
    "publication_events, expected_events",
    [
        (
            [{"phase": "publication", "status": "started"}],
            [
                ("publication", "started"),
                ("publication", "failed"),
            ],
        ),
        (
            [
                {"phase": "publication", "status": "started"},
                {"phase": "publication", "status": "ok"},
            ],
            [
                ("publication", "started"),
                ("publication", "ok"),
            ],
        ),
    ],
    ids=["publication-started", "publication-started-then-ok"],
)
def test_247_contradictory_result(
    monkeypatch, capsys, publication_events, expected_events,
):

    def contradictory_refresh(
        staging, headed=False, execute=False, *, on_event=None,
        page_size=200,
    ):
        if on_event is not None:
            for event in publication_events:
                on_event(event)
        return {
            "evidence": {
                "staging_assets": 10,
                "finished_at": "2026-12-16T00:00:00+00:00",
            },
            "report": {
                "published": True,
                "added": 0,
                "reference_count": 10,
                "unchanged": 10,
                "removed": 0,
                "qualified_for_absence": False,
                "publication_id": None,
                "published_at": None,
            },
        }

    monkeypatch.setattr(engine, "refresh", contradictory_refresh)

    code = console.main([])
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    events = [
        (event["phase"], event["status"])
        for event in (
            json.loads(line)
            for line in captured.err.strip().splitlines()
        )
    ]

    assert events == expected_events
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert report["published"] is None
    assert report["qualified_for_absence"] is not True
    assert report["retry_after_seconds"] is None


def test_248_browser_close_failure(tmp_path, monkeypatch, capsys):

    client = ConsoleClient()
    client.close_error = ProtocolError("Browser close failed")
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    code = run_console(monkeypatch, tmp_path, client)
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    events = [
        (event["phase"], event["status"])
        for event in (
            json.loads(line)
            for line in captured.err.strip().splitlines()
        )
    ]

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert report["qualified"] is not True
    assert ("qualification", "ok") not in events


def test_249_account_mismatch_after_qualification(
    tmp_path, monkeypatch, capsys,
):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    class MismatchPublisher:

        def __init__(self, reference, staging, backups):
            pass

        def publish(self, **kwargs):
            raise ProtocolError("Pinned owner mismatch")

    monkeypatch.setattr(
        engine, "QualifiedInventoryPublisher", MismatchPublisher
    )

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == "ACCOUNT_MISMATCH"
    assert report["qualified"] is True
    assert report["identity_verified"] is not True
    assert report["published"] is False


TERMINAL_BASE_EVIDENCE = {
    "staging_assets": 10,
    "finished_at": "2026-12-16T00:00:00+00:00",
}

TERMINAL_BASE_REPORT = {
    "published": True,
    "added": 1,
    "reference_count": 9,
    "unchanged": 9,
    "removed": 0,
    "qualified_for_absence": False,
    "publication_id": 7,
    "published_at": "2026-12-16T00:00:01+00:00",
}

TERMINAL_REJECTION_CASES = [
    (
        "coherent_baseline", {}, {}, None,
    ),
    (
        "removed_bool", {}, {"removed": False},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "qualified_for_absence_int",
        {}, {"qualified_for_absence": 1},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "published_false_with_additions",
        {}, {"published": False},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "published_none", {}, {"published": None},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "published_int", {}, {"published": 1},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "added_bool", {}, {"added": True},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "added_negative", {}, {"added": -1},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "unchanged_bool", {}, {"unchanged": True},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "qualified_at_naive",
        {"finished_at": "2026-12-16T00:00:00"}, {},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "qualified_at_date_only",
        {"finished_at": "2026-12-16"}, {},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        "published_at_naive",
        {}, {"published_at": "2026-12-16T00:00:01"},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        # Ancien contrat D36 : NO_CHANGE sans publication,
        # desormais non probant.
        "no_change_old_contract_unpublished",
        {}, {"published": False, "added": 0,
             "reference_count": 10, "unchanged": 10,
             "publication_id": None, "published_at": None},
        "ENGINE_RESULT_UNKNOWN",
    ),
    (
        # Disparitions qualifiees : PUBLISHED coherent avec
        # observed = reference + added - removed.
        "published_with_removals",
        {"staging_assets": 9},
        {"added": 0, "removed": 1, "reference_count": 10,
         "unchanged": 9},
        None,
    ),
    (
        # Compteurs incoherents sur une publication avec
        # retraits : refus strict.
        "published_removal_incoherent_counts",
        {"staging_assets": 10},
        {"added": 0, "removed": 1, "reference_count": 10,
         "unchanged": 9},
        "ENGINE_RESULT_UNKNOWN",
    ),
]


def terminal_refresh(evidence_overrides, report_overrides):

    def fake_refresh(
        staging, headed=False, execute=False, *, on_event=None,
        page_size=200,
    ):
        if on_event is not None:
            on_event({"phase": "publication", "status": "started"})
            on_event({"phase": "publication", "status": "ok"})
        return {
            "evidence": {
                **TERMINAL_BASE_EVIDENCE,
                **evidence_overrides,
            },
            "report": {
                **TERMINAL_BASE_REPORT,
                **report_overrides,
            },
        }

    return fake_refresh


@pytest.mark.parametrize(
    "identifier, evidence_overrides, report_overrides, expected_error",
    TERMINAL_REJECTION_CASES,
    ids=[case[0] for case in TERMINAL_REJECTION_CASES],
)
def test_250_terminal_result_rejections(
    tmp_path, monkeypatch, capsys,
    identifier, evidence_overrides, report_overrides, expected_error,
):

    monkeypatch.setattr(engine, "DATA", tmp_path)
    monkeypatch.setattr(
        engine, "refresh",
        terminal_refresh(evidence_overrides, report_overrides),
    )

    code = console.main([])
    report = json.loads(capsys.readouterr().out)

    if expected_error is None:
        assert code == 0
        assert report["status"] == "OK"
        assert report["outcome"] == "PUBLISHED"
        assert report["published"] is True
        assert report["error_code"] is None
        return

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == expected_error
    assert report["published"] is None
    assert report["retry_after_seconds"] is None


def test_260_no_change_terminal_contract(capsys):

    result = terminal_refresh(
        {},
        {"published": True, "added": 0,
         "reference_count": 10, "unchanged": 10,
         "publication_id": 8,
         "published_at": "2026-12-16T00:00:01+00:00"},
    )(None)

    report = console._success_report(result)

    assert console._terminal_inconsistency(report) is None

    console._write_report(report)
    document = json.loads(capsys.readouterr().out)

    assert document["status"] == "OK"
    assert document["outcome"] == "NO_CHANGE"
    assert document["published"] is True
    assert document["publication_id"] == 8
    assert document["error_code"] is None


def full_terminal_report():

    return {
        "version": console.VERSION,
        "operation": console.OPERATION,
        "status": "OK",
        "outcome": "PUBLISHED",
        "identity_verified": True,
        "qualified": True,
        "published": True,
        "qualified_for_absence": False,
        "reference_count": 9,
        "observed_count": 10,
        "added": 1,
        "removed": 0,
        "modified": 0,
        "qualified_at": "2026-12-16T00:00:00+00:00",
        "publication_id": 7,
        "published_at": "2026-12-16T00:00:01+00:00",
        "error_code": None,
        "retry_after_seconds": None,
    }


def test_261_removed_never_exceeds_reference_count():
    """Le compteur de retrait ne peut jamais depasser le nombre
    d'objets de reference dans le contrat terminal."""

    assert console._terminal_inconsistency(full_terminal_report()) is None

    exceeding = full_terminal_report()
    exceeding["removed"] = 10
    assert (
        console._terminal_inconsistency(exceeding)
        == "ENGINE_RESULT_UNKNOWN"
    )


@pytest.mark.parametrize("corruption", ["oversized", "not_strict"])
def test_251_write_report_strict_bounded(capsys, corruption):

    report = full_terminal_report()

    if corruption == "oversized":
        report["published_at"] = "x" * 5000
    else:
        report["modified"] = float("nan")

    written = console._write_report(report)
    captured = capsys.readouterr()
    payload = captured.out.encode("utf-8")

    assert len(payload) <= 4096
    assert len(captured.out.strip().splitlines()) == 1
    assert written["status"] == "FAIL"

    fallback = json.loads(captured.out)

    assert set(fallback) == set(full_terminal_report())
    assert fallback["status"] == "FAIL"
    assert fallback["outcome"] is None
    assert fallback["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert fallback["published"] is None
    assert fallback["retry_after_seconds"] is None


INCONSISTENCY_REASON_CASES = [
    (
        "remote_count_changed",
        "Remote count changed",
        "REMOTE_COUNT_CHANGED",
    ),
    (
        "duplicate_page",
        "Duplicate asset or page after retries",
        "DUPLICATE_PAGE",
    ),
    (
        "duplicate_asset_or_page",
        "Duplicate asset or page",
        "DUPLICATE_ASSET_OR_PAGE",
    ),
    (
        "unexpected_page_length",
        "Unexpected page length",
        "UNEXPECTED_PAGE_LENGTH",
    ),
    (
        "invalid_asset_metadata",
        "Invalid asset metadata",
        "INVALID_ASSET_METADATA",
    ),
    (
        "final_count_mismatch",
        "Final count mismatch",
        "FINAL_COUNT_MISMATCH",
    ),
    (
        "staging_rebuild",
        "Inventory changed: staging must be rebuilt",
        "OTHER_INCONSISTENCY",
    ),
    (
        "page_length_prefix",
        "Page length changed: expected 2",
        "OTHER_INCONSISTENCY",
    ),
]


@pytest.mark.parametrize(
    "identifier, message, expected_reason",
    INCONSISTENCY_REASON_CASES,
    ids=[case[0] for case in INCONSISTENCY_REASON_CASES],
)
def test_252_inconsistency_reason_mapping(
    tmp_path, monkeypatch, capsys,
    identifier, message, expected_reason,
):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    client.search_error = ProtocolError(message)

    code = run_console(monkeypatch, tmp_path, client)
    captured = capsys.readouterr()
    report = json.loads(captured.out)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["outcome"] is None
    assert report["error_code"] == "INVENTORY_INCONSISTENT"
    assert report["published"] is False
    assert report["retry_after_seconds"] is None

    events = [
        json.loads(line)
        for line in captured.err.strip().splitlines()
    ]

    assert [
        (event["phase"], event["status"])
        for event in events
    ] == [
        ("collection", "started"),
        ("collection", "failed"),
    ]

    assert events[-1] == {
        "phase": "collection",
        "status": "failed",
        "reason": expected_reason,
    }

    assert message not in captured.err
    assert str(tmp_path) not in captured.err
    assert ROOT_ID not in captured.err
    assert OWNER not in captured.err
    assert "/home/" not in captured.err


def test_253_console_page_size_100(tmp_path, monkeypatch, capsys):

    client = ConsoleClient(total=250)
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    client.limits.clear()

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 0
    assert report["status"] == "OK"
    assert report["outcome"] == "PUBLISHED"
    assert report["published"] is True
    assert report["added"] == 1
    assert report["observed_count"] == 250
    assert report["reference_count"] == 249

    # Collecte a 100 par page et revalidation reprise depuis le
    # checkpoint avec la meme taille.
    assert len(client.limits) >= 6
    assert set(client.limits) == {100}


RETRY_AFTER_INCIDENT_CASES = [
    (
        "rate_limited_429",
        "429", 30,
        "REMOTE_RATE_LIMITED", 30,
    ),
    (
        "service_unavailable_503",
        "503", 120,
        "REMOTE_TRANSIENT", 120,
    ),
    (
        "rate_limited_no_delay",
        "429", None,
        "REMOTE_RATE_LIMITED", None,
    ),
    (
        "boolean_rejected",
        "429", True,
        "REMOTE_RATE_LIMITED", None,
    ),
    (
        "negative_rejected",
        "429", -1,
        "REMOTE_RATE_LIMITED", None,
    ),
    (
        "float_rejected",
        "429", 1.5,
        "REMOTE_RATE_LIMITED", None,
    ),
    (
        "unknown_result_keeps_none",
        "500", 30,
        "ENGINE_RESULT_UNKNOWN", None,
    ),
]


@pytest.mark.parametrize(
    "identifier, status, retry_after, expected_code, expected_delay",
    RETRY_AFTER_INCIDENT_CASES,
    ids=[case[0] for case in RETRY_AFTER_INCIDENT_CASES],
)
def test_254_retry_after_propagation(
    tmp_path, monkeypatch, capsys,
    identifier, status, retry_after, expected_code, expected_delay,
):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    client.search_error = TransientError(
        f"Temporary error: HTTP {status}",
        retry_after_seconds=retry_after,
    )

    code = run_console(monkeypatch, tmp_path, client)
    captured = capsys.readouterr()
    report = json.loads(captured.out)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == expected_code
    assert report["retry_after_seconds"] == expected_delay

    # Aucun en-tete brut ni secret relaye sur les sorties.
    assert "Retry-After" not in captured.out
    assert "Retry-After" not in captured.err
    assert str(tmp_path) not in captured.out


RETRY_AFTER_BOUND_CASES = [
    ("at_bound", 2147483647, 2147483647),
    ("beyond_bound", 2147483648, None),
    ("far_beyond", 99999999999, None),
]


@pytest.mark.parametrize(
    "identifier, retry_after, expected_delay",
    RETRY_AFTER_BOUND_CASES,
    ids=[case[0] for case in RETRY_AFTER_BOUND_CASES],
)
def test_255_retry_after_max_bound(
    tmp_path, monkeypatch, capsys,
    identifier, retry_after, expected_delay,
):

    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    client.search_error = TransientError(
        "Temporary error: HTTP 429",
        retry_after_seconds=retry_after,
    )

    code = run_console(monkeypatch, tmp_path, client)
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["error_code"] == "REMOTE_RATE_LIMITED"
    assert report["retry_after_seconds"] == expected_delay

    # L'attribut de presence reste interne au client.
    assert "retry_after_present" not in report
