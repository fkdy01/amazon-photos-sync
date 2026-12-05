import argparse
import json

from pathlib import Path

from amazon_sync.inventory_publisher import (
    InventoryPublisher,
)

from amazon_sync.download_manager import (
    execution_lock,
)

from amazon_sync.exceptions import AmazonError


ROOT = Path(__file__).resolve().parents[1]

parser = argparse.ArgumentParser()

parser.add_argument(
    "--execute",
    action="store_true"
)

parser.add_argument(
    "--allow-removed",
    action="store_true"
)

parser.add_argument(
    "--max-age-hours",
    type=float,
    default=24,
)

args = parser.parse_args()

try:

    with execution_lock(
        ROOT / "data/inventory.lock"
    ):

        publisher = InventoryPublisher(
            ROOT / "data/amazon.db",
            ROOT / "data/amazon-staging.db",
            ROOT / "data/backups",
            max_age_hours=args.max_age_hours,
        )

        print(
            "MODE :",
            "EXECUTE" if args.execute else "DRY-RUN"
        )

        result = publisher.publish(
            execute=args.execute,
            allow_removed=args.allow_removed,
        )

        print(json.dumps(
            result,
            indent=2
        ))

        if result.get("blocked_reason"):

            print(
                "\nPublication bloquee :",
                result["blocked_reason"]
            )

            raise SystemExit(2)

except (AmazonError, RuntimeError) as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
