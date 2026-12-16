import hashlib
import fcntl
import io
import json
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

import refresh_local_inventory_console as console

from amazon_sync.local_inventory import LocalInventoryManager
from amazon_sync.physical_inventory import PhysicalInventoryAdapter


TERMINAL_FIELDS = {
    "version", "operation", "status", "outcome", "scan_id",
    "qualified", "published", "qualified_for_absence",
    "reference_count", "observed_count", "added", "modified",
    "removed", "cached", "hashed", "errors", "unseen_assets",
    "cache_errors", "finished_at", "error_code",
}

PHASE_SCHEMAS = {
    ("collection", "ok"): {
        "phase", "status", "observed", "cached", "hashed", "errors"
    },
    ("qualification", "ok"): {
        "phase", "status", "reference", "observed",
        "added", "modified", "removed",
    },
    ("publication", "ok"): {
        "phase", "status", "scan_id", "published", "finished_at"
    },
}


def build_env(tmp_path, monkeypatch, files=None, seed=True):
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
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(Path, "is_mount", lambda self: self == root)
    monkeypatch.setattr(console, "DATA", data)
    monkeypatch.setattr(console, "CONFIG", config)
    content = (
        {"a.jpg": b"photo a", "b.jpg": b"photo b"}
        if files is None else files
    )
    for name, payload in content.items():
        (photos / name).write_bytes(payload)
    reference = data / "local.db"
    if seed:
        with LocalInventoryManager(
            PhysicalInventoryAdapter(config), reference
        ) as manager:
            with redirect_stdout(io.StringIO()):
                manager.run()
    return {
        "root": root,
        "photos": photos,
        "config": config,
        "data": data,
        "reference": reference,
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    return build_env(tmp_path, monkeypatch)


def run_console(capsys, argv=None):
    code = console.main([] if argv is None else argv)
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0]), captured


def fetch(db_path, query):
    with closing(sqlite3.connect(
        db_path.as_uri() + "?mode=ro", uri=True
    )) as db:
        return db.execute(query).fetchall()


def asset_rows(db_path):
    with closing(sqlite3.connect(
        db_path.as_uri() + "?mode=ro", uri=True
    )) as db:
        return {row[0]: tuple(row) for row in db.execute(
            "SELECT * FROM assets"
        )}


def scan_rows(db_path):
    return fetch(
        db_path,
        "SELECT * FROM scan_history ORDER BY scan_id",
    )


def strict_count(value):
    return type(value) is int and value >= 0


# R01 - Scan inchange : NO_CHANGE, cache MD5 reuse, nouvel historique.

def test_r01_no_change_reuses_cache_and_records_scan(env, capsys):
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["status"] == "OK"
    assert report["outcome"] == "NO_CHANGE"
    assert report["added"] == 0
    assert report["modified"] == 0
    assert report["removed"] == 0
    assert report["cached"] == 2
    assert report["hashed"] == 0
    assert asset_rows(env["reference"]) == before_rows

    scans = scan_rows(env["reference"])
    assert scans[:len(before_scans)] == before_scans
    assert len(scans) == len(before_scans) + 1
    latest = scans[-1]
    assert latest[3] == "COMPLETE"
    assert latest[6] == 0
    finished = datetime.fromisoformat(latest[2])
    assert finished.tzinfo is not None
    assert report["scan_id"] == latest[0]


# R02 - Nouveau fichier : PUBLISHED, compteurs exacts, ancien intact.

def test_r02_new_file_published(env, capsys):
    before_rows = asset_rows(env["reference"])
    (env["photos"] / "c.jpg").write_bytes(b"photo c")

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["status"] == "OK"
    assert report["outcome"] == "PUBLISHED"
    assert report["reference_count"] == 2
    assert report["observed_count"] == 3
    assert report["added"] == 1
    assert report["modified"] == 0
    assert report["cached"] == 2
    assert report["hashed"] == 1

    after_rows = asset_rows(env["reference"])
    new_path = str(env["photos"] / "c.jpg")
    assert new_path in after_rows
    for path, row in before_rows.items():
        assert after_rows[path] == row


# R03 - Fichier modifie : nouveau MD5, compteur modified, mise a jour.

def test_r03_modified_file_updated(env, capsys):
    (env["photos"] / "a.jpg").write_bytes(b"changed content")

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    assert report["added"] == 0
    assert report["modified"] == 1
    assert report["observed_count"] == 2
    assert report["reference_count"] == 2
    assert report["cached"] == 1
    assert report["hashed"] == 1

    rows = asset_rows(env["reference"])
    changed = rows[str(env["photos"] / "a.jpg")]
    assert changed[10] == hashlib.md5(b"changed content").hexdigest()


