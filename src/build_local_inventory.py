import argparse
import json

from pathlib import Path

from amazon_sync.diskoptim_adapter import DiskoptimAdapter
from amazon_sync.local_inventory import LocalInventoryManager
from amazon_sync.download_manager import execution_lock


ROOT = Path(__file__).resolve().parents[1]

parser = argparse.ArgumentParser()

parser.add_argument(
    "--limit",
    type=int,
    default=1000,
)

parser.add_argument(
    "--full",
    action="store_true",
)

parser.add_argument(
    "--cleanup",
    action="store_true",
    help="Remove obsolete SQLite entries",
)

args = parser.parse_args()

if args.cleanup and not args.full:
    parser.error("--cleanup requires --full")

if args.limit < 1:
    parser.error("Invalid limit")

with execution_lock(ROOT / "data/local.lock"):

    with LocalInventoryManager(
        None,
        ROOT / "data/local.db",
    ) as manager:

        result = manager.run(
            limit=None if args.full else args.limit,
            cleanup=args.cleanup,
            adapter_factory=lambda: DiskoptimAdapter(
                ROOT / "config/local_scope.json"
            ),
        )

        print("\n--- BILAN LOCAL ---")

        print(json.dumps(
            result,
            indent=2
        ))

        if result["errors"]:
            raise SystemExit(2)
