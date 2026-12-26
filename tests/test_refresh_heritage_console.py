import io
import json
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

import refresh_heritage_console as console

from amazon_sync.download_manager import execution_lock
from amazon_sync.heritage_store import HeritageStore
from amazon_sync.local_inventory import LocalInventoryManager
from amazon_sync.physical_inventory import PhysicalInventoryAdapter


TERMINAL_FIELDS = {
    "version", "operation", "status", "outcome",
    "qualified", "published", "qualified_for_absence",
    "refresh_id", "local_scan_id", "local_finished_at",
    "amazon_publication_id", "amazon_published_at",
    "finished_at", "backup_verified",
    "contents_before", "contents_after", "contents_added",
    "locations_before", "locations_after", "locations_added",
    "events_added", "error_code",
}

CLOSED_ERROR_CODES = {
    "ENGINE_BUSY",
    "ENGINE_PRECONDITION_FAILED",
    "LOCAL_DISK_UNAVAILABLE",
    "HERITAGE_SOURCE_STALE",
    "HERITAGE_SOURCE_INCONSISTENT",
    "HERITAGE_BACKUP_FAILED",
    "HERITAGE_INCONSISTENT",
    "ENGINE_RESULT_UNKNOWN",
}

FILES = {
    "a.jpg": b"photo a",
    "b.jpg": b"photo b",
    "v.mp4": b"movie v" * 10,
}

FOREIGN_MD5 = "e" * 32


def iso_now():
    return datetime.now(timezone.utc).isoformat()


def stale_iso(seconds=90000):
    return (
        datetime.now(timezone.utc) - timedelta(seconds=seconds)
    ).isoformat()


def build_env(tmp_path, monkeypatch, seed_files=("a.jpg",)):
    """Environnement 100 % synthétique hors base operationnelle."""
    root = tmp_path / "disk"
    photos = root / "Photos totales"
    photos.mkdir(parents=True)
    config = tmp_path / "scope.json"
    config.write_text(json.dumps({
        "root": str(root),
        "include_directories": ["Photos totales"],
        "photo_extensions": [".jpg"],
        "video_extensions": [".mp4"],
    }))
    monkeypatch.setattr(
        Path, "is_mount", lambda self: self == root
    )
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(console, "DATA", data)
    monkeypatch.setattr(console, "CONFIG", config)
    for name, payload in FILES.items():
        (photos / name).write_bytes(payload)

    local_path = data / "local.db"
    with LocalInventoryManager(
        PhysicalInventoryAdapter(config), local_path
    ) as manager:
        with redirect_stdout(io.StringIO()):
            manager.run()

    with closing(sqlite3.connect(local_path)) as db:
        local_md5 = {
            row[0]: row[1]
            for row in db.execute("SELECT filename, md5 FROM assets")
        }

    amazon_path = data / "amazon.db"
    with closing(sqlite3.connect(amazon_path)) as db:
        db.executescript("""
            CREATE TABLE assets (
                amazon_id TEXT PRIMARY KEY,
                filename TEXT,
                md5 TEXT,
                size INTEGER,
                mime_type TEXT,
                created_date TEXT,
                modified_date TEXT,
                capture_date TEXT,
                raw_json TEXT,
                indexed_at TEXT
            );
            CREATE TABLE publication_history (
                publication_id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                published_at TEXT NOT NULL,
                previous_count INTEGER NOT NULL,
                new_count INTEGER NOT NULL,
                observed_count INTEGER NOT NULL,
                qualified_for_absence INTEGER NOT NULL DEFAULT 0,
                report_json TEXT NOT NULL
            );
        """)

    heritage_path = data / "heritage.db"
    with HeritageStore(heritage_path) as store:
        for name in seed_files:
            md5 = local_md5[name]
            size = (photos / name).stat().st_size
            store.observe(
                md5, size, "LOCAL",
                str(photos / name), name, None,
            )

    return {
        "root": root,
        "photos": photos,
        "config": config,
        "data": data,
        "local": local_path,
        "amazon": amazon_path,
        "heritage": heritage_path,
        "md5": local_md5,
    }


