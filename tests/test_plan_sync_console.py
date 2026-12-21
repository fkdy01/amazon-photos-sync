"""Qualification synthetique du generateur de plan (L6-05-M01).

Fixtures 100 % temporaires et synthetiques ; aucune base ni photo
reelle, aucun appel Amazon, aucune execution de plan_sync.py.
"""

import csv
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

import plan_sync_console as console

from amazon_sync.download_manager import execution_lock
from amazon_sync.heritage_store import HeritageStore
from amazon_sync import heritage_absence
from amazon_sync.local_inventory import LocalInventoryManager
from amazon_sync.physical_inventory import PhysicalInventoryAdapter
from amazon_sync import plan_generator


TERMINAL_FIELDS = {
    "version", "operation", "status", "qualified", "published",
    "qualified_for_absence", "plan_id", "plan_digest",
    "local_scan_id", "amazon_publication_id",
    "heritage_refresh_id", "generated_at", "expires_at",
    "row_count", "actions", "volumes_octets", "error_code",
}

MANIFEST_FIELDS = {
    "contract_version", "plan_id", "generated_at",
    "engine_revision", "local_scan_id", "local_finished_at",
    "amazon_publication_id", "amazon_published_at",
    "heritage_refresh_id", "heritage_finished_at", "qualified",
    "qualified_for_absence", "plan_digest", "row_count",
    "actions", "volumes_octets", "business_fingerprint",
    "expires_at",
}

CLOSED_ERROR_CODES = {
    "ENGINE_BUSY",
    "ENGINE_PRECONDITION_FAILED",
    "LOCAL_DISK_UNAVAILABLE",
    "PLAN_SOURCE_STALE",
    "PLAN_SOURCE_INCONSISTENT",
    "PLAN_HERITAGE_INCONSISTENT",
    "PLAN_PUBLICATION_FAILED",
    "ENGINE_RESULT_UNKNOWN",
}

FILES = {
    "a.jpg": b"photo a",
    "b.jpg": b"photo b",
    "v.mp4": b"movie v" * 10,
}


def iso_now():
    return datetime.now(timezone.utc).isoformat()


def stale_iso(seconds=90000):
    return (
        datetime.now(timezone.utc) - timedelta(seconds=seconds)
    ).isoformat()


def build_env(tmp_path, monkeypatch, files=None,
              photo_extensions=None):
    """Environnement 100 % synthetique hors base operationnelle."""
    files = FILES if files is None else files
    photo_extensions = (
        [".jpg"] if photo_extensions is None else photo_extensions
    )
    root = tmp_path / "disk"
    photos = root / "Photos totales"
    photos.mkdir(parents=True)
    config = tmp_path / "scope.json"
    config.write_text(json.dumps({
        "root": str(root),
        "include_directories": ["Photos totales"],
        "photo_extensions": photo_extensions,
        "video_extensions": [".mp4"],
    }))
    monkeypatch.setattr(
        Path, "is_mount", lambda self: self == root
    )
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(console, "DATA", data)
    monkeypatch.setattr(console, "CONFIG", config)
    for name, payload in files.items():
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
        for name in files:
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


def publish_remote(env, published_at=None):
    with closing(sqlite3.connect(env["amazon"])) as db:
        count = db.execute(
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


def proof_stats(env):
    """stats_json complet, coherent et concordant avec les instants
    des generations qualifiees."""
    with closing(sqlite3.connect(env["local"])) as db:
        _, local_finished_at = db.execute(
            "SELECT scan_id, finished_at FROM scan_history "
            "ORDER BY scan_id DESC LIMIT 1"
        ).fetchone()
    with closing(sqlite3.connect(env["amazon"])) as db:
        _, published_at = db.execute(
            "SELECT publication_id, published_at "
            "FROM publication_history "
            "ORDER BY publication_id DESC LIMIT 1"
        ).fetchone()
    with closing(sqlite3.connect(env["heritage"])) as db:
        contents = db.execute(
            "SELECT COUNT(*) FROM contents"
        ).fetchone()[0]
        locations = db.execute(
            "SELECT COUNT(*) FROM locations"
        ).fetchone()[0]
    return {
        "outcome": "PUBLISHED",
        "contents_before": 0,
        "contents_after": contents,
        "contents_added": contents,
        "locations_before": 0,
        "locations_after": locations,
        "locations_added": locations,
        "events_added": 0,
        "local_finished_at": local_finished_at,
        "amazon_published_at": published_at,
    }


_DEFAULT_STATS = object()


def insert_proof(env, stats=_DEFAULT_STATS, finished_at=None):
    """Insertion d'une ligne refresh_history ; stats complete par
    defaut (None = stats_json NULL), ids toujours pris sur les
    generations courantes."""
    if stats is _DEFAULT_STATS:
        stats = proof_stats(env)
    with closing(sqlite3.connect(env["local"])) as db:
        scan_id = db.execute(
            "SELECT MAX(scan_id) FROM scan_history"
        ).fetchone()[0]
    with closing(sqlite3.connect(env["amazon"])) as db:
        publication_id = db.execute(
            "SELECT MAX(publication_id) FROM publication_history"
        ).fetchone()[0]
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "INSERT INTO refresh_history (local_scan_id, "
            "amazon_publication_id, finished_at, stats_json) "
            "VALUES (?, ?, ?, ?)",
            (
                scan_id, publication_id,
                finished_at or iso_now(),
                json.dumps(stats),
            ),
        )
        db.commit()


def seed_proof(env):
    """Derniere preuve refresh_history probante complete."""
    insert_proof(env)


def simulate_local_absence(env, filename):
    """Disparition unilaterale locale : fichier retire, inventaire
    mis a jour, nouvelle generation COMPLETE sans compteurs
    qualifies."""
    path = env["photos"] / filename
    path.unlink()
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(
            "DELETE FROM assets WHERE path=?", (str(path),)
        )
        count = db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]
        db.execute(
            "INSERT INTO scan_history (started_at, finished_at,"
            " status, scan_limit, cleanup_requested,"
            " qualified_for_absence, stats_json, error_message)"
            " VALUES (?, ?, 'COMPLETE', NULL, 0, 0, ?, NULL)",
            (
                iso_now(), iso_now(),
                json.dumps({
                    "processed": count, "unseen_assets": 0,
                    "errors": 0, "cache_errors": 0,
                }),
            ),
        )
        db.commit()


def remove_remote_asset(env, filename):
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "DELETE FROM assets WHERE filename=?", (filename,)
        )
        db.commit()


def insert_arbitration(env, filename, decision,
                       situation="LOCAL_ABSENT",
                       decided_by="testeur"):
    """Ligne arbitrations DECIDED de fixture, applicable au plan.

    situation est le cote disparu enregistre avec la decision ;
    decided_by vaut 'testeur' par defaut, ou
    heritage_absence.AUTO_DECIDED_BY pour une decision
    automatique (acceptation bilaterale, D41=B).
    """
    md5 = env["md5"][filename].lower()
    with closing(sqlite3.connect(env["heritage"])) as db:
        heritage_absence.ensure_schema(db)
        db.execute(
            "INSERT INTO arbitrations (content_id, situation,"
            " situation_key, situation_json, status, decision,"
            " opened_at, decided_at, decided_by)"
            " SELECT content_id, ?, ?, '{}', 'DECIDED', ?, ?, ?, ?"
            " FROM contents WHERE lower(md5)=?",
            (
                situation, f"fixture-key-{situation}", decision,
                iso_now(), iso_now(), decided_by, md5,
            ),
        )
        assert db.execute("SELECT changes()").fetchone()[0] == 1
        db.commit()


UPLOAD_DDL = """
    CREATE TABLE IF NOT EXISTS uploads (
        id INTEGER PRIMARY KEY,
        path TEXT NOT NULL,
        filename TEXT NOT NULL,
        md5 TEXT NOT NULL,
        size INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        amazon_id TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(md5, size)
    );
"""


def add_upload(env, db_name, filename, status, amazon_id=None):
    md5 = env["md5"][filename]
    size = (env["photos"] / filename).stat().st_size
    with closing(sqlite3.connect(env["data"] / db_name)) as db:
        db.executescript(UPLOAD_DDL)
        db.execute(
            "INSERT OR REPLACE INTO uploads (path, filename, md5, "
            "size, status, amazon_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(env["photos"] / filename), filename, md5,
                size, status, amazon_id, iso_now(), iso_now(),
            ),
        )
        db.commit()