# R04 - Fichier connu absent ou renomme : echec de qualification.

@pytest.mark.parametrize("action", ["delete", "rename"])
def test_r04_known_file_missing_blocks(env, capsys, action):
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    victim = env["photos"] / "b.jpg"
    if action == "delete":
        victim.unlink()
    else:
        victim.rename(env["photos"] / "b-renamed.jpg")

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.INCONSISTENT
    assert report["outcome"] is None
    assert report["scan_id"] is None
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans
    events = [json.loads(line) for line in captured.err.splitlines()]
    assert events[-1] == {"phase": "qualification", "status": "failed"}


# R05 - Reference absente/corrompue ou inventaire vide : FAIL sans
# publication partielle.

def test_r05_missing_reference(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch, seed=False)

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.PRECONDITION
    assert not env["reference"].exists()


def test_r05_corrupt_reference(env, capsys):
    before_scans = scan_rows(env["reference"])
    env["reference"].write_bytes(b"not a database at all")

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.PRECONDITION


def test_r05_empty_inventory(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch, files={})
    before_scans = scan_rows(env["reference"])

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert fetch(env["reference"], "SELECT COUNT(*) FROM assets") == [(0,)]
    assert scan_rows(env["reference"]) == before_scans


# R06 - Disque absent : FAIL, reference preservee.

def test_r06_disk_unavailable(env, monkeypatch, capsys):
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    monkeypatch.setattr(Path, "is_mount", lambda self: False)

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.DISK
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


# R07 - Verrou deja detenu : ENGINE_BUSY, aucun scan ni publication.