def add_remote(env, amazon_id, filename, md5=None):
    size = (env["photos"] / filename).stat().st_size
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "INSERT INTO assets (amazon_id, filename, md5, size, "
            "capture_date, indexed_at) VALUES (?, ?, ?, ?, NULL, ?)",
            (amazon_id, filename,
             md5 or env["md5"].get(filename), size, iso_now()),
        )
        db.commit()


def publish_remote(env, new_count=None, published_at=None):
    with closing(sqlite3.connect(env["amazon"])) as db:
        count = new_count if new_count is not None else db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]
        db.execute(
            "INSERT INTO publication_history (kind, started_at, "
            "finished_at, published_at, previous_count, new_count, "
            "observed_count, report_json) "
            "VALUES ('FULL', ?, ?, ?, 0, ?, ?, '{}')",
            (iso_now(), iso_now(), published_at or iso_now(),
             count, count),
        )
        db.commit()


def seed_foreign_content(env, backend="LOCAL", locator="/seeded.jpg"):
    with HeritageStore(env["heritage"]) as store:
        store.observe(
            FOREIGN_MD5, 4242, backend, locator, "seeded.jpg", None
        )


def heritage_dump(path):
    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True
    )) as db:
        present = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        return {
            table: db.execute(f"SELECT * FROM {table}").fetchall()
            for table in (
                "contents", "locations", "events",
                "deletion_requests", "refresh_history",
            ) if table in present
        }


def run_console(capsys):
    code = console.main([])
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0]), captured


def prepare(env, remote=("a.jpg",), **publish_kwargs):
    for amazon_id, filename in enumerate(remote, 1):
        add_remote(env, f"amazon-{amazon_id}", filename)
    publish_remote(env, **publish_kwargs)


def assert_terminal(report, captured, code, status):
    assert set(report) == TERMINAL_FIELDS
    assert report["version"] == 1
    assert report["operation"] == "HERITAGE_REFRESH"
    assert report["status"] == status
    assert report["qualified_for_absence"] is False
    assert (code == 0) == (status == "OK")
    if report["error_code"] is not None:
        assert report["error_code"] in CLOSED_ERROR_CODES
    assert len(json.dumps(report).encode()) <= 4096
    for line in captured.err.splitlines():
        assert line
        event = json.loads(line)
        assert event["phase"] in {
            "qualification", "backup", "observation", "publication"
        }
        assert event["status"] in {"started", "ok", "failed"}


def test_200_published_local_and_remote_new_content(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch, seed_files=("a.jpg",))
    prepare(env, remote=("a.jpg",))
    before = heritage_dump(env["heritage"])

    code, report, captured = run_console(capsys)

    assert_terminal(report, captured, code, "OK")
    assert report["outcome"] == "PUBLISHED"
    assert report["qualified"] is True
    assert report["published"] is True
    assert report["backup_verified"] is True
    assert report["contents_added"] == 2  # b.jpg + v.mp4
    assert report["locations_added"] == 3  # b, v en LOCAL + a en AMAZON
    assert report["contents_after"] == (
        report["contents_before"] + report["contents_added"]
    )
    assert report["locations_after"] == (
        report["locations_before"] + report["locations_added"]
    )
    assert report["local_scan_id"] and report["amazon_publication_id"]
    assert report["refresh_id"] is not None
    assert report["local_finished_at"] and report["amazon_published_at"]

    after = heritage_dump(env["heritage"])
    assert len(after["refresh_history"]) == len(before["refresh_history"]) + 1
    proof = json.loads(after["refresh_history"][0][4])
    assert proof["local_finished_at"]
    assert proof["amazon_published_at"]
    # Contenu historique preserve (seule la date d'observation bouge).
    def stable(row):
        return tuple(row[:6]) + tuple(row[7:])

    assert stable(after["contents"][0]) == stable(before["contents"][0])


