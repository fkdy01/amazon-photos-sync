import argparse
import json
import sqlite3

from pathlib import Path
from contextlib import closing

from amazon_sync.browser_client import BrowserAmazonClient
from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.remote_revalidator import RemoteRevalidator
from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import AmazonError


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

STAGING = DATA / "amazon-staging-browser.db"

parser = argparse.ArgumentParser()

parser.add_argument(
    "--max-pages",
    type=int,
    default=10,
)

parser.add_argument(
    "--full",
    action="store_true",
)

args = parser.parse_args()

if args.max_pages < 1:
    parser.error("Invalid max-pages")

try:

    with execution_lock(DATA / "inventory.lock"):

        with BrowserAmazonClient() as client:

            with FullInventoryManager(
                client,
                STAGING,
                page_size=200,
                delay=1,
            ) as manager:

                result = manager.run(
                    max_pages=(
                        None if args.full
                        else args.max_pages
                    ),
                )

                print("\n=== COLLECTE ===")

                print(json.dumps(
                    result,
                    indent=2
                ))

            with closing(sqlite3.connect(
                STAGING.as_uri() + "?mode=ro",
                uri=True,
            )) as db:

                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")

                result = RemoteRevalidator(
                    client,
                    db,
                    delay=1,
                ).validate()

                print("\n=== REVALIDATION ===")

                print(json.dumps(
                    result,
                    indent=2
                ))

    print("\nBROWSER_INVENTORY_OK")
    print("Referentiel amazon.db inchange")

except (
    AmazonError,
    sqlite3.Error,
    RuntimeError,
) as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
