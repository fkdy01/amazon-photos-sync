import json

from pathlib import Path

from amazon_sync.inventory_comparator import (
    InventoryComparator,
)

from amazon_sync.download_manager import (
    execution_lock,
)

from amazon_sync.exceptions import AmazonError


ROOT = Path(__file__).resolve().parents[1]

try:

    with execution_lock(
        ROOT / "data/inventory.lock"
    ):

        comparator = InventoryComparator(
            ROOT / "data/amazon.db",
            ROOT / "data/amazon-staging.db",
        )

        result = comparator.compare()

        print("--- COMPARAISON INVENTAIRES ---")

        print(json.dumps(
            result,
            indent=2
        ))

        if not result["scan_completed"]:

            print(
                "\nStaging incomplet : "
                "disparitions non evaluables."
            )

        print("\nAucune base modifiee.")

except (AmazonError, RuntimeError) as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
