import argparse
import json

from pathlib import Path

from amazon_sync.client import AmazonClient
from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import AmazonError


ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "data/amazon-staging.db"

parser = argparse.ArgumentParser()

parser.add_argument(
    "--max-pages",
    type=int,
    default=5,
)

parser.add_argument(
    "--full",
    action="store_true",
)

args = parser.parse_args()

if args.max_pages < 1:
    parser.error("Invalid max-pages")

try:

    with execution_lock(
        ROOT / "data/inventory.lock"
    ):

        with AmazonClient() as client:

            with FullInventoryManager(
                client,
                STAGING,
            ) as manager:

                result = manager.run(
                    max_pages=(
                        None if args.full
                        else args.max_pages
                    )
                )

                print("\n--- BILAN STAGING ---")
                print(json.dumps(
                    result,
                    indent=2
                ))

                print(
                    "\nReferentiel amazon.db "
                    "non modifie"
                )

except AmazonError as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
