import hashlib
import fcntl
import io
import json
import sqlite3
import sys
from contextlib import ExitStack, closing, redirect_stdout
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

import refresh_local_inventory_console as console
import refresh_heritage_console as heritage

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
    # Identite de volume simulee, deterministe et fiable : les
    # fixtures synthetiques ne dependent pas du systeme de fichiers.
    monkeypatch.setattr(
        console, "volume_identity",
        lambda root: "uuid:fixture-synthetique",
    )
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
    establish_scope(env, capsys)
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


# R04 - Fichier connu absent ou renomme : disparition qualifiee
# publiee, preuve persistante, aucune suppression physique.

def absence_rows(db_path):
    return fetch(
        db_path,
        "SELECT scan_id, path, md5, size, reason "
        "FROM absence_history ORDER BY absence_id",
    )


def scope_evidence_rows(db_path):
    tables = {
        row[0] for row in fetch(
            db_path,
            "SELECT name FROM sqlite_master WHERE type='table'",
        )
    }
    if "scope_evidence" not in tables:
        return []
    return fetch(
        db_path,
        "SELECT root, directories, extensions, volume_id "
        "FROM scope_evidence ORDER BY evidence_id",
    )


def establish_scope(env, capsys):
    """Premiere actualisation complete sans disparition :
    etablissement conservateur de la preuve de perimetre (B3)."""
    code, report, captured = run_console(capsys)
    assert code == 0
    assert report["outcome"] == "NO_CHANGE"
    assert len(scope_evidence_rows(env["reference"])) == 1


def test_r04_known_file_deleted_qualified(env, capsys):
    establish_scope(env, capsys)
    before_rows = asset_rows(env["reference"])
    victim = env["photos"] / "b.jpg"
    victim_md5 = hashlib.md5(b"photo b").hexdigest()
    victim.unlink()

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["status"] == "OK"
    assert report["outcome"] == "PUBLISHED"
    assert report["published"] is True
    assert report["qualified_for_absence"] is False
    assert report["reference_count"] == 2
    assert report["observed_count"] == 1
    assert report["added"] == 0
    assert report["modified"] == 0
    assert report["removed"] == 1
    assert report["observed_count"] == (
        report["reference_count"] + report["added"]
        - report["removed"]
    )

    after_rows = asset_rows(env["reference"])
    assert str(victim) not in after_rows
    assert str(env["photos"] / "a.jpg") in after_rows
    assert after_rows[str(env["photos"] / "a.jpg")] == (
        before_rows[str(env["photos"] / "a.jpg")]
    )

    proof = absence_rows(env["reference"])
    assert len(proof) == 1
    assert proof[0][1] == str(victim)
    assert proof[0][2] == victim_md5
    assert proof[0][3] == len(b"photo b")
    assert proof[0][4] == "PATH_ABSENT_CONTENT_GONE"
    scans = scan_rows(env["reference"])
    assert scans[-1][3] == "COMPLETE"
    assert report["scan_id"] == scans[-1][0]
    events = [json.loads(line) for line in captured.err.splitlines()]
    assert events[-3] == {
        "phase": "qualification", "status": "ok",
        "reference": 2, "observed": 1,
        "added": 0, "modified": 0, "removed": 1,
    }


def test_r04_known_file_renamed_moved(env, capsys):
    establish_scope(env, capsys)
    victim = env["photos"] / "b.jpg"
    victim_md5 = hashlib.md5(b"photo b").hexdigest()
    victim.rename(env["photos"] / "b-renamed.jpg")

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    assert report["added"] == 1
    assert report["removed"] == 1
    assert report["observed_count"] == 2

    after_rows = asset_rows(env["reference"])
    assert str(victim) not in after_rows
    assert str(env["photos"] / "b-renamed.jpg") in after_rows

    proof = absence_rows(env["reference"])
    assert len(proof) == 1
    assert proof[0][1] == str(victim)
    assert proof[0][2] == victim_md5
    # Contenu encore observe ailleurs : deplacement eventuel.
    assert proof[0][4] == "PATH_ABSENT_CONTENT_STILL_PRESENT"


def test_r04_duplicate_content_surviving_counts_as_moved(
    tmp_path, monkeypatch, capsys
):
    """Un autre exemplaire du meme contenu subsiste : la
    disparition est qualifiee deplacement eventuel."""
    env = build_env(
        tmp_path, monkeypatch,
        files={"a.jpg": b"same", "b.jpg": b"same"},
    )
    establish_scope(env, capsys)
    (env["photos"] / "b.jpg").unlink()

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    assert report["removed"] == 1
    assert report["added"] == 0

    proof = absence_rows(env["reference"])
    assert len(proof) == 1
    assert proof[0][4] == "PATH_ABSENT_CONTENT_STILL_PRESENT"