def test_201_no_change_second_run(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))

    run_console(capsys)
    capsys.readouterr()
    code, report, captured = run_console(capsys)

    assert_terminal(report, captured, code, "OK")
    assert report["outcome"] == "NO_CHANGE"
    assert report["published"] is True
    assert report["qualified"] is True
    assert report["contents_added"] == 0
    assert report["locations_added"] == 0
    assert report["refresh_id"] is not None

    proof_count = sqlite3.connect(env["heritage"]).execute(
        "SELECT COUNT(*) FROM refresh_history"
    ).fetchone()[0]
    assert proof_count == 2


def test_202_common_content_single_entry(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch, seed_files=("a.jpg",))
    # a.jpg existe dans les deux sources : une seule entite,
    # deux localisations.
    prepare(env, remote=("a.jpg",))

    code, report, captured = run_console(capsys)
    assert code == 0

    with closing(sqlite3.connect(env["heritage"])) as db:
        rows = db.execute("""
            SELECT c.content_id, COUNT(*)
            FROM contents c JOIN locations l USING (content_id)
            WHERE c.md5 = ?
            GROUP BY c.content_id
        """, (env["md5"]["a.jpg"],)).fetchall()
    assert len(rows) == 1
    assert rows[0][1] == 2
    backends = {
        row[0]
        for row in sqlite3.connect(env["heritage"]).execute("""
            SELECT l.backend FROM locations l
            JOIN contents c USING (content_id)
            WHERE c.md5 = ?
        """, (env["md5"]["a.jpg"],))
    }
    assert backends == {"LOCAL", "AMAZON"}


def test_203_duplicate_remote_copies(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch, seed_files=("a.jpg",))
    add_remote(env, "amazon-1", "b.jpg")
    add_remote(env, "amazon-2", "b.jpg")
    publish_remote(env)

    code, report, captured = run_console(capsys)
    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    with closing(sqlite3.connect(env["heritage"])) as db:
        rows = db.execute("""
            SELECT l.backend, COUNT(*) FROM locations l
            JOIN contents c USING (content_id)
            WHERE c.md5 = ?
            GROUP BY l.backend
        """, (env["md5"]["b.jpg"],)).fetchall()
    assert dict(rows) == {"LOCAL": 1, "AMAZON": 2}


def test_204_history_absent_from_sources_preserved(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    seed_foreign_content(env)
    prepare(env, remote=("a.jpg",))
    before = heritage_dump(env["heritage"])

    code, report, captured = run_console(capsys)
    assert code == 0

    after = heritage_dump(env["heritage"])
    # Ensemble logique historique integralement conserve
    # (hors dates d'observation actualisees).
    def stable_content(row):
        return tuple(row[:6]) + tuple(row[7:])

    def stable_location(row):
        return tuple(row[:4]) + (row[5],)

    assert {stable_content(row) for row in before["contents"]} <= {
        stable_content(row) for row in after["contents"]
    }
    assert {stable_location(row) for row in before["locations"]} <= {
        stable_location(row) for row in after["locations"]
    }
    assert set(before["events"]) <= set(after["events"])
    foreign_id = next(
        row[0] for row in after["contents"] if row[1] == FOREIGN_MD5
    )
    states = {
        row[4] for row in after["locations"] if row[1] == foreign_id
    }
    assert states and states <= {"PRESENT", "UNKNOWN"}


def test_205_tombstone_delete_reappeared(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch, seed_files=("a.jpg",))
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("UPDATE contents SET desired_state='DELETE'")
        db.execute("UPDATE locations SET observed_state='ABSENT'")
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 0
    assert report["outcome"] == "PUBLISHED"

    with closing(sqlite3.connect(env["heritage"])) as db:
        assert db.execute(
            "SELECT desired_state FROM contents WHERE md5=?"
        , (env["md5"]["a.jpg"],)).fetchone()[0] == "DELETE"
        assert db.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='DELETED_CONTENT_REAPPEARED'"
        ).fetchone()[0] == 2
        state = db.execute(
            "SELECT l.observed_state FROM locations l JOIN contents c USING (content_id) WHERE c.md5=?"
        , (env["md5"]["a.jpg"],)).fetchall()
        assert {row[0] for row in state} == {"PRESENT"}


