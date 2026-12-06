import json
import sqlite3
import time

from pathlib import Path
from contextlib import closing

from amazon_sync.heritage_store import HeritageStore
from amazon_sync.download_manager import execution_lock


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


def source_uri(path):
    if not path.is_file():
        raise FileNotFoundError(path)

    return path.resolve().as_uri() + "?mode=ro"


def validate_source(db, schema):

    integrity = db.execute(
        f"PRAGMA {schema}.integrity_check"
    ).fetchone()[0]

    if integrity != "ok":
        raise RuntimeError(
            f"Integrity failure: {schema}"
        )

    invalid = db.execute(f"""
        SELECT COUNT(*)
        FROM {schema}.assets
        WHERE md5 IS NULL
           OR length(md5) != 32
           OR lower(md5) GLOB '*[^0-9a-f]*'
           OR size IS NULL
           OR typeof(size) != 'integer'
           OR size < 0
    """).fetchone()[0]

    if invalid:
        raise RuntimeError(
            f"{schema}: {invalid} invalid assets"
        )

    count = db.execute(f"""
        SELECT COUNT(*)
        FROM {schema}.assets
    """).fetchone()[0]

    if not count:
        raise RuntimeError(
            f"Empty source: {schema}"
        )

    return count


def bootstrap():

    started = time.monotonic()

    with HeritageStore(DATA / "heritage.db") as store:

        db = store.db

        db.execute(
            "ATTACH DATABASE ? AS local_source",
            (source_uri(DATA / "local.db"),)
        )

        db.execute(
            "ATTACH DATABASE ? AS amazon_source",
            (source_uri(DATA / "amazon.db"),)
        )

        now = store.now()

        print("=== CONTROLE DES SOURCES ===")

        with db:

            db.execute("BEGIN IMMEDIATE")

            if any(store.stats().values()):
                raise RuntimeError(
                    "Heritage database is not empty"
                )

            local_count = validate_source(
                db, "local_source"
            )

            amazon_count = validate_source(
                db, "amazon_source"
            )

            errors = db.execute("""
                SELECT COUNT(*)
                FROM local_source.errors
            """).fetchone()[0]

            if errors:
                raise RuntimeError(
                    f"Local inventory has {errors} errors"
                )

            expected = db.execute("""
                SELECT COUNT(*)
                FROM (
                    SELECT lower(md5), size
                    FROM local_source.assets

                    UNION

                    SELECT lower(md5), size
                    FROM amazon_source.assets
                )
            """).fetchone()[0]

            print("Local :", local_count)
            print("Amazon :", amazon_count)
            print("Contenus uniques :", expected)

            print("\n=== IMPORT DES CONTENUS ===")

            db.execute("""
                INSERT INTO contents (
                    md5,
                    size,
                    reference_filename,
                    capture_date,
                    first_seen,
                    last_seen,
                    desired_state
                )

                SELECT
                    md5,
                    size,
                    MAX(filename),
                    MIN(capture_date),
                    ?,
                    ?,
                    'KEEP'
                FROM (
                    SELECT
                        lower(md5) AS md5,
                        size,
                        filename,
                        capture_date
                    FROM local_source.assets

                    UNION ALL

                    SELECT
                        lower(md5),
                        size,
                        filename,
                        capture_date
                    FROM amazon_source.assets
                )
                GROUP BY md5, size
            """, (now, now))

            print("\n=== LOCALISATIONS LOCALES ===")

            db.execute("""
                INSERT INTO locations (
                    content_id,
                    backend,
                    locator,
                    observed_state,
                    first_seen,
                    last_seen
                )
                SELECT
                    c.content_id,
                    'LOCAL',
                    a.path,
                    'PRESENT',
                    ?,
                    ?
                FROM local_source.assets a
                JOIN contents c
                  ON c.md5 = lower(a.md5)
                 AND c.size = a.size
            """, (now, now))

            print("\n=== LOCALISATIONS AMAZON ===")

            db.execute("""
                INSERT INTO locations (
                    content_id,
                    backend,
                    locator,
                    observed_state,
                    first_seen,
                    last_seen
                )
                SELECT
                    c.content_id,
                    'AMAZON',
                    a.amazon_id,
                    'PRESENT',
                    ?,
                    ?
                FROM amazon_source.assets a
                JOIN contents c
                  ON c.md5 = lower(a.md5)
                 AND c.size = a.size
            """, (now, now))

            print("\n=== HISTORISATION INITIALE ===")

            db.execute("""
                INSERT INTO events (
                    content_id,
                    event_type,
                    occurred_at,
                    details_json
                )
                SELECT
                    content_id,
                    'CONTENT_DISCOVERED',
                    ?,
                    '{"source":"bootstrap"}'
                FROM contents
            """, (now,))

            db.execute("""
                INSERT INTO events (
                    content_id,
                    event_type,
                    occurred_at,
                    details_json
                )
                SELECT
                    content_id,
                    'LOCATION_DISCOVERED',
                    ?,
                    json_object(
                        'backend', backend,
                        'locator', locator,
                        'source', 'bootstrap'
                    )
                FROM locations
            """, (now,))

            print("\n=== VALIDATION AVANT COMMIT ===")

            result = store.stats()

            expected_locations = (
                local_count + amazon_count
            )

            if result["contents"] != expected:
                raise RuntimeError(
                    "Content count mismatch"
                )

            if result["locations"] != expected_locations:
                raise RuntimeError(
                    "Location count mismatch"
                )

            if result["events"] != (
                expected + expected_locations
            ):
                raise RuntimeError(
                    "Event count mismatch"
                )

            if result["deletion_requests"] != 0:
                raise RuntimeError(
                    "Unexpected deletion requests"
                )

            if db.execute(
                "PRAGMA foreign_key_check"
            ).fetchone():
                raise RuntimeError(
                    "Foreign key violation"
                )

            if db.execute(
                "PRAGMA main.integrity_check"
            ).fetchone()[0] != "ok":
                raise RuntimeError(
                    "Heritage integrity failure"
                )

        print("\n=== IMPORT TERMINE ===")

        result["unique_GB"] = round(
            result["unique_bytes"] / 1e9, 3
        )

        result["duration_seconds"] = round(
            time.monotonic() - started, 2
        )

        print(json.dumps(result, indent=2))

        print("Transaction validee.")
        print("Aucun fichier physique modifie.")
        print("Aucun transfert Amazon.")


if __name__ == "__main__":

    with execution_lock(DATA / "inventory.lock"):
        with execution_lock(DATA / "local.lock"):
            with execution_lock(DATA / "heritage.lock"):
                bootstrap()
