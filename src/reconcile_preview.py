import os
import sqlite3
import time
import json

from pathlib import Path
from contextlib import closing

from amazon_sync.diskoptim_adapter import DiskoptimAdapter
from amazon_sync.local_inventory import fingerprint
from amazon_sync.download_manager import execution_lock


ROOT = Path(__file__).resolve().parents[1]
started = time.monotonic()


def reconcile():

    adapter = DiskoptimAdapter(
        ROOT / "config/local_scope.json"
    )

    with closing(sqlite3.connect(
        (ROOT / "data/local.db").as_uri() + "?mode=ro",
        uri=True
    )) as db:

        db.execute(
            "ATTACH DATABASE ? AS amazon",
            ((ROOT / "data/amazon.db").as_uri()
             + "?mode=ro",)
        )

        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")

        print("=== CONTROLE DES REFERENTIELS ===")

        for schema in ("main", "amazon"):

            integrity = db.execute(
                f"PRAGMA {schema}.integrity_check"
            ).fetchall()

            if integrity != [("ok",)]:
                raise RuntimeError(
                    f"Invalid database: {schema}"
                )

            invalid = db.execute(f"""
                SELECT COUNT(*)
                FROM {schema}.assets
                WHERE md5 IS NULL
                   OR LENGTH(md5) != 32
                   OR LOWER(md5) GLOB '*[^0-9a-f]*'
                   OR size IS NULL
                   OR size < 0
            """).fetchone()[0]

            if invalid:
                raise RuntimeError(
                    f"Invalid metadata: {schema}"
                )

            print(schema, ": OK")

        errors = db.execute(
            "SELECT COUNT(*) FROM main.errors"
        ).fetchone()[0]

        if errors:
            raise RuntimeError("Local inventory errors")

        cached = {
            row[0]: tuple(row[1:])
            for row in db.execute("""
                SELECT path, size, mtime_ns,
                       ctime_ns, device, inode
                FROM main.assets
            """)
        }

        expected = set()
        missing = 0
        changed = 0

        for asset in adapter.iter_assets():

            path = asset["path"]
            expected.add(path)

            if path not in cached:
                missing += 1
                continue

            try:
                current = fingerprint(os.stat(path))
                if current != cached[path]:
                    changed += 1
            except OSError:
                changed += 1

        obsolete = len(set(cached) - expected)

        print("Fichiers attendus :", len(expected))
        print("Fichiers en cache :", len(cached))
        print("MD5 manquants :", missing)
        print("Fichiers modifies :", changed)
        print("Entrees obsoletes :", obsolete)

        if not expected or missing or changed or obsolete:
            raise RuntimeError(
                "Local inventory incomplete or obsolete"
            )

        print("\n=== INVENTAIRES ===")

        for schema in ("main", "amazon"):

            count, size = db.execute(f"""
                SELECT COUNT(*), SUM(size)
                FROM {schema}.assets
            """).fetchone()

            unique, unique_size = db.execute(f"""
                SELECT COUNT(*), SUM(size)
                FROM (
                    SELECT DISTINCT LOWER(md5), size
                    FROM {schema}.assets
                )
            """).fetchone()

            result = {
                "files": count,
                "unique_contents": unique,
                "duplicate_copies": count - unique,
                "total_GB": round(size / 1e9, 3),
                "unique_GB": round(unique_size / 1e9, 3),
                "duplicate_GB": round(
                    (size - unique_size) / 1e9, 3
                ),
            }

            print(schema)
            print(json.dumps(result, indent=2))

        print("\n=== RECONCILIATION ===")

        rows = db.execute("""
            WITH
            local AS (
                SELECT DISTINCT LOWER(md5) AS md5, size
                FROM main.assets
            ),
            remote AS (
                SELECT DISTINCT LOWER(md5) AS md5, size
                FROM amazon.assets
            ),
            common AS (
                SELECT md5, size FROM local
                INTERSECT
                SELECT md5, size FROM remote
            ),
            local_only AS (
                SELECT md5, size FROM local
                EXCEPT
                SELECT md5, size FROM remote
            ),
            remote_only AS (
                SELECT md5, size FROM remote
                EXCEPT
                SELECT md5, size FROM local
            )
            SELECT 'COMMON',
                   COUNT(*), COALESCE(SUM(size),0)
            FROM common

            UNION ALL

            SELECT 'LOCAL_ONLY',
                   COUNT(*), COALESCE(SUM(size),0)
            FROM local_only

            UNION ALL

            SELECT 'REMOTE_ONLY',
                   COUNT(*), COALESCE(SUM(size),0)
            FROM remote_only
        """).fetchall()

        report = {}

        for category, count, size in rows:

            report[category] = {
                "unique_contents": count,
                "bytes": size,
                "GB": round(size / 1e9, 3),
            }

        print(json.dumps(report, indent=2))

        print("\n=== LOCAL_ONLY PAR FORMAT ===")

        for row in db.execute("""
            SELECT l.extension,
                   COUNT(DISTINCT LOWER(l.md5)
                         || ':' || l.size),
                   COUNT(*),
                   ROUND(SUM(l.size)/1e9,3)
            FROM main.assets l
            LEFT JOIN (
                SELECT DISTINCT LOWER(md5) AS md5, size
                FROM amazon.assets
            ) a
              ON a.md5 = LOWER(l.md5)
             AND a.size = l.size
            WHERE a.md5 IS NULL
            GROUP BY l.extension
            ORDER BY COUNT(*) DESC
        """):
            print(row)

        print("\nDuree :", round(
            time.monotonic() - started, 2
        ), "secondes")

        print("Aucun transfert effectue.")
        print("Aucune base modifiee.")


with execution_lock(ROOT / "data/inventory.lock"):
    with execution_lock(ROOT / "data/local.lock"):
        reconcile()