def observe_remote(env, amazon_id, filename, md5=None):
    """Observation patrimoniale AMAZON reelle de l'actif distant."""
    md5 = md5 or env["md5"].get(filename)
    size = (env["photos"] / filename).stat().st_size
    with HeritageStore(env["heritage"]) as store:
        store.observe(md5, size, "AMAZON", amazon_id, filename, None)


def prepare(env, remote=("a.jpg",), proof=True, **publish_kwargs):
    for amazon_id, filename in enumerate(remote, 1):
        add_remote(env, f"amazon-{amazon_id}", filename)
        observe_remote(env, f"amazon-{amazon_id}", filename)
    publish_remote(env, **publish_kwargs)
    if proof:
        seed_proof(env)


def db_hashes(env):
    return {
        name: hashlib.sha256((env["data"] / name).read_bytes()).hexdigest()
        for name in ("local.db", "amazon.db", "heritage.db")
        if (env["data"] / name).exists()
    }


def run_console(capsys):
    code = console.main([])
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0]), captured


def assert_terminal(report, captured, code, status):
    assert set(report) == TERMINAL_FIELDS
    assert report["version"] == 1
    assert report["operation"] == "PLAN_SYNC"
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
            "qualification", "generation", "publication"
        }
        assert event["status"] in {"started", "ok", "failed"}


def read_publication(env, report):
    plans_root = env["data"] / "sync-plans"
    pointer = json.loads(
        (plans_root / "current.json").read_text()
    )
    assert pointer["plan_id"] == report["plan_id"]
    assert pointer["plan_digest"] == report["plan_digest"]
    directory = plans_root / report["plan_id"]
    manifest = json.loads(
        (directory / "manifest.json").read_text()
    )
    csv_bytes = (directory / "plan.csv").read_bytes()
    return pointer, manifest, csv_bytes


# ------------------------------------------------------------------
# Generateur pur : parite historique et classifications.
# ------------------------------------------------------------------

def lrow(path, filename, md5, size):
    return {
        "md5": md5, "size": size, "path": path,
        "filename": filename, "capture_date": None,
    }


def hrow(md5, size, known_local=False, known_amazon=False,
         pending_deletion=False, desired_state="KEEP",
         filename="h.jpg"):
    return {
        "md5": md5, "size": size, "desired_state": desired_state,
        "reference_filename": filename, "capture_date": None,
        "known_local": known_local, "known_amazon": known_amazon,
        "pending_deletion": pending_deletion,
    }


def urow(md5, size, status, amazon_id=None):
    return {
        "md5": md5, "size": size, "status": status,
        "amazon_id": amazon_id,
    }


def actions_of(result):
    return {
        (entry["md5"], entry["size"]): entry["action"]
        for entry in result["entries"]
    }


def test_gen_001_legacy_parity(tmp_path):
    """Parite des classifications historiques, mode legacy inclus."""
    a = ("a" * 32, 100)
    b = ("b" * 32, 200)
    c = ("c" * 32, 300)
    d = ("d" * 32, 400)
    e = ("e" * 32, 0)
    f = ("f" * 32, 50)
    g = ("0" * 32, 60)
    h = ("1" * 32, 70)
    result = plan_generator.build_plan(
        {
            a: lrow("/disk/Photos totales/a.jpg", "a.jpg", "A" * 32, 100),
            # Deduplication : deux copies locales, une identite.
            b: lrow("/disk/Photos totales/b1.jpg", "b1.jpg", "B" * 32, 200),
            c: lrow("/disk/Photos totales/c.jpg", "c.jpg", "C" * 32, 300),
            e: lrow("/disk/Photos totales/e.jpg", "e.jpg", "E" * 32, 0),
        },
        {
            a: {"md5": "A" * 32, "size": 100, "amazon_id": "am-1",
                "filename": "a.jpg", "capture_date": None},
            d: {"md5": "D" * 32, "size": 400, "amazon_id": "am-2",
                "filename": "d.jpg", "capture_date": None},
        },
        {
            f: hrow("F" * 32, 50),
            g: hrow("0" * 32, 60, known_local=True),
            h: hrow("1" * 32, 70, desired_state="DELETE"),
            a: hrow("A" * 32, 100, known_local=True, known_amazon=True),
            d: hrow("D" * 32, 400, known_local=True),
        },
        review_invalid_content=False,
    )
    actions = actions_of(result)
    assert actions == {
        b: "UPLOAD",
        c: "UPLOAD",
        d: "REVIEW_MISSING_LOCAL",
        e: "UPLOAD",  # comportement historique preserve
        f: "REVIEW_MISSING_BOTH",
        g: "REVIEW_MISSING_BOTH",
        h: "REVIEW_DELETION",
    }
    assert a not in actions  # COMMON comptabilise, jamais ecrit
    assert result["counts"]["COMMON"] == 1
    assert result["counts"]["UPLOAD"] == 3
    assert result["counts"]["REVIEW_MISSING_BOTH"] == 2
    assert result["counts"]["REVIEW_MISSING_LOCAL"] == 1
    assert result["total"] == 8
    csv_text = plan_generator.render_csv(result["entries"])
    rows = list(csv.reader(io.StringIO(csv_text), delimiter=";"))
    assert rows[0] == list(plan_generator.PLAN_COLUMNS)
    assert all(len(row) == 7 for row in rows)


def test_gen_002_zero_byte_invalid_content():
    zero = ("z" * 32, 0)
    result = plan_generator.build_plan(
        {zero: lrow("/disk/Photos totales/z.jpg", "z.jpg", "Z" * 32, 0)},
        {},
        {},
    )
    assert actions_of(result) == {zero: "REVIEW_INVALID_CONTENT"}


def test_gen_003_absolute_protections():
    a = ("a" * 32, 10)
    b = ("b" * 32, 20)
    result = plan_generator.build_plan(
        {
            a: lrow("/p/a.jpg", "a.jpg", "A" * 32, 10),
            b: lrow("/p/b.jpg", "b.jpg", "B" * 32, 20),
        },
        {
            a: {"md5": "A" * 32, "size": 10, "amazon_id": "am-1",
                "filename": "a.jpg", "capture_date": None},
        },
        {
            a: hrow("A" * 32, 10, desired_state="DELETE"),
            b: hrow("B" * 32, 20, pending_deletion=True),
        },
    )
    actions = actions_of(result)
    # Protections en priorite absolue, jamais candidates.
    assert actions == {
        a: "REVIEW_DELETION",
        b: "REVIEW_DELETION",
    }


def test_gen_004_format_and_history_boundaries():
    a = ("a" * 32, 10)
    result = plan_generator.build_plan(
        {a: lrow("/p/a.jpg", "a.jpg", "A" * 32, 10)},
        {},
        {
            a: hrow("A" * 32, 10, filename="a.jpg"),
            ("v" * 32, 99): hrow("V" * 32, 99, filename="v.mp4"),
        },
        # Une seconde copie hors perimetre photographique (video).
        local_other={a},
        is_photo=lambda name: (name or "").endswith(".jpg"),
    )
    actions = actions_of(result)
    assert actions[a] == "REVIEW_FORMAT"
    # Identite purement video exclue du perimetre photographique.
    assert ("v" * 32, 99) not in actions


@pytest.mark.parametrize("status", ["DONE", "ALREADY_PRESENT"])
def test_gen_005_confirmed_upload_reindex(status):
    a = ("a" * 32, 10)
    result = plan_generator.build_plan(
        {a: lrow("/p/a.jpg", "a.jpg", "A" * 32, 10)},
        {},
        {},
        main_uploads={a: urow("A" * 32, 10, status, "am-9")},
    )
    entries = result["entries"]
    assert len(entries) == 1
    assert entries[0]["action"] == "REINDEX_UPLOAD"
    assert entries[0]["amazon_id"] == "am-9"


