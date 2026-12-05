import argparse
import json
import sqlite3

from pathlib import Path
from contextlib import closing

from amazon_sync.client import AmazonClient
from amazon_sync.inventory_manager import InventoryManager
from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import AmazonError


ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data/amazon.db"

parser = argparse.ArgumentParser()

parser.add_argument(
    "--execute",
    action="store_true"
)

parser.add_argument(
    "--max-pages",
    type=int,
    default=50
)

args = parser.parse_args()

if args.max_pages < 1:
    parser.error("Invalid max-pages")

try:

    with execution_lock(ROOT / "data/inventory.lock"):

        if args.execute:
            uri = f"file:{DB}?mode=rw"
        else:
            uri = f"file:{DB}?mode=ro"

        with closing(sqlite3.connect(uri, uri=True)) as db:

            state = db.execute("""
                SELECT completed
                FROM scan_state
                WHERE id = 1
            """).fetchone()

            if not state or state[0] != 1:
                raise RuntimeError(
                    "Initial inventory incomplete"
                )

            with AmazonClient() as client:

                manager = InventoryManager(
                    client,
                    db,
                )

                print(
                    "MODE :",
                    "EXECUTE" if args.execute
                    else "DRY-RUN"
                )

                result = manager.refresh(
                    execute=args.execute,
                    max_pages=args.max_pages,
                )

                print("\n--- BILAN ---")

                print(json.dumps(
                    result,
                    indent=2
                ))

                if not (
                    result["scan_completed"]
                    and result["count_matches"]
                ):
                    raise SystemExit(2)

except (AmazonError, RuntimeError) as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