def test_r04_absence_persists_after_no_change(env, capsys):
    establish_scope(env, capsys)
    (env["photos"] / "b.jpg").unlink()

    code, report, captured = run_console(capsys)
    assert code == 0 and report["removed"] == 1
    proof = absence_rows(env["reference"])

    code, report, captured = run_console(capsys)
    assert code == 0
    assert report["outcome"] == "NO_CHANGE"
    assert report["removed"] == 0

    # Les preuves survivent a la publication NO_CHANGE.
    assert absence_rows(env["reference"]) == proof


def test_r04_removal_rollback(env, monkeypatch, capsys):
    establish_scope(env, capsys)
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    (env["photos"] / "b.jpg").unlink()

    def inject(db, published_source, diff, reference_count):
        raise console.ConsoleFailure(
            console.INCONSISTENT, "fault injected"
        )

    monkeypatch.setattr(console, "_final_consistency", inject)

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans
    tables = {
        row[0] for row in fetch(
            env["reference"],
            "SELECT name FROM sqlite_master WHERE type='table'",
        )
    }
    assert "absence_history" not in tables


def test_r04_unobserved_existing_file_blocks(
    env, monkeypatch, capsys
):
    """Scan incomplet (fichier present non parcouru) : jamais de
    disparition qualifiee."""
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    hidden = str(env["photos"] / "b.jpg")

    real_adapter = console.PhysicalInventoryAdapter

    class HidingAdapter(real_adapter):
        def iter_assets(self):
            for item in super().iter_assets():
                if item["path"] != hidden:
                    yield item

    monkeypatch.setattr(
        console, "PhysicalInventoryAdapter", HidingAdapter
    )

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


def test_r04_scope_changed_blocks(tmp_path, monkeypatch, capsys):
    """Perimetre configure modifie entre les deux executions :
    aucune disparition qualifiee."""
    env = build_env(tmp_path, monkeypatch)
    other = env["root"] / "Autres"
    other.mkdir()
    (other / "d.jpg").write_bytes(b"photo d")
    scope = json.loads(env["config"].read_text())
    scope["include_directories"] = ["Autres"]
    env["config"].write_text(json.dumps(scope))
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


def test_r04_inaccessible_directory_blocks(
    env, capsys, request
):
    """Repertoire inaccessible : jamais de disparition qualifiee."""
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    env["photos"].chmod(0o000)
    request.addfinalizer(lambda: env["photos"].chmod(0o755))

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.DISK
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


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


# --- Qualification L6-05-P02-M01-V2 ---

# B1 - Statistiques publiees : une generation locale publiee avec
# disparition est acceptee par le veritable qualificateur local de
# HERITAGE_REFRESH (reutilise par PLAN_SYNC), protections conservees.

def test_b1_published_generation_with_removal_accepted_by_heritage(
    env, capsys
):
    establish_scope(env, capsys)
    (env["photos"] / "b.jpg").unlink()

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    assert report["removed"] == 1
    assert report["errors"] == 0
    assert report["unseen_assets"] == 0
    assert report["observed_count"] == (
        report["reference_count"] + report["added"] - report["removed"]
    )

    count = fetch(env["reference"], "SELECT COUNT(*) FROM assets")[0][0]
    stats = json.loads(scan_rows(env["reference"])[-1][7])
    assert stats["processed"] == count
    assert stats["unseen_assets"] == 0
    assert stats["raw_unseen_assets"] == 1
    assert stats["qualified_removals"] == 1
    assert stats["qualified_replacements"] == 0

    with ExitStack() as stack:
        local = heritage._qualify_local(
            stack, env["data"], env["config"]
        )
    assert local["count"] == count


def test_b1_raw_counter_kept_for_audit_without_removal(env, capsys):
    code, report, captured = run_console(capsys)

    assert code == 0
    stats = json.loads(scan_rows(env["reference"])[-1][7])
    assert stats["unseen_assets"] == 0
    assert stats["raw_unseen_assets"] == 0
    assert stats["qualified_removals"] == 0
    assert stats["qualified_replacements"] == 0


# B2 - Remplacement de contenu au meme chemin.

def test_b2_metadata_only_change_has_no_evidence(env, capsys):
    (env["photos"] / "b.jpg").touch()

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    assert report["modified"] == 1
    assert report["added"] == 0
    assert report["removed"] == 0
    tables = {
        row[0] for row in fetch(
            env["reference"],
            "SELECT name FROM sqlite_master WHERE type='table'",
        )
    }
    assert "absence_history" not in tables


def test_b2_content_replaced_gone(env, capsys):
    establish_scope(env, capsys)
    victim = env["photos"] / "b.jpg"
    old_md5 = hashlib.md5(b"photo b").hexdigest()
    victim.write_bytes(b"photo b v2")

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    assert report["modified"] == 1
    assert report["added"] == 0
    # Un remplacement au meme chemin reste une modification,
    # jamais un retrait de ligne additionnel.
    assert report["removed"] == 0

    proof = absence_rows(env["reference"])
    assert proof == [(
        report["scan_id"], str(victim), old_md5, len(b"photo b"),
        "CONTENT_REPLACED_GONE",
    )]
    stats = json.loads(scan_rows(env["reference"])[-1][7])
    assert stats["qualified_replacements"] == 1
    assert stats["qualified_removals"] == 0
    assert stats["raw_unseen_assets"] == 0
    assert stats["unseen_assets"] == 0


def test_b2_content_replaced_still_present(tmp_path, monkeypatch, capsys):
    env = build_env(
        tmp_path, monkeypatch,
        files={"a.jpg": b"same", "b.jpg": b"same"},
    )
    establish_scope(env, capsys)
    victim = env["photos"] / "b.jpg"
    old_md5 = hashlib.md5(b"same").hexdigest()
    victim.write_bytes(b"other")

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["modified"] == 1
    assert report["removed"] == 0

    proof = absence_rows(env["reference"])
    assert proof == [(
        report["scan_id"], str(victim), old_md5, len(b"same"),
        "CONTENT_REPLACED_STILL_PRESENT",
    )]


def test_b2_replacement_evidence_persists_after_no_change(env, capsys):
    establish_scope(env, capsys)
    old_md5 = hashlib.md5(b"photo b").hexdigest()
    (env["photos"] / "b.jpg").write_bytes(b"photo b v2")

    code, report, captured = run_console(capsys)
    assert code == 0 and report["modified"] == 1
    proof = absence_rows(env["reference"])

    code, report, captured = run_console(capsys)
    assert code == 0
    assert report["outcome"] == "NO_CHANGE"
    assert report["modified"] == 0

    # Les preuves de remplacement survivent a la publication
    # NO_CHANGE.
    assert absence_rows(env["reference"]) == proof
    assert proof[0][2] == old_md5


# B3 - Qualification du perimetre et du support.

def test_b3_legacy_first_generation_without_evidence_refuses_removals(
    env, capsys
):
    """Base historique sans preuve de perimetre : disparitions
    refusees jusqu'a un etablissement conservateur."""
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    (env["photos"] / "b.jpg").unlink()

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans
    tables = {
        row[0] for row in fetch(
            env["reference"],
            "SELECT name FROM sqlite_master WHERE type='table'",
        )
    }
    assert "absence_history" not in tables
    assert "scope_evidence" not in tables


def test_b3_legacy_first_generation_without_removals_establishes(
    env, capsys
):
    (env["photos"] / "c.jpg").write_bytes(b"photo c")

    code, report, captured = run_console(capsys)

    assert code == 0
    assert report["outcome"] == "PUBLISHED"
    evidence = scope_evidence_rows(env["reference"])
    assert len(evidence) == 1
    root, directories, extensions, volume = evidence[0]
    assert root == str(env["root"])
    assert json.loads(directories) == [str(env["root"] / "Photos totales")]
    assert json.loads(extensions) == {
        "photo": [".jpg"],
        "video": [".mp4"],
    }
    assert volume == console.volume_identity(env["root"])


def test_b3_scope_change_with_old_paths_gone_refused(
    tmp_path, monkeypatch, capsys
):
    """Changement de perimetre alors que les anciens chemins
    n'existent plus : refus, aucune disparition qualifiee."""
    env = build_env(tmp_path, monkeypatch)
    establish_scope(env, capsys)
    (env["photos"] / "b.jpg").unlink()
    other = env["root"] / "Autres"
    other.mkdir()
    (other / "d.jpg").write_bytes(b"photo d")
    scope = json.loads(env["config"].read_text())
    scope["include_directories"] = ["Autres"]
    env["config"].write_text(json.dumps(scope))
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


def test_b3_media_replaced_between_generations_refused(
    env, monkeypatch, capsys
):
    """Remplacement du support entre deux generations : refus."""
    establish_scope(env, capsys)
    (env["photos"] / "c.jpg").write_bytes(b"photo c")
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])
    monkeypatch.setattr(
        console, "volume_identity", lambda root: "uuid:autre-support"
    )

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


def test_b3_file_reappearing_after_qualification_refused(
    env, monkeypatch, capsys
):
    """Reapparition d'un fichier apres qualification de son
    disparition : recontrole avant COMMIT, aucune publication."""
    establish_scope(env, capsys)
    victim = env["photos"] / "b.jpg"
    victim.unlink()
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    real_qualify = console._qualify

    def qualify_then_reappear(*args, **kwargs):
        diff = real_qualify(*args, **kwargs)
        victim.write_bytes(b"photo b")
        return diff

    monkeypatch.setattr(console, "_qualify", qualify_then_reappear)

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans
    tables = {
        row[0] for row in fetch(
            env["reference"],
            "SELECT name FROM sqlite_master WHERE type='table'",
        )
    }
    assert "absence_history" not in tables