@pytest.mark.parametrize(
    "main_status,pilot_status,expected",
    [
        ("UPLOADING", "DONE", "REVIEW_UPLOAD"),
        ("DONE", "UPLOADING", "REVIEW_UPLOAD"),
        ("UNCERTAIN", "DONE", "REVIEW_UPLOAD"),
        ("VERIFY_REMOTE", None, "REVIEW_UPLOAD"),
        ("PENDING", None, "REVIEW_UPLOAD"),
        (None, "DONE", "REINDEX_UPLOAD_PILOT"),
        (None, "UNCERTAIN", "REVIEW_UPLOAD_PILOT"),
    ],
)
def test_gen_006_journal_states(main_status, pilot_status, expected):
    a = ("a" * 32, 10)
    result = plan_generator.build_plan(
        {a: lrow("/p/a.jpg", "a.jpg", "A" * 32, 10)},
        {},
        {},
        main_uploads=(
            {a: urow("A" * 32, 10, main_status)}
            if main_status else {}
        ),
        pilot_uploads=(
            {a: urow("A" * 32, 10, pilot_status)}
            if pilot_status else {}
        ),
    )
    # Une seule action par identite, revue conservatrice en conflit.
    assert len(result["entries"]) == 1
    assert result["entries"][0]["action"] == expected


def test_gen_007_digest_and_fingerprint_reproducibles():
    a = ("a" * 32, 10)
    local = {a: lrow("/p/a.jpg", "a.jpg", "A" * 32, 10)}
    first = plan_generator.build_plan(local, {}, {})
    second = plan_generator.build_plan(local, {}, {})
    assert plan_generator.render_csv(first["entries"]) == \
        plan_generator.render_csv(second["entries"])
    digest = plan_generator.plan_digest(
        plan_generator.render_csv(first["entries"]).encode("utf-8")
    )
    assert digest == plan_generator.plan_digest(
        plan_generator.render_csv(second["entries"]).encode("utf-8")
    )
    protected = [("a" * 32, 10, "DELETE_STATE")]
    locations = [("a" * 32, 10, "LOCAL", "/p/a.jpg", "PRESENT")]
    uploads = [("a" * 32, 10, "DONE", "am-1")]
    base = plan_generator.business_fingerprint(
        protected, locations, uploads, []
    )
    assert base == plan_generator.business_fingerprint(
        protected, locations, uploads, []
    )
    assert base != plan_generator.business_fingerprint(
        [], locations, uploads, []
    )
    assert base != plan_generator.business_fingerprint(
        protected, locations, [], []
    )
    assert base != plan_generator.business_fingerprint(
        protected,
        [("a" * 32, 10, "LOCAL", "/p/a.jpg", "MISSING")],
        uploads, [],
    )


def test_gen_008_fingerprint_heritage_scope_and_absence():
    """B4 : metadonnees patrimoniales, perimetre configure,
    distinction absent (None) / vide ("")."""
    heritage = [("a" * 32, 10, "a.jpg", None)]
    scope = {
        "root": "/disk",
        "directories": ["Photos totales"],
        "extensions": [".jpg"],
    }
    base = plan_generator.business_fingerprint(
        [], [], [], [], heritage=heritage, scope=scope
    )
    assert base == plan_generator.business_fingerprint(
        [], [], [], [], heritage=heritage, scope=scope
    )
    # reference_filename modifie, hors perimetre photographique.
    assert base != plan_generator.business_fingerprint(
        [], [], [], [],
        heritage=[("a" * 32, 10, "a.txt", None)], scope=scope,
    )
    # capture_date modifie.
    assert base != plan_generator.business_fingerprint(
        [], [], [], [],
        heritage=[("a" * 32, 10, "a.jpg", "2020-01-01")],
        scope=scope,
    )
    # Perimetre photographique configure etendu.
    assert base != plan_generator.business_fingerprint(
        [], [], [], [], heritage=heritage,
        scope={**scope, "extensions": [".jpg", ".png"]},
    )
    # Racine du perimetre modifiee.
    assert base != plan_generator.business_fingerprint(
        [], [], [], [], heritage=heritage,
        scope={**scope, "root": "/autre"},
    )
    # Absent (None) distinct de vide ("").
    assert base != plan_generator.business_fingerprint(
        [], [], [], [],
        heritage=[("a" * 32, 10, "a.jpg", "")], scope=scope,
    )
    # Collection patrimoniale absente distincte d'une collection vide.
    assert base != plan_generator.business_fingerprint(
        [], [], [], [], heritage=[], scope=scope
    )


def test_gen_009_qualified_journal_rules():
    """B3 : contradictions entre journaux du mode qualifie, sans
    modifier le comportement historique."""
    a = ("a" * 32, 10)
    remote_a = {
        "md5": "A" * 32, "size": 10, "amazon_id": "am-remote",
        "filename": "a.jpg", "capture_date": None,
    }
    local_a = lrow("/p/a.jpg", "a.jpg", "A" * 32, 10)
    # Deux journaux confirmes, identifiants Amazon non vides et
    # differents : revue conservatrice.
    result = plan_generator.build_plan(
        {a: local_a}, {}, {},
        main_uploads={a: urow("A" * 32, 10, "DONE", "am-1")},
        pilot_uploads={a: urow("A" * 32, 10, "DONE", "am-2")},
        qualified_journals=True,
    )
    assert result["entries"][0]["action"] == "REVIEW_UPLOAD"
    # Identifiants vides cote journal : pas de contradiction.
    result = plan_generator.build_plan(
        {a: local_a}, {}, {},
        main_uploads={a: urow("A" * 32, 10, "DONE", None)},
        pilot_uploads={a: urow("A" * 32, 10, "DONE", "")},
        qualified_journals=True,
    )
    assert result["entries"][0]["action"] == "REINDEX_UPLOAD"
    # Contenu deja observe sur Amazon, absent du local, journal
    # confirme attestant un historique local : jamais reindexes.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {},
        main_uploads={a: urow("A" * 32, 10, "DONE", None)},
        qualified_journals=True,
    )
    assert result["entries"][0]["action"] == "REVIEW_MISSING_LOCAL"
    # Journal incertain sur contenu deja observe : revue.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {},
        main_uploads={a: urow("A" * 32, 10, "UPLOADING")},
        qualified_journals=True,
    )
    assert result["entries"][0]["action"] == "REVIEW_UPLOAD"
    # Mode historique strictement inchange : reindexation pilote
    # meme quand l'actif est deja observe sur Amazon.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {},
        pilot_uploads={a: urow("A" * 32, 10, "DONE", "am-1")},
        review_invalid_content=False,
    )
    assert result["entries"][0]["action"] == "REINDEX_UPLOAD_PILOT"


def test_gen_010_qualified_falls_back_without_journal():
    """B3.1 : sans journal, la classification rejoint les regles
    historiques (REVIEW_FORMAT) ; symetrie du journal pilote seul
    confirme pour un contenu deja observe sur Amazon."""
    a = ("a" * 32, 10)
    remote_a = {
        "md5": "A" * 32, "size": 10, "amazon_id": "am-remote",
        "filename": "a.jpg", "capture_date": None,
    }
    # Identite observee sur Amazon et hors perimetre, aucun journal,
    # historique sans connaissance locale : conflit de format, jamais
    # DOWNLOAD premature.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {a: hrow("A" * 32, 10)},
        remote_other={a},
        qualified_journals=True,
    )
    assert result["entries"][0]["action"] == "REVIEW_FORMAT"
    # Meme situation en mode historique : comportement inchange.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {a: hrow("A" * 32, 10)},
        remote_other={a},
    )
    assert result["entries"][0]["action"] == "REVIEW_FORMAT"
    # Journal pilote seul confirme, contenu deja observe sur Amazon
    # et absent du local : revue conservatrice, pas de reindexation.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {},
        pilot_uploads={a: urow("A" * 32, 10, "DONE", None)},
        qualified_journals=True,
    )
    assert result["entries"][0]["action"] == "REVIEW_MISSING_LOCAL"