def test_r07_lock_busy(env, capsys):
    before_scans = scan_rows(env["reference"])
    with (env["data"] / "local.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.BUSY
    assert scan_rows(env["reference"]) == before_scans
    assert not (env["data"] / "backups").exists()


# R08 - Sauvegarde : integrite, identite logique, inchangee apres
# publication.

def test_r08_backup_consistent_and_preserved(env, capsys):
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    (env["photos"] / "c.jpg").write_bytes(b"photo c")

    code, report, captured = run_console(capsys)

    assert code == 0
    backups = sorted((env["data"] / "backups").glob("local-before-refresh-*.db"))
    assert len(backups) == 1
    with closing(sqlite3.connect(
        backups[0].as_uri() + "?mode=ro", uri=True
    )) as backup:
        assert backup.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert backup.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert {row[0]: tuple(row) for row in backup.execute(
            "SELECT * FROM assets"
        )} == before_rows
        assert backup.execute(
            "SELECT * FROM scan_history ORDER BY scan_id"
        ).fetchall() == before_scans

    assert not list(env["data"].glob("local-refresh-*.db"))


# R09 - Exception avant COMMIT : rollback, aucun artefact partiel.

def test_r09_rollback_before_commit(env, monkeypatch, capsys):
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    (env["photos"] / "c.jpg").write_bytes(b"photo c")

    def inject(db, published_source, diff, reference_count):
        raise console.ConsoleFailure(console.INCONSISTENT, "fault injected")

    monkeypatch.setattr(console, "_final_consistency", inject)

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


# R10 - Reference modifiee entre sauvegarde et publication : refus.

def test_r10_divergent_reference_refused(env, monkeypatch, capsys):
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    (env["photos"] / "c.jpg").write_bytes(b"photo c")
    victim = str(env["photos"] / "a.jpg")

    class DivergingManager(console.LocalInventoryManager):
        def run(self, *args, **kwargs):
            result = super().run(*args, **kwargs)
            with closing(sqlite3.connect(env["reference"])) as other:
                other.execute(
                    "UPDATE assets SET md5=? WHERE path=?",
                    ("f" * 32, victim),
                )
                other.commit()
            return result

    monkeypatch.setattr(
        console,
        "LocalInventoryManager",
        lambda adapter, path: DivergingManager(adapter, path),
    )

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.PRECONDITION
    assert report["published"] is False
    after_rows = asset_rows(env["reference"])
    assert after_rows[victim][10] == "f" * 32
    expected = {
        path: (row[:10] + ("f" * 32,) + row[11:]) if path == victim
        else row
        for path, row in before_rows.items()
    }
    assert after_rows == expected
    assert scan_rows(env["reference"]) == before_scans


# R11 - Contrat terminal : champs, types, coherences, code retour,
# refus des arguments, aucune fuite de logs bruts.

def test_r11_terminal_contract_success(env, capsys):
    code, report, captured = run_console(capsys)

    assert code == 0
    assert set(report) == TERMINAL_FIELDS
    assert report["version"] == 1 and type(report["version"]) is int
    assert report["operation"] == "LOCAL_REFRESH"
    assert report["status"] == "OK"
    assert report["outcome"] in ("PUBLISHED", "NO_CHANGE")
    assert type(report["scan_id"]) is int and report["scan_id"] > 0
    for name in ("qualified", "published", "qualified_for_absence"):
        assert type(report[name]) is bool
    assert report["qualified"] is True
    assert report["published"] is True
    assert report["qualified_for_absence"] is False
    for name in (
        "reference_count", "observed_count", "added", "modified",
        "removed", "cached", "hashed", "errors", "unseen_assets",
        "cache_errors",
    ):
        assert strict_count(report[name]), name
    assert report["observed_count"] > 0
    assert report["observed_count"] == (
        report["reference_count"] + report["added"]
    )
    assert report["modified"] <= report["reference_count"]
    assert report["removed"] == 0
    assert report["cached"] + report["hashed"] == report["observed_count"]
    assert report["errors"] == 0
    assert report["unseen_assets"] == 0
    assert report["cache_errors"] == 0
    finished = datetime.fromisoformat(report["finished_at"])
    assert finished.tzinfo is not None
    assert report["error_code"] is None
    latest_scan = scan_rows(env["reference"])[-1]
    assert report["finished_at"] == latest_scan[2]
    payload = json.dumps(report, sort_keys=True)
    assert len(payload.encode("utf-8")) <= 4096
    assert "Fichiers=" not in captured.out
    assert str(env["root"]) not in captured.out


@pytest.mark.parametrize("argv", [["--help"], ["extra"], ["--execute"]])
def test_r11_unexpected_arguments_refused(env, capsys, argv):
    before_scans = scan_rows(env["reference"])

    code, report, captured = run_console(capsys, argv)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.PRECONDITION
    assert report["outcome"] is None
    assert report["scan_id"] is None
    assert scan_rows(env["reference"]) == before_scans
    assert not (env["data"] / "backups").exists()


# R12 - Progression : JSONL strict sur stderr, schemas et bornes.

def test_r12_progression_schema(env, capsys):
    code, report, captured = run_console(capsys)
    assert code == 0

    events = []
    total = 0
    for line in captured.err.splitlines():
        total += len(line.encode("utf-8"))
        event = json.loads(line)
        events.append(event)
        phase, status = event["phase"], event["status"]
        if status in ("started", "failed"):
            assert set(event) == {"phase", "status"}
        else:
            assert set(event) == PHASE_SCHEMAS[(phase, status)]
        for name, value in event.items():
            if name not in ("phase", "status", "finished_at", "published"):
                assert strict_count(value), (phase, status, name)
    assert total <= 65536

    sequence = [(event["phase"], event["status"]) for event in events]
    assert sequence == [
        ("collection", "started"),
        ("collection", "ok"),
        ("qualification", "started"),
        ("qualification", "ok"),
        ("publication", "started"),
        ("publication", "ok"),
    ]
    collection = events[1]
    assert collection["observed"] == report["observed_count"]
    assert collection["cached"] == report["cached"]
    assert collection["hashed"] == report["hashed"]
    qualification = events[3]
    assert qualification["reference"] == report["reference_count"]
    assert qualification["added"] == report["added"]
    assert qualification["modified"] == report["modified"]
    assert qualification["removed"] == 0
    publication = events[5]
    assert publication["scan_id"] == report["scan_id"]
    assert publication["published"] is True
    finished = datetime.fromisoformat(publication["finished_at"])
    assert finished.tzinfo is not None
    latest_scan = scan_rows(env["reference"])[-1]
    assert (
        publication["finished_at"]
        == report["finished_at"]
        == latest_scan[2]
    )
    assert str(env["root"]) not in captured.err


# --- Qualification L6-03-M01-V2 ---

# B1 - Divergence de reference a nombre de lignes constant :
# erreur modifiee, statut de scan modifie, indexed_at modifie.

@pytest.mark.parametrize("mutation", ["error", "scan_status", "indexed_at"])
def test_b1_divergence_constant_row_count(
    env, monkeypatch, capsys, mutation
):
    victim = str(env["photos"] / "a.jpg")
    if mutation == "error":
        with closing(sqlite3.connect(env["reference"])) as other:
            other.execute(
                "INSERT INTO errors (path, error, updated_at)"
                " VALUES (?, ?, ?)",
                (victim, "seeded", "2026-01-01T00:00:00+00:00"),
            )
            other.commit()
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    class DivergingManager(console.LocalInventoryManager):
        def run(self, *args, **kwargs):
            result = super().run(*args, **kwargs)
            with closing(sqlite3.connect(env["reference"])) as other:
                if mutation == "error":
                    other.execute(
                        "UPDATE errors SET error=? WHERE path=?",
                        ("tampered", victim),
                    )
                elif mutation == "scan_status":
                    other.execute(
                        "UPDATE scan_history SET status='FAILED'"
                        " WHERE scan_id=?",
                        (before_scans[-1][0],),
                    )
                else:
                    other.execute(
                        "UPDATE assets SET indexed_at=?"
                        " WHERE path=?",
                        ("2026-01-01T00:00:00+00:00", victim),
                    )
                other.commit()
            return result

    monkeypatch.setattr(
        console,
        "LocalInventoryManager",
        lambda adapter, path: DivergingManager(adapter, path),
    )

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.PRECONDITION
    assert report["published"] is False
    assert len(asset_rows(env["reference"])) == len(before_rows)
    scans = scan_rows(env["reference"])
    assert len(scans) == len(before_scans)
    if mutation == "error":
        errors = fetch(
            env["reference"], "SELECT path, error FROM errors"
        )
        assert errors == [(victim, "tampered")]
    elif mutation == "scan_status":
        assert scans[0][3] == "FAILED"
    else:
        assert asset_rows(env["reference"])[victim][12] == (
            "2026-01-01T00:00:00+00:00"
        )


# B2 - Coherence finished_at : assertion stricte des trois valeurs
# (rapport terminal, evenement publication/ok, scan_history) deja
# presentee dans test_r11_terminal_contract_success et
# test_r12_progression_schema.


# B3 - Reference disparue avant publication : refus, aucune
# recreation de la base.

def test_b3_vanished_reference_not_recreated(env, monkeypatch, capsys):
    (env["photos"] / "c.jpg").write_bytes(b"photo c")

    class VanishingManager(console.LocalInventoryManager):
        def run(self, *args, **kwargs):
            result = super().run(*args, **kwargs)
            env["reference"].unlink()
            return result

    monkeypatch.setattr(
        console,
        "LocalInventoryManager",
        lambda adapter, path: VanishingManager(adapter, path),
    )

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.PRECONDITION
    assert report["published"] is False
    assert not env["reference"].exists()


# Recette ciblee - Erreur de lecture pendant la collecte : aucune
# publication partielle, reference et historique preserves.

def test_read_error_blocks_publication(env, request, capsys):
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    locked = env["photos"] / "c.jpg"
    locked.write_bytes(b"photo c")
    locked.chmod(0o000)
    request.addfinalizer(lambda: locked.chmod(0o644))

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


# Recette ciblee - Disparition du montage pendant le scan : aucune
# publication, reference preservee.

def test_mount_vanish_during_scan(env, monkeypatch, capsys):
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    (env["photos"] / "c.jpg").write_bytes(b"photo c")

    class VanishingMountManager(console.LocalInventoryManager):
        def run(self, *args, **kwargs):
            monkeypatch.setattr(
                Path, "is_mount", lambda self: False
            )
            return super().run(*args, **kwargs)

    monkeypatch.setattr(
        console,
        "LocalInventoryManager",
        lambda adapter, path: VanishingMountManager(adapter, path),
    )

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.DISK
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


# Recette ciblee - Publication incertaine : ENGINE_RESULT_UNKNOWN,
# published=null, aucune restauration automatique.

def test_uncertain_publication_no_restore(env, monkeypatch, capsys):
    before_rows = asset_rows(env["reference"])
    (env["photos"] / "c.jpg").write_bytes(b"photo c")
    reference_path = Path(env["reference"]).resolve()

    class UncertainConnection(sqlite3.Connection):
        def commit(self):
            sqlite3.Connection.commit(self)
            row = self.execute(
                "PRAGMA database_list"
            ).fetchone()
            if row[2] and Path(row[2]).resolve() == reference_path:
                raise OSError("injected uncertain publication")

    real_connect = sqlite3.connect

    def connect_uncertain(*args, **kwargs):
        kwargs.setdefault("factory", UncertainConnection)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect_uncertain)

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.UNKNOWN
    assert report["published"] is None
    assert report["scan_id"] is None
    assert report["finished_at"] is None
    after_rows = asset_rows(env["reference"])
    assert str(env["photos"] / "c.jpg") in after_rows
    for path, row in before_rows.items():
        assert after_rows[path] == row
    scans = scan_rows(env["reference"])
    assert len(scans) == 2
    assert scans[-1][3] == "COMPLETE"


# Recette ciblee - Lien symbolique dans le perimetre : refus,
# protections physiques conservees, reference preservee.

def test_symlink_in_scope_refused(env, capsys):
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    (env["photos"] / "link.jpg").symlink_to(
        env["photos"] / "a.jpg"
    )

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == console.DISK
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans
