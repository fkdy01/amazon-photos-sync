"""Tests synthetiques L6-05-P02-M02 (V2) : gestion patrimoniale
des disparitions et arbitrages.

V2 : une disparition bilaterale qualifiee (BOTH_ABSENT) est
acceptee automatiquement (decision DECIDED / ACCEPT_DISAPPEARANCE
identifiee comme automatique), sans arbitrage en attente.

Aucun appel Amazon, aucune base metier reelle, aucun transfert,
aucune suppression physique : les preuves P02-M01 (absence_history
cote local, absence_evidence cote Amazon) sont simulees dans des
bases synthetiques, comme les inventaires.
"""

import hashlib
import io
import json
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

import refresh_heritage_console as console

from amazon_sync import heritage_absence
from amazon_sync.heritage_store import HeritageStore
from amazon_sync.local_inventory import (
    LocalInventoryManager,
    fingerprint,
)
from amazon_sync.physical_inventory import PhysicalInventoryAdapter
from amazon_sync.qualified_publisher import (
    ABSENCE_DDL as REMOTE_ABSENCE_DDL,
    ABSENCE_REASON,
)
from refresh_local_inventory_console import (
    ABSENCE_DDL as LOCAL_ABSENCE_DDL,
)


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
    f"c{i}.jpg": f"contenu {i}".encode() * 7 for i in range(1, 9)
}
DISAPPEARING = tuple(f"c{i}.jpg" for i in range(1, 8))
KEEPER = "c8.jpg"


def iso_now():
    return datetime.now(timezone.utc).isoformat()


def build_env(tmp_path, monkeypatch, seed_files):
    """Environnement 100 % synthetique hors base operationnelle."""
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


def add_remote(env, amazon_id, filename):
    size = (env["photos"] / filename).stat().st_size
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "INSERT INTO assets (amazon_id, filename, md5, size, "
            "capture_date, indexed_at) VALUES (?, ?, ?, ?, NULL, ?)",
            (amazon_id, filename,
             env["md5"][filename], size, iso_now()),
        )
        db.commit()


def publish_remote(env):
    with closing(sqlite3.connect(env["amazon"])) as db:
        count = db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]
        cursor = db.execute(
            "INSERT INTO publication_history (kind, started_at, "
            "finished_at, published_at, previous_count, new_count, "
            "observed_count, report_json) "
            "VALUES ('FULL', ?, ?, ?, 0, ?, ?, '{}')",
            (iso_now(), iso_now(), iso_now(), count, count),
        )
        db.commit()
        return cursor.lastrowid


def prepare(env, remote):
    for amazon_id, filename in enumerate(remote, 1):
        add_remote(env, f"amazon-{amazon_id}", filename)
    publish_remote(env)


def insert_scan_generation(db, qualified=None):
    """Nouvelle generation locale complete, coherent avec assets.

    qualified=None : statistiques sans compteurs qualifies, comme
    les generations historiques ; sinon (removals, replacements)
    expose les compteurs P02-M01-V2.
    """
    count = db.execute(
        "SELECT COUNT(*) FROM assets"
    ).fetchone()[0]
    started_at = iso_now()
    finished_at = iso_now()
    stats = {
        "processed": count,
        "unseen_assets": 0,
        "errors": 0,
        "cache_errors": 0,
    }
    if qualified is not None:
        stats["qualified_removals"] = qualified[0]
        stats["qualified_replacements"] = qualified[1]
    cursor = db.execute(
        "INSERT INTO scan_history (started_at, finished_at, status,"
        " scan_limit, cleanup_requested, qualified_for_absence,"
        " stats_json, error_message)"
        " VALUES (?, ?, 'COMPLETE', NULL, 0, 0, ?, NULL)",
        (started_at, finished_at, json.dumps(stats)),
    )
    return cursor.lastrowid, started_at, finished_at


def insert_local_asset(db, name, payload):
    path = str(Path(name) if Path(name).is_absolute() else name)
    candidate = Path(path)
    info = candidate.stat()
    size, mtime_ns, ctime_ns, device, inode = fingerprint(info)
    md5 = hashlib.md5(payload).hexdigest()
    db.execute(
        "INSERT INTO assets (path, relative_path, filename, kind,"
        " extension, size, mtime_ns, ctime_ns, device, inode, md5,"
        " capture_date, indexed_at)"
        " VALUES (?, ?, ?, 'photo', '.jpg', ?, ?, ?, ?, ?, ?,"
        " NULL, ?)",
        (path, candidate.name, candidate.name, size, mtime_ns,
         ctime_ns, device, inode, md5, iso_now()),
    )
    return md5, size


def remove_local_content(env, names):
    """Simule P02-M01 cote local : retrait inventaire + preuve."""
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(LOCAL_ABSENCE_DDL)
        removed = []
        for name in names:
            path = str(env["photos"] / name)
            row = db.execute(
                "SELECT md5, size FROM assets WHERE path=?", (path,)
            ).fetchone()
            assert row is not None, name
            (env["photos"] / name).unlink()
            db.execute("DELETE FROM assets WHERE path=?", (path,))
            removed.append((path, row[0].lower(), row[1]))
        scan_id, started_at, finished_at = insert_scan_generation(
            db, qualified=(len(names), 0)
        )
        db.executemany(
            "INSERT INTO absence_history (scan_id, path, md5, size,"
            " reason, qualified_at, scan_started_at)"
            " VALUES (?, ?, ?, ?, 'PATH_ABSENT_CONTENT_GONE', ?, ?)",
            [
                (scan_id, path, md5, size, finished_at, started_at)
                for path, md5, size in removed
            ],
        )
        db.commit()
    return [(md5, size) for _, md5, size in removed]


def remove_remote_content(env, names):
    """Simule P02-M01 cote Amazon : retrait + absence_evidence."""
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(REMOTE_ABSENCE_DDL)
        removed = []
        for name in names:
            row = db.execute(
                "SELECT amazon_id, filename, md5, size FROM assets"
                " WHERE filename=?",
                (name,),
            ).fetchone()
            assert row is not None, name
            db.execute("DELETE FROM assets WHERE filename=?", (name,))
            removed.append(row)
        count = db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]
        started_at = iso_now()
        finished_at = iso_now()
        published_at = iso_now()
        cursor = db.execute(
            "INSERT INTO publication_history (kind, started_at,"
            " finished_at, published_at, previous_count, new_count,"
            " observed_count, report_json)"
            " VALUES ('FULL', ?, ?, ?, ?, ?, ?, '{}')",
            (
                started_at, finished_at, published_at,
                len(removed) + count, count, count,
            ),
        )
        publication_id = cursor.lastrowid
        db.executemany(
            "INSERT INTO absence_evidence (publication_id, amazon_id,"
            " filename, md5, size, reason, qualified_at, evidence_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    publication_id, amazon_id, filename,
                    md5.lower(), size, ABSENCE_REASON, finished_at,
                    f"evidence-{amazon_id}",
                )
                for amazon_id, filename, md5, size in removed
            ],
        )
        db.commit()
    return publication_id


def restore_local_content(env, name):
    """Reapparition locale : fichier, inventaire, nouvelle generation."""
    path = env["photos"] / name
    path.write_bytes(FILES[name])
    with closing(sqlite3.connect(env["local"])) as db:
        insert_local_asset(db, str(path), FILES[name])
        insert_scan_generation(db)
        db.commit()


def add_local_duplicate(env, source_name, dup_name):
    """Deuxieme copie physique du meme contenu, du meme cote LOCAL."""
    path = env["photos"] / dup_name
    path.write_bytes(FILES[source_name])
    with closing(sqlite3.connect(env["local"])) as db:
        insert_local_asset(db, str(path), FILES[source_name])
        insert_scan_generation(db)
        db.commit()


def latest_local_scan(env):
    with closing(sqlite3.connect(env["local"])) as db:
        return db.execute(
            "SELECT scan_id, started_at FROM scan_history"
            " ORDER BY scan_id DESC LIMIT 1"
        ).fetchone()


def latest_publication(env):
    with closing(sqlite3.connect(env["amazon"])) as db:
        return db.execute(
            "SELECT publication_id FROM publication_history"
            " ORDER BY publication_id DESC LIMIT 1"
        ).fetchone()[0]


def add_raw_local_evidence(
    env, scan_id, path, md5, size,
    reason="PATH_ABSENT_CONTENT_GONE",
    qualified_at=None,
    scan_started_at=None,
):
    """Preuve brute cote local ; horodatages par defaut issus de la
    generation referencee (contrat P02-M01). Renvoie qualified_at."""
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(LOCAL_ABSENCE_DDL)
        generation = db.execute(
            "SELECT started_at, finished_at FROM scan_history"
            " WHERE scan_id=?",
            (scan_id,),
        ).fetchone()
        default_qualified = (
            generation[1] if generation is not None else iso_now()
        )
        default_started = (
            generation[0] if generation is not None else iso_now()
        )
        effective_qualified = qualified_at or default_qualified
        db.execute(
            "INSERT INTO absence_history (scan_id, path, md5, size,"
            " reason, qualified_at, scan_started_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                scan_id, path, md5, size, reason,
                effective_qualified,
                scan_started_at or default_started,
            ),
        )
        db.commit()
    return effective_qualified


def add_raw_remote_evidence(
    env, publication_id, amazon_id, filename, md5, size,
    reason=ABSENCE_REASON,
    qualified_at=None,
    evidence_id=None,
):
    """Preuve brute cote Amazon ; qualified_at par defaut a la fin
    de la publication referencee (contrat P02-M01). Renvoie
    qualified_at."""
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(REMOTE_ABSENCE_DDL)
        publication = db.execute(
            "SELECT finished_at FROM publication_history"
            " WHERE publication_id=?",
            (publication_id,),
        ).fetchone()
        effective_qualified = qualified_at or (
            publication[0] if publication is not None else iso_now()
        )
        db.execute(
            "INSERT INTO absence_evidence (publication_id, amazon_id,"
            " filename, md5, size, reason, qualified_at, evidence_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                publication_id, amazon_id, filename, md5, size,
                reason, effective_qualified,
                evidence_id or f"raw-{amazon_id}",
            ),
        )
        db.commit()
    return effective_qualified


def heritage_tables(env):
    with closing(sqlite3.connect(env["heritage"])) as db:
        return {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }


def heritage_dump(env):
    with closing(sqlite3.connect(env["heritage"])) as db:
        present = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        return {
            table: db.execute(f"SELECT * FROM {table}").fetchall()
            for table in (
                "contents", "locations", "events",
                "deletion_requests", "refresh_history",
                "absence_processing", "arbitrations",
            ) if table in present
        }


def processing_rows(env):
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        if "absence_processing" not in heritage_tables(env):
            return []
        return db.execute(
            "SELECT * FROM absence_processing ORDER BY processing_id"
        ).fetchall()


def arbitration_rows(env):
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        if "arbitrations" not in heritage_tables(env):
            return []
        return db.execute(
            "SELECT * FROM arbitrations ORDER BY arbitration_id"
        ).fetchall()


def location_rows(env, md5=None):
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        query = """
            SELECT c.md5, l.backend, l.locator, l.observed_state,
                   l.first_seen, l.last_seen
            FROM locations l JOIN contents c USING (content_id)
        """
        parameters = ()
        if md5 is not None:
            query += " WHERE c.md5=?"
            parameters = (md5,)
        return db.execute(query + " ORDER BY l.location_id",
                          parameters).fetchall()


def events_of_type(env, event_type):
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        return db.execute(
            "SELECT event_id, content_id, event_type, details_json"
            " FROM events WHERE event_type=? ORDER BY event_id",
            (event_type,),
        ).fetchall()


def latest_stats(env):
    with closing(sqlite3.connect(env["heritage"])) as db:
        row = db.execute(
            "SELECT stats_json FROM refresh_history"
            " ORDER BY refresh_id DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    return json.loads(row[0])


def content_ids(env):
    with closing(sqlite3.connect(env["heritage"])) as db:
        return {
            row[0]: (row[1], row[2])
            for row in db.execute(
                "SELECT content_id, md5, size FROM contents"
            )
        }


def sole_arbitration(env):
    rows = arbitration_rows(env)
    assert len(rows) == 1
    return rows[0]


def decide(env, arbitration_id, decision, decided_by="testeur"):
    with HeritageStore(env["heritage"]) as store:
        return heritage_absence.decide_arbitration(
            store, arbitration_id, decision, decided_by
        )


def run_console(capsys):
    code = console.main([])
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0]), captured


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


def publish_env(env, capsys, outcome="PUBLISHED"):
    code, report, captured = run_console(capsys)
    assert code == 0
    assert_terminal(report, captured, code, "OK")
    assert report["outcome"] == outcome
    return report


def disappearing_identities(env):
    return {
        (env["md5"][name], len(FILES[name]))
        for name in DISAPPEARING
    }


def setup_full_env(tmp_path, monkeypatch, capsys, seed_files):
    env = build_env(tmp_path, monkeypatch, seed_files)
    prepare(env, remote=tuple(seed_files))
    publish_env(env, capsys)
    return env


# ----------------------------------------------------------------------
# Scenarios patrimoniaux des disparitions qualifiees.
# ----------------------------------------------------------------------

def test_300_seven_historical_keep_contents_absent_both_sides(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys, seed_files=tuple(FILES)
    )
    before = heritage_dump(env)

    remove_local_content(env, DISAPPEARING)
    remove_remote_content(env, DISAPPEARING)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["outcome"] == "PUBLISHED"
    assert report["contents_added"] == 0
    assert report["locations_added"] == 0

    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 14, "applied": 14, "already_absent": 0,
        "superseded": 0, "no_location": 0,
    }
    # "opened" compte les enregistrements d'arbitrage crees : ici
    # sept decisions automatiques nees DECIDED (V2).
    assert stats["arbitrations"] == {
        "opened": 7, "reused": 0, "obsolete": 0,
    }
    assert report["events_added"] == 21

    # Tracabilite : chaque preuve traitee exactement une fois.
    processed = processing_rows(env)
    assert len(processed) == 14
    assert len({(row["source"], row["evidence_pk"])
                for row in processed}) == 14
    assert all(
        row["outcome"] == "ABSENT_APPLIED" for row in processed
    )
    assert all(row["evidence_digest"] for row in processed)

    # Emplacements transities vers ABSENT, historique integre.
    contents_by_id = content_ids(env)
    expected = disappearing_identities(env)
    disappearing_ids = {
        content_id
        for content_id, identity in contents_by_id.items()
        if identity in expected
    }
    assert len(disappearing_ids) == 7
    before_locations = {
        (row[1], row[2], row[3]): row for row in before["locations"]
    }
    absent_count = 0
    after = heritage_dump(env)
    for row in after["locations"]:
        previous = before_locations[(row[1], row[2], row[3])]
        if row[1] in disappearing_ids:
            assert row[4] == "ABSENT"
            assert row[5] == previous[5]
            assert row[6] == previous[6]
            absent_count += 1
        else:
            assert row[4] == "PRESENT"
    assert absent_count == 14

    # Contenu historique KEEP preserve (seule last_seen bouge),
    # Keeper intact des deux cotes.
    def stable(rows):
        return [tuple(row[:6]) + tuple(row[7:]) for row in rows]

    assert stable(after["contents"]) == stable(before["contents"])
    assert all(row[7] == "KEEP" for row in after["contents"])
    keeper_identity = (env["md5"][KEEPER], len(FILES[KEEPER]))
    keeper_id = next(
        content_id
        for content_id, identity in contents_by_id.items()
        if identity == keeper_identity
    )
    assert (env["photos"] / KEEPER).exists()
    with closing(sqlite3.connect(env["amazon"])) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0] == 1

    # Disparitions bilaterales automatiquement acceptees : sept
    # decisions DECIDED / ACCEPT_DISAPPEARANCE, aucun arbitrage en
    # attente, aucune intention de restauration ni demande de
    # suppression, par identite de contenu (MD5 + taille).
    arbitrations = arbitration_rows(env)
    assert len(arbitrations) == 7
    assert {row["content_id"] for row in arbitrations} == (
        disappearing_ids
    )
    assert all(row["situation"] == "BOTH_ABSENT"
               for row in arbitrations)
    assert all(row["status"] == "DECIDED" for row in arbitrations)
    assert all(row["decision"] == "ACCEPT_DISAPPEARANCE"
               for row in arbitrations)
    assert all(
        row["decided_by"] == heritage_absence.AUTO_DECIDED_BY
        for row in arbitrations
    )
    assert all(row["decided_at"] is not None for row in arbitrations)
    assert all(
        json.loads(row["details_json"])["automatic"] is True
        for row in arbitrations
    )
    situation = json.loads(arbitrations[0]["situation_json"])
    assert situation["situation"] == "BOTH_ABSENT"
    assert situation["present"] == []
    assert situation["absent"] == ["AMAZON", "LOCAL"]
    assert len(situation["evidence"]["LOCAL"]) == 1
    assert len(situation["evidence"]["AMAZON"]) == 1

    # Keeper non bloque : aucun arbitrage ni traitement pour lui.
    assert all(row["content_id"] != keeper_id
               for row in arbitrations)
    assert all(row["content_id"] != keeper_id
               for row in processed)

    # Evenements et conservation historique.
    assert len(events_of_type(env, "LOCATION_ABSENT")) == 14
    assert len(events_of_type(env, "ARBITRATION_OPENED")) == 0
    decided_events = events_of_type(env, "ARBITRATION_DECIDED")
    assert len(decided_events) == 7
    assert all(
        json.loads(row["details_json"])["automatic"] is True
        for row in decided_events
    )
    assert {tuple(row) for row in before["events"]} <= {
        tuple(row) for row in after["events"]
    }
    assert after["deletion_requests"] == []


def test_301_evidence_processing_idempotent(tmp_path, monkeypatch, capsys):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys, seed_files=tuple(FILES)
    )
    remove_local_content(env, DISAPPEARING)
    remove_remote_content(env, DISAPPEARING)
    publish_env(env, capsys)
    stats = latest_stats(env)
    assert stats["absences"]["processed"] == 14
    # Sept decisions automatiques enregistrees des la premiere
    # actualisation, aucun arbitrage en attente.
    rows = arbitration_rows(env)
    assert len(rows) == 7
    assert all(
        row["status"] == "DECIDED"
        and row["decision"] == "ACCEPT_DISAPPEARANCE"
        and row["decided_by"] == heritage_absence.AUTO_DECIDED_BY
        for row in rows
    )
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 7
    before = heritage_dump(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["outcome"] == "NO_CHANGE"
    assert report["events_added"] == 0

    stats = latest_stats(env)
    assert stats["absences"]["processed"] == 0
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 7, "obsolete": 0,
    }

    after = heritage_dump(env)
    assert after["absence_processing"] == before["absence_processing"]
    assert after["arbitrations"] == before["arbitrations"]
    # La decision automatique n'est ni dupliquee ni reappliquee.
    assert len(arbitration_rows(env)) == 7
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 7
    # Seul last_seen du Keeper (observe a chaque actualisation) bouge.
    def stable_locations(rows):
        return [tuple(row[:6]) + tuple(row[7:]) for row in rows]

    assert stable_locations(after["locations"]) == (
        stable_locations(before["locations"])
    )
    assert after["events"] == before["events"]
    assert len(after["refresh_history"]) == (
        len(before["refresh_history"]) + 1
    )


def test_302_multiple_generations_before_heritage_refresh(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys, seed_files=tuple(FILES)
    )
    # Deux generations d'inventaire precedent l'actualisation
    # patrimoniale, de chaque cote.
    remove_local_content(env, ("c1.jpg",))
    remove_local_content(env, ("c2.jpg",))
    remove_remote_content(env, ("c1.jpg",))
    remove_remote_content(env, ("c2.jpg",))

    publish_env(env, capsys)
    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 4, "applied": 4, "already_absent": 0,
        "superseded": 0, "no_location": 0,
    }
    assert stats["arbitrations"] == {
        "opened": 2, "reused": 0, "obsolete": 0,
    }

    processed = processing_rows(env)
    assert len(processed) == 4
    assert sum(1 for row in processed
               if row["source"] == "LOCAL") == 2
    assert sum(1 for row in processed
               if row["source"] == "AMAZON") == 2
    assert all(row["outcome"] == "ABSENT_APPLIED"
               for row in processed)

    identities = {
        (env["md5"][name], len(FILES[name]))
        for name in ("c1.jpg", "c2.jpg")
    }
    contents_by_id = content_ids(env)
    affected_ids = {
        content_id
        for content_id, identity in contents_by_id.items()
        if identity in identities
    }
    assert len(affected_ids) == 2
    arbitrations = arbitration_rows(env)
    assert len(arbitrations) == 2
    assert {row["content_id"] for row in arbitrations} == (
        affected_ids
    )
    assert all(row["situation"] == "BOTH_ABSENT"
               and row["status"] == "DECIDED"
               and row["decision"] == "ACCEPT_DISAPPEARANCE"
               and row["decided_by"] == (
                   heritage_absence.AUTO_DECIDED_BY
               )
               for row in arbitrations)


@pytest.mark.parametrize("variant", [
    "local_md5", "local_size", "local_timestamp",
    "local_generation", "remote_md5", "remote_generation",
    "local_failed_generation", "local_unqualified_generation",
    "local_timestamp_mismatch", "remote_unqualified_publication",
    "remote_incremental_publication",
])
def test_303_invalid_evidence_refuses_publication(
    tmp_path, monkeypatch, capsys, variant
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    before = heritage_dump(env)
    scan_id, _ = latest_local_scan(env)
    c1_path = str(env["photos"] / "c1.jpg")
    c1_md5 = env["md5"]["c1.jpg"]
    c1_size = len(FILES["c1.jpg"])

    if variant == "local_md5":
        add_raw_local_evidence(env, scan_id, c1_path, "z" * 32,
                               c1_size)
    elif variant == "local_size":
        add_raw_local_evidence(env, scan_id, c1_path, c1_md5, -1)
    elif variant == "local_timestamp":
        add_raw_local_evidence(
            env, scan_id, c1_path, c1_md5, c1_size,
            qualified_at="2026-01-01T00:00:00",
        )
    elif variant == "local_generation":
        add_raw_local_evidence(env, 9999, c1_path, c1_md5, c1_size)
    elif variant == "remote_md5":
        add_raw_remote_evidence(
            env, latest_publication(env), "amazon-invalide",
            "c1.jpg", "z" * 32, c1_size,
        )
    elif variant == "remote_generation":
        add_raw_remote_evidence(
            env, 9999, "amazon-invalide", "c1.jpg", c1_md5, c1_size,
        )
    elif variant == "local_failed_generation":
        # Generation FAILED non derniere : la qualification console
        # passe, le refus doit venir de la preuve elle-meme.
        with closing(sqlite3.connect(env["local"])) as db:
            cursor = db.execute(
                "INSERT INTO scan_history (started_at, finished_at,"
                " status, scan_limit, cleanup_requested,"
                " qualified_for_absence, stats_json, error_message)"
                " VALUES (?, ?, 'FAILED', NULL, 0, 0, ?, ?)",
                (
                    iso_now(), iso_now(),
                    json.dumps({
                        "processed": 0, "unseen_assets": 0,
                        "errors": 0, "cache_errors": 0,
                    }),
                    "panne synthetique",
                ),
            )
            failed_scan_id = cursor.lastrowid
            insert_scan_generation(db)
            db.commit()
        add_raw_local_evidence(
            env, failed_scan_id, c1_path, c1_md5, c1_size
        )
    elif variant == "local_unqualified_generation":
        # Convention qualified_for_absence=false : une generation
        # qui l'aurait eleve ne peut jamais fonder une preuve.
        with closing(sqlite3.connect(env["local"])) as db:
            count = db.execute(
                "SELECT COUNT(*) FROM assets"
            ).fetchone()[0]
            cursor = db.execute(
                "INSERT INTO scan_history (started_at, finished_at,"
                " status, scan_limit, cleanup_requested,"
                " qualified_for_absence, stats_json, error_message)"
                " VALUES (?, ?, 'COMPLETE', NULL, 0, 1, ?, NULL)",
                (
                    iso_now(), iso_now(),
                    json.dumps({
                        "processed": count, "unseen_assets": 0,
                        "errors": 0, "cache_errors": 0,
                    }),
                ),
            )
            unqualified_scan_id = cursor.lastrowid
            insert_scan_generation(db)
            db.commit()
        add_raw_local_evidence(
            env, unqualified_scan_id, c1_path, c1_md5, c1_size
        )
    elif variant == "local_timestamp_mismatch":
        # scan_started_at incoherent avec la generation referencee.
        add_raw_local_evidence(
            env, scan_id, c1_path, c1_md5, c1_size,
            scan_started_at=iso_now(),
        )
    elif variant == "remote_unqualified_publication":
        with closing(sqlite3.connect(env["amazon"])) as db:
            count = db.execute(
                "SELECT COUNT(*) FROM assets"
            ).fetchone()[0]
            cursor = db.execute(
                "INSERT INTO publication_history (kind, started_at,"
                " finished_at, published_at, previous_count,"
                " new_count, observed_count, qualified_for_absence,"
                " report_json)"
                " VALUES ('FULL', ?, ?, ?, 0, ?, ?, 1, '{}')",
                (iso_now(), iso_now(), iso_now(), count, count),
            )
            unqualified_publication = cursor.lastrowid
            db.commit()
        add_raw_remote_evidence(
            env, unqualified_publication, "amazon-invalide",
            "c1.jpg", c1_md5, c1_size,
        )
    elif variant == "remote_incremental_publication":
        # Seule une publication de type complet FULL peut fonder
        # une preuve de disparition.
        with closing(sqlite3.connect(env["amazon"])) as db:
            count = db.execute(
                "SELECT COUNT(*) FROM assets"
            ).fetchone()[0]
            cursor = db.execute(
                "INSERT INTO publication_history (kind, started_at,"
                " finished_at, published_at, previous_count,"
                " new_count, observed_count, qualified_for_absence,"
                " report_json)"
                " VALUES ('INCREMENTAL', ?, ?, ?, 0, ?, ?, 0, '{}')",
                (iso_now(), iso_now(), iso_now(), count, count),
            )
            incremental_publication = cursor.lastrowid
            db.commit()
        add_raw_remote_evidence(
            env, incremental_publication, "amazon-invalide",
            "c1.jpg", c1_md5, c1_size,
        )
    else:
        raise AssertionError(variant)

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"
    assert report["published"] is False
    assert_terminal(report, captured, code, "FAIL")

    # Aucun effet patrimonial : etat integre, tables additives
    # vides (la publication refusee n'a pas ete comitee).
    assert heritage_dump(env) == before
    after = heritage_dump(env)
    assert after.get("absence_processing", []) == []
    assert after.get("arbitrations", []) == []


def test_304_reappeared_content_supersedes_evidence(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    # Disparition puis reapparition avant l'actualisation
    # patrimoniale : la preuve est coherente avec un inventaire
    # qui republie l'identite.
    remove_local_content(env, ("c1.jpg",))
    restore_local_content(env, "c1.jpg")

    # La preuve supersedee ne produit aucun changement patrimonial.
    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 1, "applied": 0, "already_absent": 0,
        "superseded": 1, "no_location": 0,
    }
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 0, "obsolete": 0,
    }

    processed = processing_rows(env)
    assert len(processed) == 1
    assert processed[0]["outcome"] == "SUPERSEDED_PRESENT"
    assert processed[0]["content_id"] is not None

    # Aucune transition : le contenu reste presents des deux cotes.
    states = {
        (row["backend"], row["locator"])
        for row in location_rows(env, env["md5"]["c1.jpg"])
    }
    assert states == {
        ("LOCAL", str(env["photos"] / "c1.jpg")),
        ("AMAZON", "amazon-1"),
    }
    assert all(row["observed_state"] == "PRESENT"
               for row in location_rows(env, env["md5"]["c1.jpg"]))
    assert arbitration_rows(env) == []
    assert events_of_type(env, "LOCATION_ABSENT") == []


def test_305_reappearance_invalidates_pending_arbitration(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    remove_remote_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    first = sole_arbitration(env)
    assert first["situation"] == "BOTH_ABSENT"
    assert first["status"] == "DECIDED"
    assert first["decision"] == "ACCEPT_DISAPPEARANCE"
    assert first["decided_by"] == heritage_absence.AUTO_DECIDED_BY

    # Reapparition locale : la situation change, l'arbitrage
    # automatiquement decide ne peut plus etre reutilise.
    restore_local_content(env, "c1.jpg")
    publish_env(env, capsys)
    stats = latest_stats(env)
    assert stats["absences"]["processed"] == 0
    assert stats["arbitrations"] == {
        "opened": 1, "reused": 0, "obsolete": 1,
    }

    rows = arbitration_rows(env)
    assert len(rows) == 2
    obsolete_row = next(
        row for row in rows if row["arbitration_id"] == first["arbitration_id"]
    )
    assert obsolete_row["status"] == "OBSOLETE"
    current = next(
        row for row in rows
        if row["arbitration_id"] != first["arbitration_id"]
    )
    assert current["situation"] == "AMAZON_ABSENT"
    assert current["status"] == "PENDING"
    assert current["decision"] is None

    # Le cote local est de nouveau present, le cote Amazon reste
    # absent avec ses dates preservees.
    states = {
        (row["backend"], row["observed_state"])
        for row in location_rows(env, env["md5"]["c1.jpg"])
    }
    assert states == {("LOCAL", "PRESENT"), ("AMAZON", "ABSENT")}
    assert len(events_of_type(env, "ARBITRATION_OBSOLETE")) == 1
    # Seule la reapparition ouvre un arbitrage : la decision
    # automatique initiale n'a produit aucun ARBITRATION_OPENED.
    assert len(events_of_type(env, "ARBITRATION_OPENED")) == 1
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 1


def test_306_single_side_absence_situation(tmp_path, monkeypatch, capsys):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    # Seul le cote local est absent : Amazon conserve la copie.
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    stats = latest_stats(env)
    assert stats["absences"]["applied"] == 1
    assert stats["arbitrations"]["opened"] == 1

    arbitration = sole_arbitration(env)
    assert arbitration["situation"] == "LOCAL_ABSENT"
    assert arbitration["status"] == "PENDING"
    states = {
        (row["backend"], row["observed_state"])
        for row in location_rows(env, env["md5"]["c1.jpg"])
    }
    assert states == {("LOCAL", "ABSENT"), ("AMAZON", "PRESENT")}

    # Acceptation de disparition impossible quand un cote subsiste.
    with pytest.raises(ValueError, match="incompatible"):
        decide(env, arbitration["arbitration_id"],
               "ACCEPT_DISAPPEARANCE")
    assert sole_arbitration(env)["status"] == "PENDING"


def test_307_deletion_request_is_not_physical_execution(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)

    result = decide(
        env, arbitration["arbitration_id"], "REQUEST_DELETION"
    )
    assert result["decision"] == "REQUEST_DELETION"
    assert result["status"] == "DECIDED"

    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        requests = db.execute(
            "SELECT * FROM deletion_requests"
        ).fetchall()
    assert len(requests) == 1
    request = requests[0]
    assert request["status"] == "PENDING_REVIEW"
    assert request["requested_by"] == "HERITAGE_ARBITRATION"
    reason = json.loads(request["reason"])
    assert reason["remaining_backend"] == "AMAZON"
    assert reason["arbitration_id"] == arbitration["arbitration_id"]
    assert "aucune execution physique autorisee" in reason["note"]

    decided = sole_arbitration(env)
    assert decided["status"] == "DECIDED"
    assert decided["decision"] == "REQUEST_DELETION"
    assert decided["decided_by"] == "testeur"
    assert decided["decided_at"] is not None
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 1

    # Aucune autorisation d'execution : pas de doublon, rien n'est
    # supprime physiquement ni dans les inventaires sources.
    with pytest.raises(ValueError, match="not pending"):
        decide(env, arbitration["arbitration_id"], "REQUEST_DELETION")
    with closing(sqlite3.connect(env["heritage"])) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM deletion_requests"
        ).fetchone()[0] == 1
    with closing(sqlite3.connect(env["amazon"])) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0] == 2
    assert (env["photos"] / KEEPER).exists()


def test_308_restore_decision_is_intention_only(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)

    decide(env, arbitration["arbitration_id"], "RESTORE")
    # La restauration n'est qu'une intention : aucun fichier, aucun
    # etat patrimonial modifie, aucune demande de suppression.
    assert not (env["photos"] / "c1.jpg").exists()
    states = {
        (row["backend"], row["observed_state"])
        for row in location_rows(env, env["md5"]["c1.jpg"])
    }
    assert states == {("LOCAL", "ABSENT"), ("AMAZON", "PRESENT")}
    assert heritage_dump(env)["deletion_requests"] == []

    # Actualisation ulterieure : decision memorisee reutilisee,
    # aucune nouvelle sollicitation.
    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 1, "obsolete": 0,
    }
    decided = sole_arbitration(env)
    assert decided["status"] == "DECIDED"
    assert decided["decision"] == "RESTORE"


def test_309_accepted_gap_memorised_without_resolicitation(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    decide(env, arbitration["arbitration_id"], "ACCEPT_GAP")

    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 1, "obsolete": 0,
    }
    rows = arbitration_rows(env)
    assert len(rows) == 1
    assert rows[0]["arbitration_id"] == arbitration["arbitration_id"]
    assert rows[0]["status"] == "DECIDED"
    assert rows[0]["decision"] == "ACCEPT_GAP"
    # Aucune nouvelle sollicitation : pas d'evenement ulterieure.
    assert len(events_of_type(env, "ARBITRATION_OPENED")) == 1
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 1


def test_310_obsolete_decision_never_reused(tmp_path, monkeypatch, capsys):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    remove_remote_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    first = sole_arbitration(env)
    assert first["status"] == "DECIDED"
    assert first["decision"] == "ACCEPT_DISAPPEARANCE"
    assert first["decided_by"] == heritage_absence.AUTO_DECIDED_BY

    # Changement de situation : la decision memorisee devient
    # obsolete et ne doit jamais ete reappliquee.
    restore_local_content(env, "c1.jpg")
    publish_env(env, capsys)
    rows = arbitration_rows(env)
    assert len(rows) == 2
    obsolete_row = next(
        row for row in rows
        if row["arbitration_id"] == first["arbitration_id"]
    )
    assert obsolete_row["status"] == "OBSOLETE"
    assert obsolete_row["decision"] == "ACCEPT_DISAPPEARANCE"
    current = next(
        row for row in rows
        if row["arbitration_id"] != first["arbitration_id"]
    )
    assert current["status"] == "PENDING"
    assert current["decision"] is None

    # Situation inchangee : l'arbitrage courant est reutilise, la
    # decision obsolete reste archivee sans effet.
    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 1, "obsolete": 0,
    }
    rows = arbitration_rows(env)
    assert len(rows) == 2
    # La decision automatique obsolete reste archivee sans etre
    # reappliquee ; l'arbitrage courant attend toujours.
    assert obsolete_row["status"] == "OBSOLETE"
    assert obsolete_row["decision"] == "ACCEPT_DISAPPEARANCE"
    assert current["status"] == "PENDING"
    assert current["decision"] is None
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 1


def test_311_restore_refused_when_both_sides_absent(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    remove_remote_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    assert arbitration["situation"] == "BOTH_ABSENT"

    # Disparition bilaterale : decision automatique enregistree
    # des l'actualisation, sans sollicitation utilisateur.
    assert arbitration["status"] == "DECIDED"
    assert arbitration["decision"] == "ACCEPT_DISAPPEARANCE"
    assert arbitration["decided_by"] == (
        heritage_absence.AUTO_DECIDED_BY
    )
    assert arbitration["decided_at"] is not None

    # Aucune sollicitation possible : la ligne nee DECIDED refuse
    # toute decision ulterieure, y compris une restauration ;
    # aucune intention de restauration ni demande de suppression.
    for decision in ("RESTORE", "ACCEPT_GAP", "REQUEST_DELETION",
                     "ACCEPT_DISAPPEARANCE"):
        with pytest.raises(ValueError, match="not pending"):
            decide(env, arbitration["arbitration_id"], decision)
    assert sole_arbitration(env)["status"] == "DECIDED"
    assert heritage_dump(env)["deletion_requests"] == []

    # Garde de situation preservee pour les chemins manuels :
    # seul ACCEPT_DISAPPEARANCE reste associe a BOTH_ABSENT.
    assert heritage_absence.SITUATION_DECISIONS[
        "BOTH_ABSENT"
    ] == frozenset({"ACCEPT_DISAPPEARANCE"})


def test_312_only_affected_contents_are_touched(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys, seed_files=tuple(FILES)
    )
    remove_local_content(env, ("c1.jpg",))
    remove_remote_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    first = sole_arbitration(env)
    assert first["situation"] == "BOTH_ABSENT"

    # Nouvelle disparition sur un autre contenu : seul c2 est
    # traite, l'arbitrage de c1 est reutilise, les autres contenus
    # ne sont ni bloques ni modifies.
    remove_local_content(env, ("c2.jpg",))
    before = heritage_dump(env)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["outcome"] == "PUBLISHED"

    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 1, "applied": 1, "already_absent": 0,
        "superseded": 0, "no_location": 0,
    }
    assert stats["arbitrations"] == {
        "opened": 1, "reused": 1, "obsolete": 0,
    }
    assert report["events_added"] == 2

    contents_by_id = content_ids(env)
    c2_identity = (env["md5"]["c2.jpg"], len(FILES["c2.jpg"]))
    c2_id = next(
        content_id
        for content_id, identity in contents_by_id.items()
        if identity == c2_identity
    )
    after = heritage_dump(env)
    new_events = after["events"][len(before["events"]):]
    assert {row[1] for row in new_events} == {c2_id}

    rows = arbitration_rows(env)
    assert len(rows) == 2
    kept = next(
        row for row in rows
        if row["arbitration_id"] == first["arbitration_id"]
    )
    assert kept["status"] == "DECIDED"
    assert kept["decision"] == "ACCEPT_DISAPPEARANCE"
    assert kept["situation"] == "BOTH_ABSENT"
    new_arbitration = next(
        row for row in rows
        if row["arbitration_id"] != first["arbitration_id"]
    )
    assert new_arbitration["content_id"] == c2_id
    assert new_arbitration["situation"] == "LOCAL_ABSENT"
    assert new_arbitration["status"] == "PENDING"

    # Contenus non concernes integralement preserves.
    untouched = [
        f"c{i}.jpg" for i in range(3, 8)
    ] + [KEEPER]
    for name in untouched:
        md5 = env["md5"][name]
        assert all(
            row["observed_state"] == "PRESENT"
            for row in location_rows(env, md5)
        )
    # Seuls les contenus concernes sont traites ou bloques :
    # 2 preuves pour c1 (deux cotes) puis 1 preuve pour c2.
    processed = processing_rows(env)
    assert len(processed) == 3
    assert {row["content_id"] for row in processed} == {
        first["content_id"], c2_id
    }


def test_313_mid_processing_failure_rolls_back_everything(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", "c2.jpg", "c3.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg", "c2.jpg", "c3.jpg"))
    before = heritage_dump(env)

    original = HeritageStore.record_event
    counter = {"absent": 0}

    def failing_record_event(self, content_id, event_type,
                             details=None):
        if event_type == "LOCATION_ABSENT":
            counter["absent"] += 1
            if counter["absent"] == 3:
                raise RuntimeError("panne synthetique")
        return original(self, content_id, event_type, details)

    monkeypatch.setattr(
        HeritageStore, "record_event", failing_record_event
    )

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_INCONSISTENT"
    assert report["published"] is False
    assert_terminal(report, captured, code, "FAIL")

    # Rollback integral : aucune trace partielle des disparitions.
    # Les tables additives, deja creees par la publication
    # precedente, restent vides.
    after = heritage_dump(env)
    assert after == before
    assert after.get("absence_processing", []) == []
    assert after.get("arbitrations", []) == []
    assert all(
        row["observed_state"] == "PRESENT"
        for row in location_rows(env, env["md5"]["c1.jpg"])
    )
    # Les preuves sources ne sont pas modifiees par la console.
    with closing(sqlite3.connect(env["local"])) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM absence_history"
        ).fetchone()[0] == 3


def test_314_evidence_without_historical_location(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    scan_id, _ = latest_local_scan(env)
    qualified_at = add_raw_local_evidence(
        env, scan_id, str(env["photos"] / "inconnu.jpg"),
        "a" * 32, 777,
    )

    report = publish_env(env, capsys, outcome="PUBLISHED")
    assert report["contents_added"] == 1
    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 1, "applied": 0, "already_absent": 0,
        "superseded": 0, "no_location": 1,
    }
    assert stats["arbitrations"] == {"opened": 1, "reused": 0,
                                     "obsolete": 0}

    processed = processing_rows(env)
    assert len(processed) == 1
    assert processed[0]["outcome"] == "NO_HISTORICAL_LOCATION"
    # B4 : l'identite de la preuve est conservee durablement ;
    # aucun contenu n'est invente par absence de localisation.
    assert processed[0]["content_id"] is not None

    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        registered = db.execute(
            "SELECT * FROM contents WHERE md5=?", ("a" * 32,)
        ).fetchall()
    assert len(registered) == 1
    content = registered[0]
    assert content["content_id"] == processed[0]["content_id"]
    assert content["size"] == 777
    # Aucune presence actuelle ni date d'observation physique
    # inventee : premieres et dernieres observations valent la date
    # de qualification de la preuve ; metadames physiques nuls.
    assert content["first_seen"] == qualified_at
    assert content["last_seen"] == qualified_at
    assert content["reference_filename"] is None
    assert content["capture_date"] is None
    assert content["desired_state"] == "KEEP"
    # Aucune localisation inventee, aucun fichier cree.
    assert location_rows(env, "a" * 32) == []
    assert not (env["photos"] / "inconnu.jpg").exists()

    # La prise en compte dans les arbitrages est permise : absence
    # locale qualifiee, aucune presence Amazon -> disparition
    # bilaterale, decision automatique.
    arbitration = sole_arbitration(env)
    assert arbitration["content_id"] == processed[0]["content_id"]
    assert arbitration["situation"] == "BOTH_ABSENT"
    assert arbitration["status"] == "DECIDED"
    assert arbitration["decision"] == "ACCEPT_DISAPPEARANCE"
    assert arbitration["decided_by"] == (
        heritage_absence.AUTO_DECIDED_BY
    )
    situation = json.loads(arbitration["situation_json"])
    assert situation["present"] == []
    assert situation["absent"] == ["LOCAL"]
    assert situation["evidence"]["LOCAL"] == [
        processed[0]["evidence_pk"]
    ]
    assert situation["evidence"]["AMAZON"] == []
    assert heritage_dump(env)["deletion_requests"] == []

    registered_events = events_of_type(
        env, "CONTENT_EVIDENCE_REGISTERED"
    )
    assert len(registered_events) == 1
    assert registered_events[0]["content_id"] == (
        processed[0]["content_id"]
    )
    decided_events = events_of_type(env, "ARBITRATION_DECIDED")
    assert len(decided_events) == 1
    assert json.loads(
        decided_events[0]["details_json"]
    )["automatic"] is True
    assert events_of_type(env, "LOCATION_ABSENT") == []
    # Contenus historiques intacts.
    assert all(
        row["observed_state"] == "PRESENT"
        for row in location_rows(env, env["md5"]["c1.jpg"])
    )
    assert all(
        row["observed_state"] == "PRESENT"
        for row in location_rows(env, env["md5"][KEEPER])
    )

    # Idempotence : preuves et situation inchangees, la decision
    # automatique est reuseee sans duplication.
    before = heritage_dump(env)
    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 0, "applied": 0, "already_absent": 0,
        "superseded": 0, "no_location": 0,
    }
    assert stats["arbitrations"] == {"opened": 0, "reused": 1,
                                     "obsolete": 0}
    after = heritage_dump(env)
    # Les contenus ne sont ni dupliques ni retires ; seule
    # l'actualisation usuelle de last_seen sur les observations
    # positives peut différer.
    assert len(after["contents"]) == len(before["contents"])
    with closing(sqlite3.connect(env["heritage"])) as db:
        registered_after = db.execute(
            "SELECT content_id, md5, size, first_seen, last_seen,"
            " reference_filename, capture_date, desired_state"
            " FROM contents WHERE md5=?", ("a" * 32,)
        ).fetchall()
    assert registered_after == [(
        processed[0]["content_id"], "a" * 32, 777, qualified_at,
        qualified_at, None, None, "KEEP",
    )]
    assert after["arbitrations"] == before["arbitrations"]
    assert after["absence_processing"] == (
        before["absence_processing"]
    )
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 1


def test_315_duplicate_copy_same_side_needs_no_arbitration(
    tmp_path, monkeypatch, capsys
):
    env = build_env(
        tmp_path, monkeypatch, seed_files=("c1.jpg", KEEPER)
    )
    # Deuxieme copie locale du meme contenu ; c1 n'existe jamais
    # cote Amazon.
    add_local_duplicate(env, "c1.jpg", "c1-dup.jpg")
    prepare(env, remote=(KEEPER,))
    publish_env(env, capsys)
    assert len(location_rows(env, env["md5"]["c1.jpg"])) == 2

    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 1, "applied": 1, "already_absent": 0,
        "superseded": 0, "no_location": 0,
    }
    # Une autre copie du contenu reste presente du meme cote :
    # aucune demande d'arbitrage.
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 0, "obsolete": 0,
    }
    assert arbitration_rows(env) == []

    states = {
        (row["locator"], row["observed_state"])
        for row in location_rows(env, env["md5"]["c1.jpg"])
    }
    assert states == {
        (str(env["photos"] / "c1.jpg"), "ABSENT"),
        (str(env["photos"] / "c1-dup.jpg"), "PRESENT"),
    }
    assert len(events_of_type(env, "LOCATION_ABSENT")) == 1


def test_316_amazon_only_content_bilateral_absence_auto_accepted(
    tmp_path, monkeypatch, capsys
):
    env = build_env(tmp_path, monkeypatch, seed_files=(KEEPER,))
    # c1 historiquement present uniquement cote Amazon ; Keeper
    # maintient l'inventaire Amazon non vide.
    add_remote(env, "amazon-1", KEEPER)
    add_remote(env, "amazon-c1", "c1.jpg")
    publish_remote(env)
    # c1 n'a jamais existe cote local : retire de l'inventaire
    # local sans preuve de disparition.
    (env["photos"] / "c1.jpg").unlink()
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute("DELETE FROM assets WHERE filename=?", ("c1.jpg",))
        insert_scan_generation(db)
        db.commit()

    publish_env(env, capsys)
    c1_md5 = env["md5"]["c1.jpg"]
    c1_identity = (c1_md5, len(FILES["c1.jpg"]))
    c1_id = next(
        content_id
        for content_id, identity in content_ids(env).items()
        if identity == c1_identity
    )
    assert {
        (row["backend"], row["locator"], row["observed_state"])
        for row in location_rows(env, c1_md5)
    } == {("AMAZON", "amazon-c1", "PRESENT")}
    # Aucune preuve qualifiee : aucun traitement, aucun arbitrage.
    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 0, "applied": 0, "already_absent": 0,
        "superseded": 0, "no_location": 0,
    }
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 0, "obsolete": 0,
    }
    assert arbitration_rows(env) == []
    assert events_of_type(env, "ARBITRATION_OPENED") == []
    assert events_of_type(env, "ARBITRATION_DECIDED") == []

    # Disparition qualifiee cote Amazon : c1 est desormais absent
    # des deux inventaires qualifies.
    remove_remote_content(env, ("c1.jpg",))

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["outcome"] == "PUBLISHED"

    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 1, "applied": 1, "already_absent": 0,
        "superseded": 0, "no_location": 0,
    }
    # Disparition bilaterale : decision automatique enregistree
    # des l'actualisation, sans sollicitation utilisateur.
    assert stats["arbitrations"] == {
        "opened": 1, "reused": 0, "obsolete": 0,
    }
    assert {
        (row["backend"], row["locator"], row["observed_state"])
        for row in location_rows(env, c1_md5)
    } == {("AMAZON", "amazon-c1", "ABSENT")}

    arbitration = sole_arbitration(env)
    assert arbitration["content_id"] == c1_id
    assert arbitration["situation"] == "BOTH_ABSENT"
    assert arbitration["status"] == "DECIDED"
    assert arbitration["decision"] == "ACCEPT_DISAPPEARANCE"
    assert arbitration["decided_by"] == (
        heritage_absence.AUTO_DECIDED_BY
    )
    assert arbitration["decided_at"] is not None
    assert (
        json.loads(arbitration["details_json"])["automatic"] is True
    )
    situation = json.loads(arbitration["situation_json"])
    assert situation["situation"] == "BOTH_ABSENT"
    assert situation["present"] == []
    assert situation["absent"] == ["AMAZON"]
    assert situation["evidence"]["LOCAL"] == []
    assert len(situation["evidence"]["AMAZON"]) == 1
    # Aucune intention de restauration ni demande de suppression.
    assert heritage_dump(env)["deletion_requests"] == []
    assert len(events_of_type(env, "LOCATION_ABSENT")) == 1
    assert events_of_type(env, "ARBITRATION_OPENED") == []
    decided_events = events_of_type(env, "ARBITRATION_DECIDED")
    assert len(decided_events) == 1
    assert json.loads(
        decided_events[0]["details_json"]
    )["automatic"] is True
    # Keeper intact des deux cotes.
    assert all(
        row["observed_state"] == "PRESENT"
        for row in location_rows(env, env["md5"][KEEPER])
    )

    # Idempotence : situation inchangee, la decision automatique
    # est reuseee sans duplication ni modification.
    before = heritage_dump(env)
    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 0, "applied": 0, "already_absent": 0,
        "superseded": 0, "no_location": 0,
    }
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 1, "obsolete": 0,
    }
    after = heritage_dump(env)
    assert after["arbitrations"] == before["arbitrations"]
    assert after["absence_processing"] == (
        before["absence_processing"]
    )
    assert after["deletion_requests"] == before["deletion_requests"]
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 1