def test_gen_037_restore_arbitration():
    """D42=A : RESTORE transforme la revue de disparition
    unilaterale en transfert, sans jamais contourner les
    protections absolues ni une contradiction de journaux."""
    a = ("a" * 32, 10)
    remote_a = {
        "md5": "A" * 32, "size": 10, "amazon_id": "am-1",
        "filename": "a.jpg", "capture_date": None,
    }
    local_a = lrow("/p/a.jpg", "a.jpg", "A" * 32, 10)
    # Disparition locale avec decision RESTORE : DOWNLOAD.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {a: hrow("A" * 32, 10)},
        arbitrations={a: "RESTORE"},
    )
    assert result["entries"][0]["action"] == "DOWNLOAD"
    # Disparition Amazon avec decision RESTORE : UPLOAD.
    result = plan_generator.build_plan(
        {a: local_a}, {}, {a: hrow("A" * 32, 10)},
        arbitrations={a: "RESTORE"},
    )
    assert result["entries"][0]["action"] == "UPLOAD"
    # Aucune decision : comportements historiques inchanges.
    result = plan_generator.build_plan(
        {}, {a: remote_a},
        {a: hrow("A" * 32, 10, known_local=True)},
    )
    assert result["entries"][0]["action"] == "REVIEW_MISSING_LOCAL"
    # Une decision non transmissible (REQUEST_DELETION n'atteint
    # jamais le generateur via la console) laisse la regle
    # historique s'appliquer.
    result = plan_generator.build_plan(
        {}, {a: remote_a},
        {a: hrow("A" * 32, 10, known_local=True)},
        arbitrations={a: "REQUEST_DELETION"},
    )
    assert result["entries"][0]["action"] == "REVIEW_MISSING_LOCAL"
    # Le RESTORE ne contourne jamais une protection absolue.
    result = plan_generator.build_plan(
        {}, {a: remote_a},
        {a: hrow("A" * 32, 10, desired_state="DELETE")},
        arbitrations={a: "RESTORE"},
    )
    assert result["entries"][0]["action"] == "REVIEW_DELETION"
    zero = ("z" * 32, 0)
    result = plan_generator.build_plan(
        {}, {zero: {
            "md5": "Z" * 32, "size": 0, "amazon_id": "am-z",
            "filename": "z.jpg", "capture_date": None,
        }},
        {zero: hrow("Z" * 32, 0)},
        arbitrations={zero: "RESTORE"},
    )
    assert result["entries"][0]["action"] == "REVIEW_INVALID_CONTENT"
    # Contradiction de journaux confirmes : REVIEW_UPLOAD preserve.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {a: hrow("A" * 32, 10)},
        main_uploads={a: urow("A" * 32, 10, "DONE", "am-1")},
        pilot_uploads={a: urow("A" * 32, 10, "DONE", "am-2")},
        qualified_journals=True,
        arbitrations={a: "RESTORE"},
    )
    assert result["entries"][0]["action"] == "REVIEW_UPLOAD"
    # Journal confirme attestant l'historique local + RESTORE :
    # la revue REVIEW_MISSING_LOCAL devient DOWNLOAD.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {a: hrow("A" * 32, 10)},
        main_uploads={a: urow("A" * 32, 10, "DONE", None)},
        qualified_journals=True,
        arbitrations={a: "RESTORE"},
    )
    assert result["entries"][0]["action"] == "DOWNLOAD"
    # Identite hors perimetre photographique : RESTORE ne contourne
    # jamais REVIEW_FORMAT, meme avec journal confirme.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {a: hrow("A" * 32, 10)},
        local_other={a},
        main_uploads={a: urow("A" * 32, 10, "DONE", None)},
        qualified_journals=True,
        arbitrations={a: "RESTORE"},
    )
    assert result["entries"][0]["action"] == "REVIEW_MISSING_LOCAL"
    # Mode historique : le RESTORE ne change pas la regle pilote.
    result = plan_generator.build_plan(
        {}, {a: remote_a}, {a: hrow("A" * 32, 10)},
        pilot_uploads={a: urow("A" * 32, 10, "DONE", "am-1")},
        review_invalid_content=False,
        arbitrations={a: "RESTORE"},
    )
    assert result["entries"][0]["action"] == "REINDEX_UPLOAD_PILOT"


def test_gen_038_accept_gap_arbitration():
    """D40=A : ACCEPT_GAP acte l'ecart unilaterale ; action
    comptabilisee, jamais ecrite dans les entrees CSV."""
    a = ("a" * 32, 10)
    remote_a = {
        "md5": "A" * 32, "size": 10, "amazon_id": "am-1",
        "filename": "a.jpg", "capture_date": None,
    }
    local_a = lrow("/p/a.jpg", "a.jpg", "A" * 32, 10)
    for local, remote in (
        ({}, {a: remote_a}),
        ({a: local_a}, {}),
    ):
        result = plan_generator.build_plan(
            local, remote, {a: hrow("A" * 32, 10)},
            arbitrations={a: "ACCEPT_GAP"},
        )
        assert result["entries"] == []
        assert result["counts"]["ACCEPTED_GAP"] == 1
        assert result["volumes"]["ACCEPTED_GAP"] == 10
        assert result["total"] == 1
    # Disparition bilaterale : ACCEPT_GAP n'a aucun effet, la revue
    # historique reste.
    result = plan_generator.build_plan(
        {}, {}, {a: hrow("A" * 32, 10, known_local=True,
                         known_amazon=True)},
        arbitrations={a: "ACCEPT_GAP"},
    )
    assert result["entries"][0]["action"] == "REVIEW_MISSING_BOTH"
    # Le ACCEPT_GAP ne contourne pas les protections absolues.
    result = plan_generator.build_plan(
        {}, {a: remote_a},
        {a: hrow("A" * 32, 10, pending_deletion=True)},
        arbitrations={a: "ACCEPT_GAP"},
    )
    assert result["entries"][0]["action"] == "REVIEW_DELETION"


def test_gen_039_accept_disappearance_and_fingerprint():
    """D41=B : la disparition bilaterale acceptee est comptabilisee
    sans entree CSV ; l'empreinte metier inclut les arbitrages."""
    a = ("a" * 32, 10)
    history = {a: hrow("A" * 32, 10, known_local=True,
                       known_amazon=True)}
    result = plan_generator.build_plan(
        {}, {}, history, arbitrations={a: "ACCEPT_DISAPPEARANCE"},
    )
    assert result["entries"] == []
    assert result["counts"]["ACCEPTED_DISAPPEARANCE"] == 1
    assert result["volumes"]["ACCEPTED_DISAPPEARANCE"] == 10
    # Sans decision : revue historique inchangee.
    result = plan_generator.build_plan({}, {}, history)
    assert result["entries"][0]["action"] == "REVIEW_MISSING_BOTH"
    # RESTORE sans disparition unilaterale : aucun effet.
    result = plan_generator.build_plan(
        {}, {}, history, arbitrations={a: "RESTORE"},
    )
    assert result["entries"][0]["action"] == "REVIEW_MISSING_BOTH"
    # COMMON avec une decision applicable : toujours COMMON.
    b = ("b" * 32, 20)
    result = plan_generator.build_plan(
        {b: lrow("/p/b.jpg", "b.jpg", "B" * 32, 20)},
        {b: {"md5": "B" * 32, "size": 20, "amazon_id": "am-b",
             "filename": "b.jpg", "capture_date": None}},
        {b: hrow("B" * 32, 20, known_local=True,
                 known_amazon=True)},
        arbitrations={b: "ACCEPT_GAP"},
    )
    assert result["entries"] == []
    assert result["counts"]["COMMON"] == 1
    # Empreinte : les arbitrages participent, les preuves non.
    kwargs = {"heritage": [], "scope": {"root": "/disk"}}
    base = plan_generator.business_fingerprint(
        [], [], [], [], **kwargs
    )
    assert base != plan_generator.business_fingerprint(
        [], [], [], [],
        arbitrations=[("a" * 32, 10, "RESTORE")], **kwargs
    )
    assert plan_generator.business_fingerprint(
        [], [], [], [], arbitrations=[("a" * 32, 10, "RESTORE")],
        **kwargs
    ) == plan_generator.business_fingerprint(
        [], [], [], [], arbitrations=[("a" * 32, 10, "RESTORE")],
        **kwargs
    )
    assert plan_generator.BUSINESS_FINGERPRINT_VERSION == 3


# ------------------------------------------------------------------
# Console : qualification, publication, contrat terminal.
# ------------------------------------------------------------------

def test_console_001_published_plan(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    before = db_hashes(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["qualified"] is True
    assert report["published"] is True
    assert report["actions"]["COMMON"] == 1
    assert report["actions"]["UPLOAD"] == 1  # b.jpg
    assert report["row_count"] == 1
    assert report["volumes_octets"]["UPLOAD"] == (
        (env["photos"] / "b.jpg").stat().st_size
    )

    pointer, manifest, csv_bytes = read_publication(env, report)
    assert set(manifest) == MANIFEST_FIELDS
    assert manifest["qualified"] is True
    assert manifest["qualified_for_absence"] is False
    assert manifest["plan_digest"] == report["plan_digest"]
    assert manifest["plan_digest"] == hashlib.sha256(
        csv_bytes
    ).hexdigest()
    assert manifest["local_scan_id"] == report["local_scan_id"]
    assert manifest["amazon_publication_id"] == \
        report["amazon_publication_id"]
    assert manifest["heritage_refresh_id"] == \
        report["heritage_refresh_id"]
    assert manifest["engine_revision"]
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    assert rows[0] == list(plan_generator.PLAN_COLUMNS)
    assert [row[0] for row in rows[1:]] == ["UPLOAD"]
    assert db_hashes(env) == before  # bases sources intactes
    # Permissions privees.
    directory = env["data"] / "sync-plans" / report["plan_id"]
    assert (directory / "plan.csv").stat().st_mode & 0o077 == 0
    assert (directory / "manifest.json").stat().st_mode & 0o077 == 0


def test_console_002_header_only_plan(tmp_path, monkeypatch, capsys):
    env = build_env(
        tmp_path, monkeypatch, files={"a.jpg": b"photo a"}
    )
    prepare(env, remote=("a.jpg",))

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["row_count"] == 0
    assert report["actions"] == {"COMMON": 1}
    _, manifest, csv_bytes = read_publication(env, report)
    text = csv_bytes.decode("utf-8")
    assert text.count("\n") == 1  # en-tete uniquement
    assert manifest["row_count"] == 0


def test_console_003_two_generations_unique_ids(tmp_path,
                                                 monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))

    first_code, first, _ = run_console(capsys)
    assert first_code == 0
    capsys.readouterr()
    second_code, second, _ = run_console(capsys)
    assert second_code == 0

    assert first["plan_id"] != second["plan_id"]
    assert first["plan_digest"] == second["plan_digest"]
    plans_root = env["data"] / "sync-plans"
    assert (plans_root / first["plan_id"] / "plan.csv").exists()
    pointer = json.loads((plans_root / "current.json").read_text())
    assert pointer["plan_id"] == second["plan_id"]


def test_console_004_engine_lock_busy(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with execution_lock(env["data"] / "upload.lock"):
        code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "ENGINE_BUSY"
    assert not (env["data"] / "sync-plans" / "current.json").exists()


def test_console_005_stale_sources(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",), published_at=stale_iso())
    seed_proof(env)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_SOURCE_STALE"


def test_console_006_incomplete_local_scan(tmp_path, monkeypatch,
                                           capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["local"])) as db:
        db.execute(
            "UPDATE scan_history SET status='PARTIAL', "
            "scan_limit=10 WHERE scan_id=("
            "SELECT MAX(scan_id) FROM scan_history)"
        )
        db.commit()
    seed_proof(env)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_SOURCE_INCONSISTENT"


def test_console_007_inconsistent_publication(tmp_path, monkeypatch,
                                              capsys):
    env = build_env(tmp_path, monkeypatch)
    add_remote(env, "amazon-1", "a.jpg")
    with closing(sqlite3.connect(env["amazon"])) as db:
        db.execute(
            "INSERT INTO publication_history (kind, started_at, "
            "finished_at, published_at, previous_count, new_count, "
            "observed_count, report_json) "
            "VALUES ('FULL', ?, ?, ?, 0, 99, 99, '{}')",
            (iso_now(), iso_now(), iso_now()),
        )
        db.commit()
    seed_proof(env)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_SOURCE_INCONSISTENT"


@pytest.mark.parametrize("case", ["absent", "mismatch", "old"])
def test_console_008_heritage_proof_issues(tmp_path, monkeypatch,
                                           capsys, case):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",), proof=False)
    if case == "mismatch":
        with closing(sqlite3.connect(env["heritage"])) as db:
            db.execute(
                "INSERT INTO refresh_history (local_scan_id, "
                "amazon_publication_id, finished_at, stats_json) "
                "VALUES (999, 999, ?, '{}')",
                (iso_now(),),
            )
            db.commit()
    elif case == "old":
        with closing(sqlite3.connect(env["local"])) as db:
            scan_id = db.execute(
                "SELECT MAX(scan_id) FROM scan_history"
            ).fetchone()[0]
        with closing(sqlite3.connect(env["amazon"])) as db:
            publication_id = db.execute(
                "SELECT MAX(publication_id) FROM publication_history"
            ).fetchone()[0]
        with closing(sqlite3.connect(env["heritage"])) as db:
            db.execute(
                "INSERT INTO refresh_history (local_scan_id, "
                "amazon_publication_id, finished_at, stats_json) "
                "VALUES (?, ?, ?, '{}')",
                (scan_id, publication_id, stale_iso(10),),
            )
            db.commit()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_HERITAGE_INCONSISTENT"


def test_console_009_unreadable_journal(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    (env["data"] / "uploads.db").write_bytes(b"not a database")
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_SOURCE_INCONSISTENT"


def test_console_010_incompatible_journal(tmp_path, monkeypatch,
                                          capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["data"] / "uploads-pilot.db")) \
            as db:
        db.executescript(
            "CREATE TABLE other (id INTEGER);"
        )
        db.commit()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_SOURCE_INCONSISTENT"


def test_console_011_protected_content(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE contents SET desired_state='DELETE' "
            "WHERE md5=?",
            (env["md5"]["a.jpg"].lower(),),
        )
        db.commit()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    _, manifest, csv_bytes = read_publication(env, report)
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    protected = [row for row in rows[1:] if row[1] == env["md5"]["a.jpg"].lower()]
    assert [row[0] for row in protected] == ["REVIEW_DELETION"]
    assert "COMMON" not in {row[0] for row in rows[1:]}


def test_console_012_zero_byte_content(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    (env["photos"] / "z.jpg").write_bytes(b"")
    with LocalInventoryManager(
        PhysicalInventoryAdapter(env["config"]), env["local"]
    ) as manager:
        with redirect_stdout(io.StringIO()):
            manager.run()
    # Le contenu zero octet doit etre connu du patrimoine pour que
    # la coherence source/patrimoine soit satisfaite avant generation.
    with HeritageStore(env["heritage"]) as store:
        store.observe(
            hashlib.md5(b"").hexdigest(), 0, "LOCAL",
            str(env["photos"] / "z.jpg"), "z.jpg", None,
        )
    prepare(env, remote=("a.jpg",))
    before = (env["data"] / "heritage.db").read_bytes()

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    _, manifest, csv_bytes = read_publication(env, report)
    zero = hashlib.md5(b"").hexdigest()
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    zero_rows = [row for row in rows[1:] if row[1] == zero]
    assert [row[0] for row in zero_rows] == ["REVIEW_INVALID_CONTENT"]
    # Patrimoine intact : aucune ecriture pendant la generation.
    assert (env["data"] / "heritage.db").read_bytes() == before


def test_console_013_confirmed_main_journal(tmp_path, monkeypatch,
                                            capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    # b.jpg : upload confirme mais non observe sur Amazon.
    add_upload(env, "uploads.db", "b.jpg", "DONE", "am-b")
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert "UPLOAD" not in report["actions"]
    assert report["actions"]["REINDEX_UPLOAD"] == 1
    _, _, csv_bytes = read_publication(env, report)
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    b_rows = [
        row for row in rows[1:]
        if row[1] == env["md5"]["b.jpg"].lower()
    ]
    assert [row[0] for row in b_rows] == ["REINDEX_UPLOAD"]
    assert [row[6] for row in b_rows] == ["am-b"]


def test_console_014_pilot_journals(tmp_path, monkeypatch, capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    add_upload(env, "uploads-pilot.db", "b.jpg", "DONE", "am-b")
    add_upload(env, "uploads-pilot.db", "v.mp4", "UPLOADING")
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"]["REINDEX_UPLOAD_PILOT"] >= 1


def test_console_015_sources_and_history_csv_preserved(
    tmp_path, monkeypatch, capsys
):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    sentinel = env["data"] / "sync-plan.csv"
    sentinel.write_text("historique\n", encoding="utf-8")
    before = db_hashes(env)

    code, report, _ = run_console(capsys)
    assert code == 0
    assert db_hashes(env) == before
    assert sentinel.read_text(encoding="utf-8") == "historique\n"


def test_console_016_publication_failure_keeps_pointer(
    tmp_path, monkeypatch, capsys
):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    code, first, _ = run_console(capsys)
    assert code == 0
    capsys.readouterr()

    original = console._write_private

    def failing_write(path, payload):
        if Path(path).name == "manifest.json":
            raise OSError("disk full")
        original(path, payload)

    monkeypatch.setattr(console, "_write_private", failing_write)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_PUBLICATION_FAILED"
    pointer = json.loads(
        (env["data"] / "sync-plans" / "current.json").read_text()
    )
    assert pointer["plan_id"] == first["plan_id"]
    plans_root = env["data"] / "sync-plans"
    assert sorted(p.name for p in plans_root.iterdir()) == sorted([
        first["plan_id"], "current.json"
    ])


def test_console_017_uncertain_publication(tmp_path, monkeypatch,
                                           capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))

    def failing_replace(source, destination):
        raise OSError("uncertain")

    monkeypatch.setattr(console.os, "replace", failing_replace)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert report["published"] is None


def test_console_018_existing_plan_not_overwritten(
    tmp_path, monkeypatch, capsys
):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    # Horodatage fige mais reste dans la fenetre de fraicheur des
    # sources (elles-memes horodatees en temps reel).
    fixed = (
        datetime.now(timezone.utc) + timedelta(hours=1)
    ).replace(microsecond=0)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

        @classmethod
        def fromisoformat(cls, value):
            return datetime.fromisoformat(value)

    monkeypatch.setattr(console, "datetime", FrozenDatetime)
    code, first, _ = run_console(capsys)
    assert code == 0
    capsys.readouterr()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_PUBLICATION_FAILED"
    plans_root = env["data"] / "sync-plans"
    assert sorted(p.name for p in plans_root.iterdir()) == sorted([
        first["plan_id"], "current.json"
    ])


def test_console_019_fingerprint_sensitive(tmp_path, monkeypatch,
                                           capsys):
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    code, first, _ = run_console(capsys)
    assert code == 0
    capsys.readouterr()
    _, first_manifest, _ = read_publication(env, first)

    # Changement metier sans nouvelle generation de source :
    # metadonnee patrimoniale d'un contenu connu.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE contents SET capture_date=? WHERE md5=?",
            (
                "2020-01-01T00:00:00+00:00",
                env["md5"]["a.jpg"].lower(),
            ),
        )
        db.commit()

    code, second, _ = run_console(capsys)
    assert code == 0
    _, second_manifest, _ = read_publication(env, second)
    assert second["plan_digest"] == first["plan_digest"]
    assert (
        second_manifest["business_fingerprint"]
        != first_manifest["business_fingerprint"]
    )


def test_console_020_cli_arguments_refused(tmp_path, monkeypatch,
                                           capsys):
    monkeypatch.setattr(console, "DATA", tmp_path / "absent")
    code = console.main(["--help"])
    captured = capsys.readouterr()
    report = json.loads(captured.out.strip())
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"


def test_console_021_import_sans_effet_bord(tmp_path):
    script = (
        "import sys;"
        f"sys.path.insert(0, {SRC!r});"
        "import amazon_sync.plan_generator;"
        "import plan_sync_console"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []


# ------------------------------------------------------------------
# L6-05-M01-V2 : corrections B1 a B5.
# ------------------------------------------------------------------

@pytest.mark.parametrize("stats", [None, "{}", '{"outcome": "PUBLISHED"}'])
def test_console_022_empty_or_incomplete_proof(
    tmp_path, monkeypatch, capsys, stats
):
    """B1 : preuve vide, illegible ou incomplete = refus."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",), proof=False)
    insert_proof(env, stats=stats)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_HERITAGE_INCONSISTENT"
    assert not (env["data"] / "sync-plans" / "current.json").exists()


def test_console_023_inconsistent_proof_counters(
    tmp_path, monkeypatch, capsys
):
    """B1 : coherence arithmetique contents/locations exigee."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",), proof=False)
    stats = proof_stats(env)
    stats["contents_after"] += 1
    insert_proof(env, stats=stats)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_HERITAGE_INCONSISTENT"


def test_console_024_no_change_proof_with_additions(
    tmp_path, monkeypatch, capsys
):
    """B1 : NO_CHANGE impose les trois compteurs d'ajouts nuls."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",), proof=False)
    stats = proof_stats(env)
    stats["outcome"] = "NO_CHANGE"
    insert_proof(env, stats=stats)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_HERITAGE_INCONSISTENT"


def test_console_025_future_proof_date(tmp_path, monkeypatch, capsys):
    """B1 : aucune publication future."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",), proof=False)
    future = (
        datetime.now(timezone.utc) + timedelta(hours=1)
    ).isoformat()
    insert_proof(env, finished_at=future)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_HERITAGE_INCONSISTENT"


def test_console_026_discordant_proof_source_dates(
    tmp_path, monkeypatch, capsys
):
    """B1 : dates sources de lapreuve exactement egales aux
    instants des generations qualifiees."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",), proof=False)
    stats = proof_stats(env)
    stats["local_finished_at"] = stale_iso(3600)
    insert_proof(env, stats=stats)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_HERITAGE_INCONSISTENT"


@pytest.mark.parametrize("case", ["missing", "state"])
def test_console_027_positive_location_issues(
    tmp_path, monkeypatch, capsys, case
):
    """B2 : localisation positive observee absente ou non PRESENT."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["heritage"])) as db:
        if case == "missing":
            db.execute(
                "DELETE FROM locations WHERE backend='AMAZON'"
            )
        else:
            db.execute(
                "UPDATE locations SET observed_state='UNKNOWN' "
                "WHERE backend='LOCAL'"
            )
        db.commit()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_HERITAGE_INCONSISTENT"


def test_console_028_referential_integrity_violation(
    tmp_path, monkeypatch, capsys
):
    """B2 : integrite referentielle du patrimoine sous snapshot."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            "INSERT INTO locations (content_id, backend, locator, "
            "observed_state, first_seen, last_seen) "
            "VALUES (999999, 'AMAZON', 'amazon-ghost', 'PRESENT', ?, ?)",
            (iso_now(), iso_now()),
        )
        db.commit()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_HERITAGE_INCONSISTENT"


def test_console_029_confirmed_journals_different_ids(
    tmp_path, monkeypatch, capsys
):
    """B3 : deux journaux confirmes avec identifiants Amazon
    differs -> REVIEW_UPLOAD, jamais d'ecrasement."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    add_upload(env, "uploads.db", "b.jpg", "DONE", "am-main")
    add_upload(env, "uploads-pilot.db", "b.jpg", "DONE", "am-pilot")
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"].get("REVIEW_UPLOAD") == 1
    assert "REINDEX_UPLOAD" not in report["actions"]
    assert "REINDEX_UPLOAD_PILOT" not in report["actions"]
    _, _, csv_bytes = read_publication(env, report)
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    b_rows = [
        row for row in rows[1:]
        if row[1] == env["md5"]["b.jpg"].lower()
    ]
    assert [row[0] for row in b_rows] == ["REVIEW_UPLOAD"]


def test_console_030_duplicate_normalized_journal_identity(
    tmp_path, monkeypatch, capsys
):
    """B3 : doublon d'identite normalisee dans un journal = refus,
    jamais d'ecrasement silencieux."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    add_upload(env, "uploads.db", "b.jpg", "DONE", "am-b")
    size = (env["photos"] / "b.jpg").stat().st_size
    with closing(sqlite3.connect(env["data"] / "uploads.db")) as db:
        db.execute(
            "INSERT INTO uploads (path, filename, md5, size, status, "
            "amazon_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'DONE', 'am-c', ?, ?)",
            (
                str(env["photos"] / "b.jpg"), "b.jpg",
                env["md5"]["b.jpg"].upper(), size,
                iso_now(), iso_now(),
            ),
        )
        db.commit()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_SOURCE_INCONSISTENT"


def test_console_031_remote_observed_confirmed_journal(
    tmp_path, monkeypatch, capsys
):
    """B3 : contenu deja observe sur Amazon et absent du local avec
    journal confirme : aucune reindexation, revue conservatrice."""
    env = build_env(tmp_path, monkeypatch, files={"a.jpg": b"photo a"})
    (env["photos"] / "b.jpg").write_bytes(b"photo b")
    md5_b = hashlib.md5(b"photo b").hexdigest()
    size_b = len(b"photo b")
    add_remote(env, "amazon-1", "a.jpg")
    observe_remote(env, "amazon-1", "a.jpg")
    add_remote(env, "amazon-2", "b.jpg", md5=md5_b)
    observe_remote(env, "amazon-2", "b.jpg", md5=md5_b)
    publish_remote(env)
    insert_proof(env)
    with closing(sqlite3.connect(env["data"] / "uploads.db")) as db:
        db.executescript(UPLOAD_DDL)
        db.execute(
            "INSERT INTO uploads (path, filename, md5, size, status, "
            "amazon_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'DONE', NULL, ?, ?)",
            (
                str(env["photos"] / "b.jpg"), "b.jpg", md5_b,
                size_b, iso_now(), iso_now(),
            ),
        )
        db.commit()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"].get("REVIEW_MISSING_LOCAL") == 1
    assert "REINDEX_UPLOAD" not in report["actions"]
    assert "DOWNLOAD" not in report["actions"]
    _, _, csv_bytes = read_publication(env, report)
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    b_rows = [row for row in rows[1:] if row[1] == md5_b]
    assert [row[0] for row in b_rows] == ["REVIEW_MISSING_LOCAL"]
    assert [row[6] for row in b_rows] == ["amazon-2"]


def test_console_032_fingerprint_reference_filename(
    tmp_path, monkeypatch, capsys
):
    """B4 : reference_filename modifiant le perimetre photographique
    change l'empreinte sans nouvelle generation source."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    code, first, _ = run_console(capsys)
    assert code == 0
    capsys.readouterr()
    _, first_manifest, _ = read_publication(env, first)

    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute(
            "UPDATE contents SET reference_filename='a.txt' WHERE md5=?",
            (env["md5"]["a.jpg"].lower(),),
        )
        db.commit()

    code, second, _ = run_console(capsys)
    assert code == 0
    _, second_manifest, _ = read_publication(env, second)
    # Aucune nouvelle generation de source.
    assert second["local_scan_id"] == first["local_scan_id"]
    assert second["amazon_publication_id"] == \
        first["amazon_publication_id"]
    assert second["heritage_refresh_id"] == first["heritage_refresh_id"]
    assert second["plan_digest"] == first["plan_digest"]
    assert (
        second_manifest["business_fingerprint"]
        != first_manifest["business_fingerprint"]
    )


def test_console_033_partial_write_completed(
    tmp_path, monkeypatch, capsys
):
    """B5 : ecriture partielle bouclee jusqu'a completion."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    real_write = os.write
    state = {"partial_done": False}

    def partial_write(descriptor, payload):
        if not state["partial_done"] and len(payload) > 1:
            state["partial_done"] = True
            return real_write(descriptor, payload[: len(payload) // 2])
        return real_write(descriptor, payload)

    monkeypatch.setattr(console.os, "write", partial_write)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    _, manifest, csv_bytes = read_publication(env, report)
    assert manifest["plan_digest"] == hashlib.sha256(
        csv_bytes
    ).hexdigest()


def test_console_034_csv_volumes_inconsistent(
    tmp_path, monkeypatch, capsys
):
    """B5 : volumes CSV recalcules et compares au resultat et au
    manifest ; COMMON comptabilise mais jamais ecrit."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    original_build = console.build_plan

    def corrupting_build(*args, **kwargs):
        result = original_build(*args, **kwargs)
        result["volumes"]["UPLOAD"] += 1
        return result

    monkeypatch.setattr(console, "build_plan", corrupting_build)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_PUBLICATION_FAILED"
    assert not (env["data"] / "sync-plans" / "current.json").exists()


def test_console_035_sources_expire_during_generation(
    tmp_path, monkeypatch, capsys
):
    """B5 : expiration certaine des sources pendant la generation :
    PLAN_SOURCE_STALE, pointeur precedent conserve."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    code, first, _ = run_console(capsys)
    assert code == 0
    capsys.readouterr()

    fixed = datetime.now(timezone.utc) + timedelta(hours=25)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

        @classmethod
        def fromisoformat(cls, value):
            return datetime.fromisoformat(value)

    monkeypatch.setattr(console, "datetime", FrozenDatetime)
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_SOURCE_STALE"
    pointer = json.loads(
        (env["data"] / "sync-plans" / "current.json").read_text()
    )
    assert pointer["plan_id"] == first["plan_id"]
    assert pointer["plan_digest"] == first["plan_digest"]


def test_console_036_sources_expire_during_pointer_write(
    tmp_path, monkeypatch, capsys
):
    """B5.1 : expiration des sources pendant l'ecriture complete du
    pointeur temporaire : PLAN_SOURCE_STALE au dernier instant,
    ancien pointeur inchange, aucun temporaire orphelin."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    code, first, _ = run_console(capsys)
    assert code == 0
    capsys.readouterr()

    fixed = datetime.now(timezone.utc) + timedelta(hours=25)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

        @classmethod
        def fromisoformat(cls, value):
            return datetime.fromisoformat(value)

    real_write = console._write_private

    def expire_during_pointer_write(path, payload):
        real_write(path, payload)
        if path.name.startswith(".current-"):
            # Expiration certaine pendant l'ecriture du pointeur
            # temporaire, apres l'ancien point de controle.
            monkeypatch.setattr(
                console, "datetime", FrozenDatetime
            )

    monkeypatch.setattr(
        console, "_write_private", expire_during_pointer_write
    )
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "FAIL")
    assert report["error_code"] == "PLAN_SOURCE_STALE"
    pointer = json.loads(
        (env["data"] / "sync-plans" / "current.json").read_text()
    )
    assert pointer["plan_id"] == first["plan_id"]
    assert pointer["plan_digest"] == first["plan_digest"]
    assert not [
        child for child in (env["data"] / "sync-plans").iterdir()
        if child.name.startswith(".current-")
    ]


# ------------------------------------------------------------------
# Console : arbitrages patrimoniaux decides (L6-05-M01).
# ------------------------------------------------------------------

def test_console_037_restore_local_absence_publishes_download(
    tmp_path, monkeypatch, capsys
):
    """D42=A : RESTORE transforme la disparition unilaterale locale
    en DOWNLOAD publie dans le plan."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg", "b.jpg"))
    simulate_local_absence(env, "b.jpg")
    insert_arbitration(env, "b.jpg", "RESTORE")
    seed_proof(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"]["COMMON"] == 1
    assert report["actions"]["DOWNLOAD"] == 1
    assert report["row_count"] == 1
    assert report["volumes_octets"]["DOWNLOAD"] == (
        (env["photos"] / "a.jpg").stat().st_size
    )
    _, manifest, csv_bytes = read_publication(env, report)
    assert manifest["actions"]["DOWNLOAD"] == 1
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    assert [row[0] for row in rows[1:]] == ["DOWNLOAD"]
    assert rows[1][1] == env["md5"]["b.jpg"].lower()


def test_console_038_accept_gap_counted_without_csv_row(
    tmp_path, monkeypatch, capsys
):
    """D40=A : ACCEPT_GAP est comptabilise dans la synthese, jamais
    ecrit dans le CSV ; l'empreinte metier depend de la decision."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg", "b.jpg"))
    simulate_local_absence(env, "b.jpg")
    insert_arbitration(env, "b.jpg", "ACCEPT_GAP")
    seed_proof(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"]["COMMON"] == 1
    assert report["actions"]["ACCEPTED_GAP"] == 1
    assert "REVIEW_MISSING_LOCAL" not in report["actions"]
    assert report["row_count"] == 0
    _, manifest, csv_bytes = read_publication(env, report)
    assert manifest["volumes_octets"]["ACCEPTED_GAP"] == (
        (env["photos"] / "a.jpg").stat().st_size
    )
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    assert rows == [list(plan_generator.PLAN_COLUMNS)]
    fingerprint = manifest["business_fingerprint"]

    # Retrait de la decision : plan identique par ailleurs, mais
    # l'empreinte metier change (arbitrages inclus, preuves non).
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("DELETE FROM arbitrations")
        db.commit()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    _, manifest, _ = read_publication(env, report)
    assert manifest["business_fingerprint"] != fingerprint
    assert manifest["actions"] == {
        "COMMON": 1, "REVIEW_MISSING_LOCAL": 1,
    }


def test_console_039_without_arbitration_parity(
    tmp_path, monkeypatch, capsys
):
    """Parite : sans decision, la disparition unilaterale locale
    reste REVIEW_MISSING_LOCAL, comportement historique."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg", "b.jpg"))
    simulate_local_absence(env, "b.jpg")
    seed_proof(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"] == {
        "COMMON": 1, "REVIEW_MISSING_LOCAL": 1,
    }
    assert report["row_count"] == 1
    _, _, csv_bytes = read_publication(env, report)
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    assert [row[0] for row in rows[1:]] == ["REVIEW_MISSING_LOCAL"]


def test_console_040_restore_amazon_absence_publishes_upload(
    tmp_path, monkeypatch, capsys
):
    """D42=A : RESTORE sur une disparition unilaterale Amazon
    produit UPLOAD ; sans decision, REVIEW_MISSING_AMAZON reste."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg", "b.jpg"))
    remove_remote_asset(env, "b.jpg")
    publish_remote(env)
    insert_arbitration(
        env, "b.jpg", "RESTORE", situation="AMAZON_ABSENT"
    )
    seed_proof(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"]["UPLOAD"] == 1
    assert report["row_count"] == 1
    _, _, csv_bytes = read_publication(env, report)
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    assert [row[0] for row in rows[1:]] == ["UPLOAD"]

    # Sans decision : la revue historique est preservee.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("DELETE FROM arbitrations")
        db.commit()
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"] == {
        "COMMON": 1, "REVIEW_MISSING_AMAZON": 1,
    }


def test_console_041_disappearance_and_non_applicable_decisions(
    tmp_path, monkeypatch, capsys
):
    """D41=B : la disparition bilaterale acceptee est comptabilisee
    sans ligne CSV ; REQUEST_DELETION et les decisions non
    applicables sont ignorees par le generateur."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    simulate_local_absence(env, "b.jpg")
    insert_arbitration(
        env, "b.jpg", "ACCEPT_DISAPPEARANCE",
        situation="BOTH_ABSENT",
        decided_by=heritage_absence.AUTO_DECIDED_BY,
    )
    seed_proof(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"] == {
        "COMMON": 1, "ACCEPTED_DISAPPEARANCE": 1,
    }
    assert report["row_count"] == 0


def test_console_042_non_applicable_decisions_ignored(
    tmp_path, monkeypatch, capsys
):
    """REQUEST_DELETION n'est jamais transmis au generateur ; une
    decision portee par un contenu present des deux cotes est
    ignoree."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg",))
    simulate_local_absence(env, "b.jpg")
    insert_arbitration(env, "b.jpg", "REQUEST_DELETION")
    insert_arbitration(env, "a.jpg", "ACCEPT_GAP")
    seed_proof(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"] == {
        "COMMON": 1, "REVIEW_MISSING_BOTH": 1,
    }
    assert report["row_count"] == 1


def test_console_043_restore_opposite_side_never_applied(
    tmp_path, monkeypatch, capsys
):
    """Decision RESTORE enregistree pour le cote oppose a la
    disparition observee : jamais appliquee, la disparition locale
    reste REVIEW_MISSING_LOCAL, aucun DOWNLOAD."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg", "b.jpg"))
    simulate_local_absence(env, "b.jpg")
    insert_arbitration(
        env, "b.jpg", "RESTORE", situation="AMAZON_ABSENT"
    )
    seed_proof(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"] == {
        "COMMON": 1, "REVIEW_MISSING_LOCAL": 1,
    }
    assert report["row_count"] == 1
    _, _, csv_bytes = read_publication(env, report)
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    assert [row[0] for row in rows[1:]] == ["REVIEW_MISSING_LOCAL"]


def test_console_044_accept_gap_opposite_side_never_applied(
    tmp_path, monkeypatch, capsys
):
    """Decisions ACCEPT_GAP et RESTORE enregistrees pour le cote
    oppose a la disparition observee cote Amazon : jamais appliquees,
    la disparition reste REVIEW_MISSING_AMAZON, aucun ACCEPTED_GAP
    ni UPLOAD."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg", "b.jpg"))
    remove_remote_asset(env, "b.jpg")
    publish_remote(env)
    insert_arbitration(
        env, "b.jpg", "ACCEPT_GAP", situation="LOCAL_ABSENT"
    )
    seed_proof(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"] == {
        "COMMON": 1, "REVIEW_MISSING_AMAZON": 1,
    }
    assert report["row_count"] == 1

    # Idem pour RESTORE : aucune restauration transverse.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("DELETE FROM arbitrations")
        db.commit()
    insert_arbitration(
        env, "b.jpg", "RESTORE", situation="LOCAL_ABSENT"
    )
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"] == {
        "COMMON": 1, "REVIEW_MISSING_AMAZON": 1,
    }
    assert report["row_count"] == 1


def test_console_045_decision_not_applied_while_side_uncertain(
    tmp_path, monkeypatch, capsys
):
    """Incertitude patrimoniale (emplacement UNKNOWN) : une decision
    unilaterale conservee n'est pas appliquee au plan tant que la
    situation n'est pas qualifiee ; le retour a une disparition
    qualifiee la reapplique."""
    env = build_env(tmp_path, monkeypatch)
    prepare(env, remote=("a.jpg", "b.jpg"))
    simulate_local_absence(env, "b.jpg")
    insert_arbitration(env, "b.jpg", "ACCEPT_GAP")

    def set_local_state(state):
        with closing(sqlite3.connect(env["heritage"])) as db:
            db.execute(
                "UPDATE locations SET observed_state=?"
                " WHERE backend='LOCAL' AND content_id=("
                " SELECT content_id FROM contents"
                " WHERE lower(md5)=?)",
                (state, env["md5"]["b.jpg"].lower()),
            )
            db.commit()

    # Emplacement local incertain : la decision conservee n'est pas
    # appliquee, la disparition reste REVIEW_MISSING_LOCAL.
    set_local_state("UNKNOWN")
    seed_proof(env)

    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"] == {
        "COMMON": 1, "REVIEW_MISSING_LOCAL": 1,
    }
    assert report["row_count"] == 1
    _, _, csv_bytes = read_publication(env, report)
    rows = list(csv.reader(
        io.StringIO(csv_bytes.decode("utf-8")), delimiter=";"
    ))
    assert [row[0] for row in rows[1:]] == ["REVIEW_MISSING_LOCAL"]

    # Retour a une disparition qualifiee : la decision est de
    # nouveau appliquee (ACCEPTED_GAP, hors CSV).
    set_local_state("ABSENT")
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"]["COMMON"] == 1
    assert report["actions"]["ACCEPTED_GAP"] == 1
    assert "REVIEW_MISSING_LOCAL" not in report["actions"]
    assert report["row_count"] == 0

    # Idem pour RESTORE : aucune restauration pendant l'incertitude.
    with closing(sqlite3.connect(env["heritage"])) as db:
        db.execute("DELETE FROM arbitrations")
        db.commit()
    insert_arbitration(env, "b.jpg", "RESTORE")
    set_local_state("UNKNOWN")
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"] == {
        "COMMON": 1, "REVIEW_MISSING_LOCAL": 1,
    }
    assert report["row_count"] == 1
    set_local_state("ABSENT")
    code, report, captured = run_console(capsys)
    assert_terminal(report, captured, code, "OK")
    assert report["actions"]["DOWNLOAD"] == 1
    assert report["row_count"] == 1
