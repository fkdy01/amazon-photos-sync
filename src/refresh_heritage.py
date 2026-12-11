"""Record verified inventory observations without inferring any disappearance."""

import argparse
import json
import os
import sqlite3
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync.download_manager import execution_lock
from amazon_sync.heritage_store import HeritageStore
from amazon_sync.local_inventory import fingerprint


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


def require_recent(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise RuntimeError("Inventory timestamp has no timezone")
    age = (datetime.now(timezone.utc) - timestamp).total_seconds()
    if not 0 <= age <= 86400:
        raise RuntimeError("A fresh verified inventory is required")


def validate_source(db, backend):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise RuntimeError("Source integrity failure")
    count = db.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    invalid = db.execute("""
        SELECT COUNT(*) FROM assets
        WHERE md5 IS NULL OR length(md5) != 32
           OR lower(md5) GLOB '*[^0-9a-f]*'
           OR typeof(size) != 'integer' OR size < 0
    """).fetchone()[0]
    if not count or invalid:
        raise RuntimeError("Empty or invalid inventory")
    if backend == "LOCAL":
        row = db.execute("""
            SELECT status, finished_at, stats_json FROM scan_history
            ORDER BY scan_id DESC LIMIT 1
        """).fetchone()
        if not row or row[0] != "COMPLETE":
            raise RuntimeError("Complete local scan required")
        require_recent(row[1])
        stats = json.loads(row[2])
        if (stats.get("processed") != count or stats.get("unseen_assets") != 0
                or stats.get("errors") != 0 or stats.get("cache_errors") != 0
                or db.execute("SELECT COUNT(*) FROM errors").fetchone()[0]):
            raise RuntimeError("Local inventory requires review")
        for path, size, mtime, ctime, device, inode in db.execute("""
            SELECT path, size, mtime_ns, ctime_ns, device, inode FROM assets
        """):
            if fingerprint(Path(path).stat()) != (size, mtime, ctime, device, inode):
                raise RuntimeError("Local file changed since the scan")
    elif backend == "AMAZON":
        row = db.execute("""
            SELECT published_at, new_count FROM publication_history
            ORDER BY published_at DESC LIMIT 1
        """).fetchone()
        if not row or row[1] != count:
            raise RuntimeError("Published remote inventory required")
        require_recent(row[0])
    else:
        raise ValueError("Invalid backend")
    return count


def refresh(backends, execute=False, data=DATA):
    os.umask(0o077)
    data = Path(data).resolve()
    with ExitStack() as stack:
        for name in ("inventory.lock", "local.lock", "heritage.lock"):
            stack.enter_context(execution_lock(data / name))
        sources = {}
        for backend in backends:
            path = data / ("local.db" if backend == "LOCAL" else "amazon.db")
            db = stack.enter_context(closing(sqlite3.connect(
                path.as_uri() + "?mode=ro", uri=True,
            )))
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            print(backend, "validated observations:", validate_source(db, backend), flush=True)
            sources[backend] = db
        if not execute:
            print("HERITAGE_REFRESH_DRY_RUN_OK", flush=True)
            return

        heritage_path = data / "heritage.db"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = data / "backups" / f"heritage-before-refresh-{stamp}.db"
        backup.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(heritage_path.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(backup)) as target:
                source.backup(target)
                if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise RuntimeError("Heritage backup integrity failure")
        print("Sauvegarde :", backup, flush=True)

        with HeritageStore(heritage_path) as store:
            before = store.stats()
            for backend, db in sources.items():
                locator = "path" if backend == "LOCAL" else "amazon_id"
                rows = db.execute(f"""
                    SELECT md5, size, {locator}, filename, capture_date FROM assets
                    ORDER BY {locator}
                """)
                for index, (md5, size, location, name, captured) in enumerate(rows, 1):
                    store.observe(md5, size, backend, location, name, captured)
                    if index % 5000 == 0:
                        print(backend, "observations recorded:", index, flush=True)
            if store.db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Heritage foreign key violation")
            print(json.dumps({"before": before, "after": store.stats()}, indent=2), flush=True)
        print("HERITAGE_REFRESH_OK", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("LOCAL", "AMAZON", "BOTH"), default="BOTH")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    refresh(["LOCAL", "AMAZON"] if args.backend == "BOTH" else [args.backend], args.execute)