def test_b3_stale_symlink_ambiguity_refused(env, capsys):
    """Chemin disparu remplace par un lien symbolique casse :
    ambigu, jamais qualifie disparu."""
    establish_scope(env, capsys)
    victim = env["photos"] / "b.jpg"
    victim.unlink()
    victim.symlink_to(env["photos"] / "absent.jpg")
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    code, report, captured = run_console(capsys)

    assert code == 1
    # Le lien symbolique dans le perimetre est refuse des la
    # collecte : aucune disparition qualifiee.
    assert report["error_code"] == console.DISK
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


# B3a - Sans identite persistante fiable du support (UUID), aucune
# disparition ni remplacement n'est qualifie ; une actualisation
# sans disparition reste autorisee sous les protections existantes.

def test_b3a_missing_reliable_uuid_refuses_disappearances(
    env, monkeypatch, capsys
):
    establish_scope(env, capsys)
    (env["photos"] / "b.jpg").unlink()
    monkeypatch.setattr(console, "volume_identity", lambda root: None)
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans

    # Sans disparition, l'actualisation reste autorisee.
    (env["photos"] / "b.jpg").write_bytes(b"photo b")
    code, report, captured = run_console(capsys)
    assert code == 0
    assert report["status"] == "OK"


def test_b3a_fallback_evidence_never_authorizes_removals(
    tmp_path, monkeypatch, capsys
):
    """Une preuve etablie sans UUID fiable n'est qu'une trace
    d'audit : elle n'autorise jamais une disparition ulterieure."""
    env = build_env(tmp_path, monkeypatch)
    monkeypatch.setattr(console, "volume_identity", lambda root: None)
    (env["photos"] / "c.jpg").write_bytes(b"photo c")

    code, report, captured = run_console(capsys)

    assert code == 0
    evidence = scope_evidence_rows(env["reference"])
    assert len(evidence) == 1
    assert evidence[0][3].startswith("fallback:")

    (env["photos"] / "b.jpg").unlink()
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


# B3b - Recontrole final avant COMMIT : toute divergence entraine
# un rollback.

def test_b3b_config_modified_during_scan_refused(
    env, monkeypatch, capsys
):
    establish_scope(env, capsys)
    (env["photos"] / "c.jpg").write_bytes(b"photo c")
    other = env["root"] / "Autres"
    other.mkdir()
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    real_qualify = console._qualify

    def qualify_then_change_config(*args, **kwargs):
        diff = real_qualify(*args, **kwargs)
        scope = json.loads(env["config"].read_text())
        scope["include_directories"] = ["Photos totales", "Autres"]
        env["config"].write_text(json.dumps(scope))
        return diff

    monkeypatch.setattr(console, "_qualify", qualify_then_change_config)

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans
    tables = {
        row[0] for row in fetch(
            env["reference"],
            "SELECT name FROM sqlite_master WHERE type='table'",
        )
    }
    assert "absence_history" not in tables


def test_b3b_media_identity_change_before_commit_refused(
    env, monkeypatch, capsys
):
    establish_scope(env, capsys)
    (env["photos"] / "b.jpg").unlink()
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    real_final = console._final_consistency

    def final_then_change_volume(*args, **kwargs):
        result = real_final(*args, **kwargs)
        monkeypatch.setattr(
            console, "volume_identity", lambda root: "uuid:autre-support"
        )
        return result

    monkeypatch.setattr(
        console, "_final_consistency", final_then_change_volume
    )

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans


def test_b3b_replaced_content_modified_again_refused(
    env, monkeypatch, capsys
):
    establish_scope(env, capsys)
    victim = env["photos"] / "b.jpg"
    # Remplacement reel du contenu, qualifie a la generation
    # suivante ; puis une nouvelle modification apres qualification.
    victim.write_bytes(b"photo bb")
    before_rows = asset_rows(env["reference"])
    before_scans = scan_rows(env["reference"])

    real_qualify = console._qualify

    def qualify_then_modify(*args, **kwargs):
        diff = real_qualify(*args, **kwargs)
        victim.write_bytes(b"photo bbb")
        return diff

    monkeypatch.setattr(console, "_qualify", qualify_then_modify)

    code, report, captured = run_console(capsys)

    assert code == 1
    assert report["error_code"] == console.INCONSISTENT
    assert report["published"] is False
    assert asset_rows(env["reference"]) == before_rows
    assert scan_rows(env["reference"]) == before_scans
    tables = {
        row[0] for row in fetch(
            env["reference"],
            "SELECT name FROM sqlite_master WHERE type='table'",
        )
    }
    assert "absence_history" not in tables
