import json
import sqlite3
import time

from pathlib import Path
from contextlib import closing
from collections import Counter

from amazon_sync.browser_client import BrowserAmazonClient
from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.inventory_manager import InventoryManager
from amazon_sync.staging_validator import validate_checkpoint
from amazon_sync.download_manager import execution_lock


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

STAGING = DATA / "amazon-staging-browser.db"

OFFSETS = (2800, 3000, 3200)
LIMIT = 200

COLUMNS = """
    amazon_id, filename, md5, size,
    mime_type, created_date, modified_date,
    capture_date
"""


def diagnose(client, db):

    report = validate_checkpoint(db)

    client.authenticate()

    expected = report["expected_count"]

    for offset in OFFSETS:

        stored = db.execute("""
            SELECT ids FROM pages
            WHERE offset=?
        """, (offset,)).fetchone()[0]

        historical = db.execute(f"""
            SELECT {COLUMNS}
            FROM assets
            ORDER BY rowid
            LIMIT ? OFFSET ?
        """, (LIMIT, offset)).fetchall()

        historical = [
            tuple(row) for row in historical
        ]

        reconstructed = (
            FullInventoryManager.signature(
                historical
            ) == stored
        )

        historical_ids = {
            row[0] for row in historical
        }

        previous_ids = None
        previous_signature = None

        print(
            f"\n=== OFFSET {offset} ==="
        )

        print(
            "Historical page reconstructed:",
            reconstructed
        )

        for attempt in range(1, 4):

            response = client.search(
                offset=offset,
                limit=LIMIT,
            )

            rows = [
                InventoryManager.normalize(item)
                for item in response["data"]
            ]

            signature = (
                FullInventoryManager.signature(rows)
            )

            ids = {row[0] for row in rows}

            unknown = 0
            changed_fields = Counter()

            for row in rows:

                cached = db.execute(f"""
                    SELECT {COLUMNS}
                    FROM assets
                    WHERE amazon_id=?
                """, (row[0],)).fetchone()

                if cached is None:

                    unknown += 1
                    continue

                fields = (
                    "amazon_id",
                    "filename",
                    "md5",
                    "size",
                    "mime_type",
                    "created_date",
                    "modified_date",
                    "capture_date",
                )

                for field, old, new in zip(
                    fields, cached, row[:8]
                ):

                    if old != new:
                        changed_fields[field] += 1

            dates = Counter(
                row[5] for row in rows
            )

            result = {
                "offset": offset,
                "attempt": attempt,
                "remote_count": response["count"],
                "count_unchanged": (
                    response["count"] == expected
                ),
                "signature_matches_stored": (
                    signature == stored
                ),
                "distinct_ids": len(ids),
                "unknown_assets": unknown,
                "changed_fields": dict(changed_fields),
                "max_same_created_date": max(
                    dates.values(), default=0
                ),
            }

            if reconstructed:

                result.update({
                    "same_historical_ids": (
                        ids == historical_ids
                    ),
                    "missing_from_page": len(
                        historical_ids - ids
                    ),
                    "added_to_page": len(
                        ids - historical_ids
                    ),
                })

            if previous_ids is not None:

                result.update({
                    "same_ids_as_previous": (
                        ids == previous_ids
                    ),
                    "same_signature_as_previous": (
                        signature == previous_signature
                    ),
                })

            print(json.dumps(
                result,
                indent=2
            ), flush=True)

            previous_ids = ids
            previous_signature = signature

            time.sleep(1)


with execution_lock(DATA / "inventory.lock"):

    with BrowserAmazonClient() as client:

        with closing(sqlite3.connect(
            STAGING.as_uri() + "?mode=ro",
            uri=True,
        )) as db:

            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")

            diagnose(client, db)

print("\nDIAGNOSTIC_COMPLETE")