def test_206_deletion_requests_preserved(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch, seed_files=("a.jpg",))
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["heritage"])) as db:
        content_id = db.execute(
            "SELECT content_id FROM contents LIMIT 1"
        ).fetchone()[0]
        db.execute(
            "INSERT INTO deletion_requests (content_id, status, "
            "requested_at, requested_by) VALUES (?, 'PENDING_REVIEW', ?, 'humain')",
            (content_id, iso_now()),
        )
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 0
    with closing(sqlite3.connect(env["heritage"])) as db:
        row = db.execute(
            "SELECT content_id, status FROM deletion_requests"
        ).fetchall()
    assert row == [(content_id, "PENDING_REVIEW")]


def test_207_video_kept_in_register(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch, seed_files=("a.jpg",))
    prepare(env, remote=("a.jpg",))

    code, report, captured = run_console(capsys)
    assert code == 0
    with closing(sqlite3.connect(env["heritage"])) as db:
        row = db.execute("""
            SELECT reference_filename FROM contents
            WHERE reference_filename='v.mp4'
        """).fetchone()
    assert row is not None


def test_208_stale_local_source(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(
            "UPDATE scan_history SET finished_at=?", (stale_iso(),)
        )
        db.commit()
    before = heritage_dump(env["heritage"])

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_SOURCE_STALE"
    assert report["published"] is False
    assert heritage_dump(env["heritage"]) == before


def test_209_invalid_local_timestamp(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    naive = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(
            "UPDATE scan_history SET finished_at=?", (naive,)
        )
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "HERITAGE_SOURCE_STALE"


def test_210_stale_remote_publication(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "UPDATE publication_history SET published_at=?",
            (stale_iso(),),
        )
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "HERITAGE_SOURCE_STALE"


def test_211_incomplete_local_scan(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute("UPDATE scan_history SET status='PARTIAL', scan_limit=1")
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"


def test_212_local_scan_with_errors(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(
            "UPDATE scan_history SET stats_json='{\"processed\": 3, "
            "\"unseen_assets\": 0, \"errors\": 1, \"cache_errors\": 0}'"
        )
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"


def test_213_local_file_modified_since_scan(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    (env["photos"] / "b.jpg").write_bytes(b"changed")

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"


def test_214_local_file_missing(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    (env["photos"] / "a.jpg").unlink()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "LOCAL_DISK_UNAVAILABLE"


def test_215_remote_count_mismatch(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "UPDATE publication_history SET new_count=new_count+5"
        )
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"


def test_216_heritage_missing_never_initialized(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    env["heritage"].unlink()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"
    assert not env["heritage"].exists()


def test_217_heritage_empty_refused(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    env["heritage"].unlink()
    with HeritageStore(env["heritage"]) as store:
        pass

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"


def test_218_heritage_incompatible_schema(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    env["heritage"].unlink()
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("CREATE TABLE unrelated (id INTEGER)")

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"


def test_219_backup_failure_blocks_publication(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    backups = env["data"] / "backups"
    backups.mkdir()
    backups.chmod(0o500)
    before = heritage_dump(env["heritage"])
    try:
        code, report, captured = run_console(capsys)
    finally:
        backups.chmod(0o700)

    assert code == 1
    assert report["error_code"] == "HERITAGE_BACKUP_FAILED"
    assert report["published"] is False
    assert heritage_dump(env["heritage"]) == before


def test_220_rollback_mid_local_observations(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    before = heritage_dump(env["heritage"])
    original = HeritageStore.observe
    calls = {"count": 0}

    def failing_observe(self, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("panne au milieu des observations")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(HeritageStore, "observe", failing_observe)
    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["published"] is False
    assert report["error_code"] == "HERITAGE_INCONSISTENT"
    # Comparaison logique complete, pas seulement les compteurs.
    assert heritage_dump(env["heritage"]) == before


def test_221_rollback_mid_remote_observations(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    add_remote(env, "amazon-1", "a.jpg")
    add_remote(env, "amazon-2", "b.jpg")
    publish_remote(env)
    before = heritage_dump(env["heritage"])
    original = HeritageStore.observe

    def failing_observe(self, md5, size, backend, *args, **kwargs):
        if backend == "AMAZON":
            raise RuntimeError("panne cote Amazon")
        return original(self, md5, size, backend, *args, **kwargs)

    monkeypatch.setattr(HeritageStore, "observe", failing_observe)
    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["published"] is False
    assert heritage_dump(env["heritage"]) == before


def test_222_failure_after_refresh_history_no_proof(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    before = heritage_dump(env["heritage"])
    original = HeritageStore.record_refresh

    def failing_record(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise RuntimeError("interruption apres insertion de la preuve")

    monkeypatch.setattr(
        HeritageStore, "record_refresh", failing_record
    )
    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["published"] is False
    after = heritage_dump(env["heritage"])
    assert after["refresh_history"] == []
    assert after["contents"] == before["contents"]
    assert after["locations"] == before["locations"]
    assert after["events"] == before["events"]


def test_223_uncertain_commit_result(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    original = HeritageStore.commit

    def uncertain_commit(self):
        original(self)
        raise OSError("resultat de COMMIT incertain")

    monkeypatch.setattr(HeritageStore, "commit", uncertain_commit)
    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert report["published"] is None


@pytest.mark.parametrize("lock_name", (
    "inventory.lock", "local.lock", "heritage.lock",
))
def test_224_exclusivity_refused(tmp_path, monkeypatch, capsys, lock_name):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with execution_lock(env["data"] / lock_name):
        code, report, captured = run_console(capsys)
    assert code == 1
    assert report["error_code"] == "ENGINE_BUSY"
    assert report["published"] is False


def test_225_locks_released_after_success(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))

    assert run_console(capsys)[0] == 0
    for name in ("inventory.lock", "local.lock", "heritage.lock"):
        with execution_lock(env["data"] / name):
            pass


def test_226_locks_released_after_failure(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    (env["photos"] / "a.jpg").unlink()

    assert run_console(capsys)[0] == 1
    for name in ("inventory.lock", "local.lock", "heritage.lock"):
        with execution_lock(env["data"] / name):
            pass


def test_227_backup_precedes_migration(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    # Patrimoine en schema historique (sans refresh_history).
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("DROP TABLE refresh_history")
        db.execute("PRAGMA user_version=1")
    prepare(env, remote=("a.jpg",))

    code, report, captured = run_console(capsys)
    assert code == 0
    assert report["outcome"] == "PUBLISHED"

    backups = sorted((env["data"] / "backups").glob("heritage-before-refresh-*.db"))
    assert len(backups) == 1
    with closing(sqlite3.connect(
        backups[0].as_uri() + "?mode=ro", uri=True
    )) as db:
        tables = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "refresh_history" not in tables
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1


def test_228_unexpected_arguments_refused(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    code = console.main(["--execute"])
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert code == 1
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"
    assert report["published"] is False


def test_229_no_secrets_in_streams(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))

    run_console(capsys)
    captured = capsys.readouterr()
    for stream in (captured.out, captured.err):
        assert str(env["data"]) not in stream
        assert "b.jpg" not in stream
        assert env["md5"]["b.jpg"] not in stream


def test_230_progress_contract(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))

    code, report, captured = run_console(capsys)
    assert code == 0
    events = [json.loads(line) for line in captured.err.splitlines()]
    assert events[0] == {"phase": "qualification", "status": "started"}
    phases = [event["phase"] for event in events]
    assert phases == [
        "qualification", "qualification",
        "backup", "backup",
        "observation", "observation",
        "publication", "publication",
    ]
    assert all(event["status"] in {"started", "ok"} for event in events)


def downgrade_to_v1(env):
    """Ramene le patrimoine au schema historique V1 (sans refresh_history)."""
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("DROP TABLE refresh_history")
        db.execute("PRAGMA user_version=1")
        db.commit()


def seed_deletion_request(env, reason="doublon"):
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "INSERT INTO deletion_requests (content_id, status, "
            "requested_at, requested_by, reason) "
            "VALUES ((SELECT MIN(content_id) FROM contents), "
            "'PENDING_REVIEW', ?, 'humain', ?)",
            (iso_now(), reason),
        )
        db.commit()


def test_231_historically_absent_location_preserved(tmp_path, monkeypatch, capsys):
    # B1 : localisation historiquement ABSENT, absente des deux
    # inventaires ; elle doit etre conservee telle quelle.
    env = build_env(tmp_path, monkeypatch)
    seed_foreign_content(env)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE locations SET observed_state='ABSENT' "
            "WHERE locator='/seeded.jpg'"
        )
        db.commit()
    before = heritage_dump(env["heritage"])
    absent_before = [
        row for row in before["locations"] if row[4] == "ABSENT"
    ]
    assert len(absent_before) == 1

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    after = heritage_dump(env["heritage"])
    assert [row for row in after["locations"] if row[4] == "ABSENT"] == absent_before


def test_232_noncontiguous_historical_event_ids(tmp_path, monkeypatch, capsys):
    # B2 : identifiants d'evenements historiques non contigus ;
    # sans changement significatif, le resultat doit etre NO_CHANGE.
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    run_console(capsys)
    capsys.readouterr()
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("""
            INSERT INTO events (event_id, content_id, event_type,
                                occurred_at, details_json)
            VALUES ((SELECT MAX(event_id) + 5 FROM events),
                    (SELECT MIN(content_id) FROM contents),
                    'LOCATION_DISCOVERED', ?, '{}')
        """, (iso_now(),))
        db.commit()

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "NO_CHANGE"
    assert report["published"] is True
    assert report["events_added"] == 0


def test_233_nominal_v1_to_v2_migration(tmp_path, monkeypatch, capsys):
    # B4 : parcours nominal V1 -> V2 sous verrous, preuve publiee.
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    downgrade_to_v1(env)

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    with closing(sqlite3.connect(env["heritage"])) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        tables = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "refresh_history" in tables
        assert db.execute(
            "SELECT COUNT(*) FROM refresh_history"
        ).fetchone()[0] == 1


def test_234_interrupted_after_migration_before_commit(tmp_path, monkeypatch, capsys):
    # B4 : arret apres migration mais avant COMMIT sur base V1 :
    # donnees, schema et sauvegarde intactes.
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    downgrade_to_v1(env)
    before = heritage_dump(env["heritage"])
    original = HeritageStore.record_refresh

    def failing_record(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise RuntimeError("interruption apres migration, avant COMMIT")

    monkeypatch.setattr(
        HeritageStore, "record_refresh", failing_record
    )
    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["published"] is False
    assert report["error_code"] == "HERITAGE_INCONSISTENT"
    with closing(sqlite3.connect(env["heritage"])) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        tables = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "refresh_history" not in tables
    after = heritage_dump(env["heritage"])
    assert "refresh_history" not in after
    for table in ("contents", "locations", "events", "deletion_requests"):
        assert after[table] == before[table]
    backups = sorted(
        (env["data"] / "backups").glob("heritage-before-refresh-*.db")
    )
    assert len(backups) == 1


INJECTIONS = {
    "content_md5": "UPDATE contents SET md5='{fill}' WHERE content_id=1".format(
        fill="f" * 32
    ),
    "content_first_seen": (
        "UPDATE contents SET first_seen='2000-01-01T00:00:00+00:00'"
    ),
    "content_reference_filename": (
        "UPDATE contents SET reference_filename='tamille.jpg' "
        "WHERE reference_filename IS NOT NULL"
    ),
    "location_locator": (
        "UPDATE locations SET locator=locator||'.x'"
    ),
    "location_new_absent": (
        "UPDATE locations SET observed_state='ABSENT' "
        "WHERE observed_state='PRESENT'"
    ),
    "deletion_request_reason": (
        "UPDATE deletion_requests SET reason='tamille'"
    ),
    "deletion_request_insert": (
        "INSERT INTO deletion_requests (content_id, status, "
        "requested_at, requested_by, reason) VALUES "
        "((SELECT MIN(content_id) FROM contents), 'PENDING_REVIEW', "
        "'2026-01-01T00:00:00+00:00', 'injection', 'x')"
    ),
    "event_tamper": (
        "UPDATE events SET details_json='{}' "
        "WHERE event_id=(SELECT MIN(event_id) FROM events)"
    ),
    "refresh_history_delete": "DELETE FROM refresh_history",
}


@pytest.mark.parametrize("injection", sorted(INJECTIONS))
def test_235_unauthorized_modifications_detected(
    tmp_path, monkeypatch, capsys, injection
):
    # B3 : modification non autorisee injectee pendant la transaction ;
    # refusal de publication et rollback logique complet.
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    seed_deletion_request(env)
    before = heritage_dump(env["heritage"])
    original = HeritageStore.record_refresh
    sql = INJECTIONS[injection]

    def injecting_record(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.db.execute(sql)

    monkeypatch.setattr(
        HeritageStore, "record_refresh", injecting_record
    )
    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_INCONSISTENT"
    assert report["published"] is False
    assert heritage_dump(env["heritage"]) == before


def _add_incremental(env, previous_count, new_count,
                     published_at=None):
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "INSERT INTO publication_history (kind, started_at, "
            "finished_at, published_at, previous_count, new_count, "
            "observed_count, report_json) "
            "VALUES ('INCREMENTAL', ?, ?, ?, ?, ?, ?, '{}')",
            (iso_now(), iso_now(), published_at or iso_now(),
             previous_count, new_count, new_count),
        )
        db.commit()


def _last_full_id(env):
    with closing(sqlite3.connect(env["amazon"])) as db:
        return db.execute(
            "SELECT publication_id FROM publication_history"
            " WHERE kind='FULL'"
            " ORDER BY publication_id DESC LIMIT 1"
        ).fetchone()[0]


def test_b04_full_anchor_apres_incremental(tmp_path, monkeypatch,
                                           capsys):
    """B04 : l'ancre de qualification reste la derniere collecte
    FULL ; l'actualisation INCREMENTAL subsequente doit Continuer
    la chaine de comptage sans remplacer l'ancre."""
    env = build_env(
        tmp_path, monkeypatch, seed_files=("a.jpg", "b.jpg")
    )
    prepare(env, remote=("a.jpg",))
    full_id = _last_full_id(env)
    add_remote(env, "amazon-2", "b.jpg")
    _add_incremental(env, 1, 2)

    code, report, captured = run_console(capsys)
    assert code == 0
    assert report["status"] == "OK"
    assert report["amazon_publication_id"] == full_id


def test_b04_full_stale_incremental_frais(tmp_path, monkeypatch,
                                          capsys):
    """B04 : une actualisation INCREMENTAL fraiche ne rafraichit
    jamais la fraicheur globale : FULL vieilli => STALE."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    add_remote(env, "amazon-2", "a.jpg")
    _add_incremental(env, 1, 2)
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "UPDATE publication_history SET published_at=?"
            " WHERE kind='FULL'",
            (stale_iso(),),
        )
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_SOURCE_STALE"
    assert report["published"] is False


def test_b04_chaine_incremental_rompue(tmp_path, monkeypatch,
                                       capsys):
    """B04 : une publication INCREMENTAL qui ne Continue pas la
    chaine de comptage rend la source incoherente."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    add_remote(env, "amazon-2", "a.jpg")
    _add_incremental(env, 7, 2)

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"
    assert report["published"] is False