def test_317_b4_unknown_location_for_known_content(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    scan_id, _ = latest_local_scan(env)
    # Preuve qualifiee portant sur un emplacement historiquement
    # inconnu pour un contenu deja connu du patrimoine.
    add_raw_local_evidence(
        env, scan_id, str(env["photos"] / "deplace.jpg"),
        env["md5"]["c1.jpg"], len(FILES["c1.jpg"]),
    )

    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["absences"] == {
        "processed": 1, "applied": 0, "already_absent": 0,
        "superseded": 0, "no_location": 1,
    }
    assert stats["arbitrations"] == {"opened": 0, "reused": 0,
                                     "obsolete": 0}

    processed = processing_rows(env)
    assert len(processed) == 1
    assert processed[0]["outcome"] == "NO_HISTORICAL_LOCATION"
    c1_identity = (env["md5"]["c1.jpg"], len(FILES["c1.jpg"]))
    c1_id = next(
        content_id
        for content_id, identity in content_ids(env).items()
        if identity == c1_identity
    )
    assert processed[0]["content_id"] == c1_id
    # Aucune invention : ni localisation, ni transition, ni
    # arbitrage ; le contenu reste presents des deux cotes.
    assert location_rows(env, env["md5"]["c1.jpg"]) != []
    assert all(
        row["observed_state"] == "PRESENT"
        for row in location_rows(env, env["md5"]["c1.jpg"])
    )
    assert arbitration_rows(env) == []
    assert events_of_type(env, "LOCATION_ABSENT") == []
    assert events_of_type(env, "CONTENT_EVIDENCE_REGISTERED") == []


def test_318_b1b_mutated_historical_evidence_refuses_publication(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    assert processing_rows(env) != []
    before = heritage_dump(env)

    # Mutation inexpliquee d'une preuve deja consommee : la
    # publication est refusee, aucune trace partielle.
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(
            "UPDATE absence_history SET md5=?", ("b" * 32,)
        )
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"
    assert report["published"] is False
    assert_terminal(report, captured, code, "FAIL")
    assert heritage_dump(env) == before


def test_319_b1b_vanished_historical_evidence_refuses_publication(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_remote_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    assert processing_rows(env) != []
    before = heritage_dump(env)

    # Disparition inexpliquee d'une preuve deja consommee.
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute("DELETE FROM absence_evidence")
        db.commit()

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"
    assert report["published"] is False
    assert_terminal(report, captured, code, "FAIL")
    assert heritage_dump(env) == before


def test_320_b2a_arbitration_without_historical_location_decidable(
    tmp_path, monkeypatch, capsys
):
    env = build_env(tmp_path, monkeypatch, seed_files=(KEEPER,))
    add_remote(env, "amazon-1", KEEPER)
    add_remote(env, "amazon-c1", "c1.jpg")
    publish_remote(env)
    # c1 n'entre jamais dans l'inventaire local : elle n'aura
    # aucun emplacement patrimonial local historique.
    (env["photos"] / "c1.jpg").unlink()
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute("DELETE FROM assets WHERE filename=?", ("c1.jpg",))
        insert_scan_generation(db)
        db.commit()
    publish_env(env, capsys)

    scan_id, _ = latest_local_scan(env)
    add_raw_local_evidence(
        env, scan_id, str(env["photos"] / "c1.jpg"),
        env["md5"]["c1.jpg"], len(FILES["c1.jpg"]),
    )
    publish_env(env, capsys)

    processed = processing_rows(env)
    assert len(processed) == 1
    assert processed[0]["outcome"] == "NO_HISTORICAL_LOCATION"
    assert processed[0]["content_id"] is not None
    # Aucun emplacement local historique : la situation reste
    # LOCAL_ABSENT (presence Amazon prouvee, disparition locale
    # qualifiee) et doit rester decidedable.
    arbitration = sole_arbitration(env)
    assert arbitration["situation"] == "LOCAL_ABSENT"
    assert arbitration["status"] == "PENDING"
    situation = json.loads(arbitration["situation_json"])
    assert situation["present"] == ["AMAZON"]
    assert situation["absent"] == ["LOCAL"]

    result = decide(
        env, arbitration["arbitration_id"], "REQUEST_DELETION"
    )
    assert result["decision"] == "REQUEST_DELETION"
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        request = db.execute(
            "SELECT * FROM deletion_requests"
        ).fetchone()
    assert request["status"] == "PENDING_REVIEW"
    reason = json.loads(request["reason"])
    assert reason["remaining_backend"] == "AMAZON"
    # Aucune suppression physique : la copie Amazon subsiste.
    with closing(sqlite3.connect(env["amazon"])) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0] == 2


def test_321_b2b_uncertain_state_blocks_auto_acceptance(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", "c2.jpg", KEEPER),
    )
    c1_id = next(
        content_id
        for content_id, identity in content_ids(env).items()
        if identity == (env["md5"]["c1.jpg"],
                        len(FILES["c1.jpg"]))
    )

    # c1 quitte l'inventaire local sans preuve qualifiee ; son
    # emplacement local passe en etat UNKNOWN et n'est plus
    # reobserve, donc l'etat incertain persiste. La disparition
    # Amazon qualifiee ne doit jamais produire d'acceptation
    # automatique ni d'intention de restauration ou de suppression.
    (env["photos"] / "c1.jpg").unlink()
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(
            "DELETE FROM assets WHERE filename=?", ("c1.jpg",)
        )
        insert_scan_generation(db)
        db.commit()
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE locations SET observed_state='UNKNOWN'"
            " WHERE content_id=? AND backend='LOCAL'",
            (c1_id,),
        )
        db.commit()
    remove_remote_content(env, ("c1.jpg",))
    publish_env(env, capsys)

    # L'emplacement local reste incertain, pas qualifie absent.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        c1_local = db.execute(
            "SELECT observed_state FROM locations"
            " WHERE content_id=? AND backend='LOCAL'",
            (c1_id,),
        ).fetchone()
    assert c1_local["observed_state"] == "UNKNOWN"

    assert all(
        row["content_id"] != c1_id for row in arbitration_rows(env)
    )
    assert events_of_type(env, "ARBITRATION_DECIDED") == []
    assert heritage_dump(env)["deletion_requests"] == []

    # c2 : disparition locale qualifiee -> arbitrage LOCAL_ABSENT
    # en attente.
    remove_local_content(env, ("c2.jpg",))
    publish_env(env, capsys)
    c2_id = next(
        content_id
        for content_id, identity in content_ids(env).items()
        if identity == (env["md5"]["c2.jpg"],
                        len(FILES["c2.jpg"]))
    )
    second = next(
        row for row in arbitration_rows(env)
        if row["content_id"] == c2_id
    )
    assert second["situation"] == "LOCAL_ABSENT"
    assert second["status"] == "PENDING"

    # Passage en etat incertain : la situation change, l'arbitrage
    # en attente devient obsolete sans aucune decision.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE locations SET observed_state='UNKNOWN'"
            " WHERE content_id=? AND backend='LOCAL'",
            (c2_id,),
        )
        db.commit()
    publish_env(env, capsys)

    rows = arbitration_rows(env)
    assert len(rows) == 1
    assert rows[0]["arbitration_id"] == second["arbitration_id"]
    assert rows[0]["status"] == "OBSOLETE"
    assert events_of_type(env, "ARBITRATION_DECIDED") == []
    assert events_of_type(env, "ARBITRATION_OBSOLETE") != []
    assert heritage_dump(env)["deletion_requests"] == []
    # Keeper intact des deux cotes.
    assert all(
        row["observed_state"] == "PRESENT"
        for row in location_rows(env, env["md5"][KEEPER])
    )


def test_322_b3_obsolete_arbitration_cancels_its_deletion_request(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    assert arbitration["situation"] == "LOCAL_ABSENT"
    decide(env, arbitration["arbitration_id"], "REQUEST_DELETION")

    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        linked = db.execute(
            "SELECT * FROM deletion_requests"
        ).fetchone()
    assert linked["status"] == "PENDING_REVIEW"
    c1_id = linked["content_id"]

    # Demande independante : raison sans reference d'arbitrage.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "INSERT INTO deletion_requests (content_id, status,"
            " requested_at, requested_by, reason)"
            " VALUES (?, 'PENDING_REVIEW', ?, 'testeur', ?)",
            (
                c1_id,
                iso_now(),
                json.dumps({"source": "controle_independant"}),
            ),
        )
        db.commit()

    # Reapparition du contenu : l'arbitrage devient obsolete et la
    # demande liee doit etre annulee, transactionnellement et de
    # facon auditee.
    restore_local_content(env, "c1.jpg")
    publish_env(env, capsys)

    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        requests = db.execute(
            "SELECT * FROM deletion_requests ORDER BY request_id"
        ).fetchall()
    assert len(requests) == 2
    by_id = {row["request_id"]: row for row in requests}
    assert by_id[linked["request_id"]]["status"] == "CANCELLED"
    independent = next(
        row for row in requests
        if row["request_id"] != linked["request_id"]
    )
    assert independent["status"] == "PENDING_REVIEW"

    cancelled_events = events_of_type(env, "DELETION_REQUEST_CANCELLED")
    assert len(cancelled_events) == 1
    details = json.loads(cancelled_events[0]["details_json"])
    assert details["request_id"] == linked["request_id"]
    assert details["arbitration_id"] == arbitration["arbitration_id"]

    rows = arbitration_rows(env)
    assert len(rows) == 1
    assert rows[0]["status"] == "OBSOLETE"
    # Aucune execution physique : le fichier est revenu, rien n'a
    # ete supprime.
    assert (env["photos"] / "c1.jpg").exists()


def test_323_r1a_remote_evidence_dated_before_generation_refused(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    # Disparition bilaterale de c1 : sans correction, la situation
    # produirait une acceptation automatique ACCEPT_DISAPPEARANCE.
    remove_local_content(env, ("c1.jpg",))
    remove_remote_content(env, ("c1.jpg",))
    # Anomalie R1a : preuve Amazon datant de 1990, associee a une
    # publication de 2026. Contrat du producteur P02-M01 : la fin
    # de la preuve est nee entre la fin du scan de staging de la
    # publication et sa publication effective.
    with closing(sqlite3.connect(env["amazon"])) as db:
        cursor = db.execute(
            "UPDATE absence_evidence"
            " SET qualified_at='1990-01-01T00:00:00+00:00'"
        )
        assert cursor.rowcount == 1
        db.commit()
    before = heritage_dump(env)

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"
    assert report["published"] is False
    assert_terminal(report, captured, code, "FAIL")

    # Refus integral : aucune acceptation automatique, aucun effet
    # patrimonial, tables additives vides.
    assert heritage_dump(env) == before
    assert arbitration_rows(env) == []
    assert processing_rows(env) == []


@pytest.mark.parametrize(
    "removals, replacements", [(0, 0), (0, 1), (2, 0)]
)
def test_324_r1b_local_counters_inconsistent_with_evidence_refused(
    tmp_path, monkeypatch, capsys, removals, replacements
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    # Anomalie R1b : la generation porte des compteurs qualifies
    # incoherents avec sa preuve PATH_ABSENT_CONTENT_GONE :
    # compteurs a zero malgre une preuve, compteurs superieurs aux
    # preuves, ou encore declassage entre classes (remplacements
    # declares malgre une seule preuve PATH_ABSENT).
    with closing(sqlite3.connect(env["local"])) as db:
        row = db.execute(
            "SELECT stats_json FROM scan_history"
            " ORDER BY scan_id DESC"
        ).fetchone()
        stats = json.loads(row[0])
        assert stats["qualified_removals"] == 1
        stats["qualified_removals"] = removals
        stats["qualified_replacements"] = replacements
        cursor = db.execute(
            "UPDATE scan_history SET stats_json=?"
            " WHERE scan_id=(SELECT MAX(scan_id) FROM scan_history)",
            (json.dumps(stats),),
        )
        assert cursor.rowcount == 1
        db.commit()
    before = heritage_dump(env)

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"
    assert report["published"] is False
    assert_terminal(report, captured, code, "FAIL")

    # Refus integral : aucune transition, aucun arbitrage, aucune
    # trace additive.
    assert heritage_dump(env) == before
    assert arbitration_rows(env) == []
    assert processing_rows(env) == []


def test_325_r2_only_strictly_linked_requests_cancelled(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    assert arbitration["situation"] == "LOCAL_ABSENT"
    assert arbitration["arbitration_id"] == 1
    decide(env, arbitration["arbitration_id"], "REQUEST_DELETION")

    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        linked = db.execute(
            "SELECT * FROM deletion_requests"
        ).fetchone()
        assert linked["requested_by"] == (
            heritage_absence.DELETION_REQUEST_BY
        )
        c1_id = linked["content_id"]
        # Demande d'un autre auteur portant le meme identifiant
        # d'arbitrage : elle ne doit jamais etre annulee.
        db.execute(
            "INSERT INTO deletion_requests (content_id, status,"
            " requested_at, requested_by, reason)"
            " VALUES (?, 'PENDING_REVIEW', ?, 'operateur_externe', ?)",
            (
                c1_id,
                iso_now(),
                json.dumps({
                    "arbitration_id": arbitration["arbitration_id"],
                }),
            ),
        )
        # Demande HERITAGE_ARBITRATION dont l'arbitration_id est un
        # booleen JSON : egalite Python avec 1, mais type strict
        # refuse.
        db.execute(
            "INSERT INTO deletion_requests (content_id, status,"
            " requested_at, requested_by, reason)"
            " VALUES (?, 'PENDING_REVIEW', ?, ?, ?)",
            (
                c1_id,
                iso_now(),
                heritage_absence.DELETION_REQUEST_BY,
                '{"arbitration_id": true}',
            ),
        )
        db.commit()

    # Reapparition : l'arbitrage devient obsolete ; seule la demande
    # strictement liee est annulee.
    restore_local_content(env, "c1.jpg")
    publish_env(env, capsys)

    with closing(sqlite3.connect(env["heritage"])) as db:
        db.row_factory = sqlite3.Row
        requests = db.execute(
            "SELECT * FROM deletion_requests ORDER BY request_id"
        ).fetchall()
    assert len(requests) == 3
    by_id = {row["request_id"]: row for row in requests}
    assert by_id[linked["request_id"]]["status"] == "CANCELLED"
    preserved = [
        row for row in requests
        if row["request_id"] != linked["request_id"]
    ]
    assert all(row["status"] == "PENDING_REVIEW" for row in preserved)
    assert {row["requested_by"] for row in preserved} == {
        "operateur_externe", heritage_absence.DELETION_REQUEST_BY,
    }

    cancelled_events = events_of_type(env, "DELETION_REQUEST_CANCELLED")
    assert len(cancelled_events) == 1
    details = json.loads(cancelled_events[0]["details_json"])
    assert details["request_id"] == linked["request_id"]
    assert details["arbitration_id"] == arbitration["arbitration_id"]

    rows = arbitration_rows(env)
    assert len(rows) == 1
    assert rows[0]["status"] == "OBSOLETE"
    assert (env["photos"] / "c1.jpg").exists()


@pytest.mark.parametrize("drop_table", [False, True])
def test_326_r1c_qualified_counters_without_evidence_refused(
    tmp_path, monkeypatch, capsys, drop_table
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    # Anomalie R1c : la generation porte des compteurs qualifies non
    # nuls (1, 0) mais toutes ses preuves disparaissent avant leur
    # premiere consommation, y compris lorsque la table des preuves
    # est entierement absente. Le controle ne doit pas dependre de
    # l'existence d'une preuve pour inspecter la generation.
    with closing(sqlite3.connect(env["local"])) as db:
        if drop_table:
            db.execute("DROP TABLE absence_history")
        else:
            cursor = db.execute("DELETE FROM absence_history")
            assert cursor.rowcount == 1
        db.commit()
    before = heritage_dump(env)

    code, report, captured = run_console(capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "HERITAGE_SOURCE_INCONSISTENT"
    assert report["published"] is False
    assert_terminal(report, captured, code, "FAIL")

    # Refus integral : aucune transition, aucun arbitrage, aucune
    # trace additive.
    assert heritage_dump(env) == before
    assert arbitration_rows(env) == []
    assert processing_rows(env) == []


def test_327_r1c_zero_counters_without_evidence_stay_valid(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    # Garde anti-severite : une generation portant des compteurs a
    # zero sans preuve reste valide, comme les generations
    # historiques sans compteurs.
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(LOCAL_ABSENCE_DDL)
        insert_scan_generation(db, qualified=(0, 0))
        db.commit()

    publish_env(env, capsys, outcome="NO_CHANGE")
    assert arbitration_rows(env) == []
    assert processing_rows(env) == []


def test_328_accept_gap_reused_when_proofs_renewed(
    tmp_path, monkeypatch, capsys
):
    """D41=B : preuves qualifiees renouvelees mais realite
    fonctionnelle identique : la decision ACCEPT_GAP memorisee est
    reutilisee, sans obsolescence ni nouvelle sollicitation."""
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    assert arbitration["situation"] == "LOCAL_ABSENT"
    decide(env, arbitration["arbitration_id"], "ACCEPT_GAP")

    # Preuve qualifiee renouvelee : nouvelle generation avec
    # compteurs, meme contenu, meme disparition fonctionnelle.
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(LOCAL_ABSENCE_DDL)
        scan_id, _, _ = insert_scan_generation(db, qualified=(1, 0))
        db.commit()
    add_raw_local_evidence(
        env, scan_id, str(env["photos"] / "c1.jpg"),
        env["md5"]["c1.jpg"], len(FILES["c1.jpg"]),
    )

    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 1, "obsolete": 0,
    }
    assert stats["absences"]["already_absent"] == 1
    rows = arbitration_rows(env)
    assert len(rows) == 1
    assert rows[0]["arbitration_id"] == arbitration["arbitration_id"]
    assert rows[0]["status"] == "DECIDED"
    assert rows[0]["decision"] == "ACCEPT_GAP"
    # Aucune nouvelle sollicitation ulterieure.
    assert len(events_of_type(env, "ARBITRATION_OPENED")) == 1
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 1


def test_329_reappearance_then_new_disappearance(
    tmp_path, monkeypatch, capsys
):
    """D41=B : la reapparition obsolette la decision ACCEPT_GAP ;
    une disparition ulterieure ouvre un nouvel arbitrage."""
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    decide(env, arbitration["arbitration_id"], "ACCEPT_GAP")

    restore_local_content(env, "c1.jpg")
    publish_env(env, capsys)
    rows = arbitration_rows(env)
    # Les deux cotes sont de nouveau presentes : la decision
    # memorisee est obsoletsee, sans nouvel arbitrage.
    assert len(rows) == 1
    assert rows[0]["status"] == "OBSOLETE"
    assert rows[0]["decision"] == "ACCEPT_GAP"

    # Nouvelle disparition locale : la situation change de nouveau,
    # aucun arbitrage n'est reutilise.
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    rows = arbitration_rows(env)
    assert len(rows) == 2
    assert rows[0]["status"] == "OBSOLETE"
    assert rows[1]["status"] == "PENDING"
    assert rows[1]["decision"] is None
    assert rows[1]["situation"] == "LOCAL_ABSENT"


def test_330_side_inversion_never_reuses_decision(
    tmp_path, monkeypatch, capsys
):
    """D41=B : une inversion de cote n'est jamais une situation
    fonctionnelle identique ; aucune decision n'est reappliquee."""
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    decide(env, arbitration["arbitration_id"], "ACCEPT_GAP")

    # Disparition bilaterale : acceptation automatique, la decision
    # ACCEPT_GAP devient obsolete.
    remove_remote_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    rows = arbitration_rows(env)
    assert len(rows) == 2
    assert rows[0]["status"] == "OBSOLETE"
    assert rows[0]["decision"] == "ACCEPT_GAP"
    assert rows[1]["status"] == "DECIDED"
    assert rows[1]["decision"] == "ACCEPT_DISAPPEARANCE"
    assert rows[1]["decided_by"] == heritage_absence.AUTO_DECIDED_BY

    # Reapparition locale : la situation devient AMAZON_ABSENT, un
    # nouvel arbitrage est ouvert, aucune decision reutilisee.
    restore_local_content(env, "c1.jpg")
    publish_env(env, capsys)
    rows = arbitration_rows(env)
    assert len(rows) == 3
    assert rows[1]["status"] == "OBSOLETE"
    assert rows[2]["status"] == "PENDING"
    assert rows[2]["decision"] is None
    assert rows[2]["situation"] == "AMAZON_ABSENT"


def test_331_bilateral_absence_after_accept_gap_auto_accepted(
    tmp_path, monkeypatch, capsys
):
    """D41=B : le passage en disparition bilaterale qualifiee apres
    ACCEPT_GAP produit la decision automatique ACCEPT_DISAPPEARANCE,
    l'ancienne decision obsoletee."""
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    decide(env, arbitration["arbitration_id"], "ACCEPT_GAP")

    remove_remote_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    rows = arbitration_rows(env)
    assert len(rows) == 2
    assert rows[0]["status"] == "OBSOLETE"
    assert rows[0]["decision"] == "ACCEPT_GAP"
    auto = rows[1]
    assert auto["status"] == "DECIDED"
    assert auto["situation"] == "BOTH_ABSENT"
    assert auto["decision"] == "ACCEPT_DISAPPEARANCE"
    assert auto["decided_by"] == heritage_absence.AUTO_DECIDED_BY
    assert auto["decided_at"] is not None


def test_332_renewed_proofs_never_reuse_restore(
    tmp_path, monkeypatch, capsys
):
    """La reutilisation sur la seule base de la situation
    fonctionnelle est limitee a ACCEPT_GAP : une decision RESTORE
    renouvelee en preuves obsoletee est remplacee par un nouvel
    arbitrage en attente."""
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    decide(env, arbitration["arbitration_id"], "RESTORE")

    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(LOCAL_ABSENCE_DDL)
        scan_id, _, _ = insert_scan_generation(db, qualified=(1, 0))
        db.commit()
    add_raw_local_evidence(
        env, scan_id, str(env["photos"] / "c1.jpg"),
        env["md5"]["c1.jpg"], len(FILES["c1.jpg"]),
    )

    publish_env(env, capsys)
    stats = latest_stats(env)
    assert stats["arbitrations"] == {
        "opened": 1, "reused": 0, "obsolete": 1,
    }
    rows = arbitration_rows(env)
    assert len(rows) == 2
    assert rows[0]["status"] == "OBSOLETE"
    assert rows[0]["decision"] == "RESTORE"
    assert rows[1]["status"] == "PENDING"
    assert rows[1]["decision"] is None
    assert rows[1]["situation"] == "LOCAL_ABSENT"


def test_333_uncertain_state_keeps_accept_gap_decision(
    tmp_path, monkeypatch, capsys
):
    """D41=B : une observation UNKNOWN ne rend pas a elle seule une
    decision ACCEPT_GAP obsolete. La decision conservee n'est pas
    reappliquee pendant l'incertitude ; le retour a la meme
    disparition qualifiee reutilise le meme arbitrage, sans aucune
    nouvelle sollicitation utilisateur."""
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    assert arbitration["situation"] == "LOCAL_ABSENT"
    decide(env, arbitration["arbitration_id"], "ACCEPT_GAP")
    c1_id = arbitration["content_id"]

    # Passage en etat incertain : l'emplacement local n'est plus
    # observe et n'est pas qualifie absent. La decision memorisee
    # est conservee, sans evenement d'arbitrage.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE locations SET observed_state='UNKNOWN'"
            " WHERE content_id=? AND backend='LOCAL'",
            (c1_id,),
        )
        db.commit()

    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 0, "obsolete": 0,
    }
    rows = arbitration_rows(env)
    assert len(rows) == 1
    assert rows[0]["arbitration_id"] == arbitration["arbitration_id"]
    assert rows[0]["status"] == "DECIDED"
    assert rows[0]["decision"] == "ACCEPT_GAP"
    # L'incertitude ne confirme ni la disparition ni une reapparition.
    assert len(events_of_type(env, "ARBITRATION_OPENED")) == 1
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 1
    assert events_of_type(env, "ARBITRATION_OBSOLETE") == []

    # Retour a la meme disparition qualifiee : la decision initiale
    # est reutilisee, sans nouvel arbitrage ni nouvelle
    # sollicitation utilisateur.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE locations SET observed_state='ABSENT'"
            " WHERE content_id=? AND backend='LOCAL'",
            (c1_id,),
        )
        db.commit()

    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 1, "obsolete": 0,
    }
    rows = arbitration_rows(env)
    assert len(rows) == 1
    assert rows[0]["arbitration_id"] == arbitration["arbitration_id"]
    assert rows[0]["status"] == "DECIDED"
    assert rows[0]["decision"] == "ACCEPT_GAP"
    assert len(events_of_type(env, "ARBITRATION_OPENED")) == 1
    assert len(events_of_type(env, "ARBITRATION_DECIDED")) == 1
    assert events_of_type(env, "ARBITRATION_OBSOLETE") == []
    # Keeper intact des deux cotes.
    assert all(
        row["observed_state"] == "PRESENT"
        for row in location_rows(env, env["md5"][KEEPER])
    )


# ----------------------------------------------------------------------
# F1 : etat effectif des copies apres suppression volontaire etablie.
# ----------------------------------------------------------------------

def establish_deletion_proof(
    env, name, completed_at=None, requests=("DONE",),
    events=(
        "DELETION_INTENT_RECORDED",
        "DELETION_AMAZON_TRASHED",
        "DELETION_LOCAL_REMOVED",
        "DELETION_COMPLETED",
    ),
):
    """Simule la preuve de suppression bilaterale (deletion_execution).

    Intention DELETE patrimoniale, demande de suppression a l'etat
    demande et evenements de suppression, comme les produits par
    l'execution reelle. requests/events partiellement ou
    differs permettent de simuler une suppression incomplete.
    """
    md5 = env["md5"][name]
    size = len(FILES[name])
    completed_at = completed_at or iso_now()
    with closing(sqlite3.connect(env["heritage"])) as db:
        row = db.execute(
            "SELECT content_id FROM contents WHERE md5=? AND size=?",
            (md5, size),
        ).fetchone()
        assert row is not None, name
        content_id = row[0]
        db.execute(
            "UPDATE contents SET desired_state='DELETE'"
            " WHERE content_id=?",
            (content_id,),
        )
        db.executemany(
            "INSERT INTO deletion_requests (content_id, status,"
            " requested_at, requested_by, reason)"
            " VALUES (?, ?, ?, 'DELETION_SYNC', '{}')",
            [(content_id, status, completed_at)
             for status in requests],
        )
        db.executemany(
            "INSERT INTO events (content_id, event_type,"
            " occurred_at, details_json)"
            " VALUES (?, ?, ?, '{}')",
            [(content_id, event_type, completed_at)
             for event_type in events],
        )
        db.commit()
    return content_id


def test_334_established_deletion_prevents_false_arbitration(
    tmp_path, monkeypatch, capsys
):
    # Disparition locale qualifiee avec preuve de suppression
    # bilaterale posterieure a la publication Amazon : aucune
    # disparition ordinaire ne doit etre soumise.
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    establish_deletion_proof(env, "c1.jpg")
    publish_env(env, capsys)
    stats = latest_stats(env)
    assert stats["arbitrations"]["opened"] == 1
    assert stats["arbitrations"]["obsolete"] == 0

    rows = arbitration_rows(env)
    assert len(rows) == 1
    assert rows[0]["situation"] == "BOTH_ABSENT"
    assert rows[0]["status"] == "DECIDED"
    assert rows[0]["decision"] == "ACCEPT_DISAPPEARANCE"
    assert rows[0]["decided_by"] == heritage_absence.AUTO_DECIDED_BY
    details = json.loads(rows[0]["details_json"])
    assert details["automatic"] is True
    assert details["rule"] == "SUPPRESSION_VOLONTAIRE_QUALIFIEE"

    # Aucun arbitrage ordinaire n'a jamais ete ouvert ni decide.
    assert events_of_type(env, "ARBITRATION_OPENED") == []
    decided = events_of_type(env, "ARBITRATION_DECIDED")
    assert len(decided) == 1
    assert json.loads(decided[0]["details_json"])["situation"] == \
        "BOTH_ABSENT"

    # Inventaires et observations preserves : aucune falsification.
    states = {
        (row["backend"], row["observed_state"])
        for row in location_rows(env, env["md5"]["c1.jpg"])
    }
    assert states == {("LOCAL", "ABSENT"), ("AMAZON", "PRESENT")}


def test_335_established_deletion_regularizes_wrong_pending(
    tmp_path, monkeypatch, capsys
):
    # Reproduit l'anomalie F1 : un arbitrage LOCAL_ABSENT PENDING
    # a ete ouvert a tort avant la regularisation ; la preuve de
    # suppression bilaterale le remplace sans effacer l'historique.
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    wrong = sole_arbitration(env)
    assert wrong["situation"] == "LOCAL_ABSENT"
    assert wrong["status"] == "PENDING"

    establish_deletion_proof(env, "c1.jpg")
    publish_env(env, capsys)
    stats = latest_stats(env)
    assert stats["arbitrations"] == {
        "opened": 1, "reused": 0, "obsolete": 1,
    }

    rows = arbitration_rows(env)
    assert len(rows) == 2
    obsolete_row = next(
        row for row in rows
        if row["arbitration_id"] == wrong["arbitration_id"]
    )
    assert obsolete_row["status"] == "OBSOLETE"
    regularized = next(
        row for row in rows
        if row["arbitration_id"] != wrong["arbitration_id"]
    )
    assert regularized["situation"] == "BOTH_ABSENT"
    assert regularized["status"] == "DECIDED"
    assert regularized["decision"] == "ACCEPT_DISAPPEARANCE"
    assert regularized["decided_by"] == \
        heritage_absence.AUTO_DECIDED_BY
    details = json.loads(regularized["details_json"])
    assert details["rule"] == "SUPPRESSION_VOLONTAIRE_QUALIFIEE"

    # La preuve de suppression reste intacte dans l'historique.
    assert len(events_of_type(env, "DELETION_COMPLETED")) == 1
    assert len(events_of_type(env, "ARBITRATION_OBSOLETE")) == 1

    # Les observations publiees ne sont pas falsifiees.
    states = {
        (row["backend"], row["observed_state"])
        for row in location_rows(env, env["md5"]["c1.jpg"])
    }
    assert states == {("LOCAL", "ABSENT"), ("AMAZON", "PRESENT")}

    # Une nouvelle actualisation ne fait que reutiliser la decision.
    publish_env(env, capsys, outcome="NO_CHANGE")
    stats = latest_stats(env)
    assert stats["arbitrations"] == {
        "opened": 0, "reused": 1, "obsolete": 0,
    }


def test_336_partial_or_failed_deletion_is_not_proof(
    tmp_path, monkeypatch, capsys
):
    # Une intention DELETE seule et une suppression incomplete ou
    # echouee ne sont jamais une preuve bilaterale : les arbitrages
    # ordinaires legitimately ouverts restent en attente.
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", "c2.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg", "c2.jpg"))
    # c1 : intention seule (demande en attente, aucun evenement de
    # suppression executee).
    establish_deletion_proof(
        env, "c1.jpg",
        requests=("PENDING_REVIEW",),
        events=("DELETION_INTENT_RECORDED",),
    )
    # c2 : suppression partielle/echouee (Amazon mis en corbeille,
    # demande FAILED, jamais de DELETION_COMPLETED).
    establish_deletion_proof(
        env, "c2.jpg",
        requests=("FAILED",),
        events=(
            "DELETION_INTENT_RECORDED",
            "DELETION_AMAZON_TRASHED",
        ),
    )
    publish_env(env, capsys)
    rows = arbitration_rows(env)
    assert len(rows) == 2
    assert all(
        row["situation"] == "LOCAL_ABSENT"
        and row["status"] == "PENDING"
        and row["decision"] is None
        for row in rows
    )
    assert latest_stats(env)["arbitrations"]["obsolete"] == 0


def test_337_restore_refused_with_active_delete_intent(
    tmp_path, monkeypatch, capsys
):
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    publish_env(env, capsys)
    arbitration = sole_arbitration(env)
    assert arbitration["situation"] == "LOCAL_ABSENT"
    assert arbitration["status"] == "PENDING"

    # Intention DELETE active : la restauration est refusee.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE contents SET desired_state='DELETE'"
            " WHERE content_id=?",
            (arbitration["content_id"],),
        )
        db.commit()
    with pytest.raises(ValueError, match="active DELETE intent"):
        decide(env, arbitration["arbitration_id"], "RESTORE")
    assert sole_arbitration(env)["status"] == "PENDING"

    # Les autres decisions restent possibles malgre l'intention.
    decide(env, arbitration["arbitration_id"], "ACCEPT_GAP")


def test_338_later_qualified_observation_outranks_deletion_proof(
    tmp_path, monkeypatch, capsys
):
    # Reapparition reellement observee apres la suppression : la
    # publication qualifiee posterieure prime sur la preuve ; la
    # copie Amazon observee presente reste soumise a un arbitrage
    # ordinaire.
    env = setup_full_env(
        tmp_path, monkeypatch, capsys,
        seed_files=("c1.jpg", KEEPER),
    )
    remove_local_content(env, ("c1.jpg",))
    establish_deletion_proof(env, "c1.jpg")
    # Nouvelle publication qualifiee posterieure a la suppression,
    # la copie Amazon est reellement encore presente.
    publish_remote(env)
    publish_env(env, capsys)
    stats = latest_stats(env)
    assert stats["arbitrations"]["opened"] == 1

    arbitration = sole_arbitration(env)
    assert arbitration["situation"] == "LOCAL_ABSENT"
    assert arbitration["status"] == "PENDING"
    assert arbitration["decision"] is None
    assert events_of_type(env, "ARBITRATION_OPENED") != []
