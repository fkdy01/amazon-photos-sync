import json
import sqlite3

from pathlib import Path
from collections import Counter
from contextlib import closing

from amazon_sync.browser_client import BrowserAmazonClient
from amazon_sync.inventory_comparator import InventoryComparator
from amazon_sync.download_manager import execution_lock


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

REFERENCE = DATA / "amazon.db"
STAGING = DATA / "amazon-staging-browser.db"


def inspect_owners(path):

    owners = Counter()

    missing_owner = 0
    invalid_json = 0
    mismatched_id = 0
    assets = 0

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
    )) as db:

        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")

        for aid, raw in db.execute("""
            SELECT amazon_id, raw_json
            FROM assets
        """):

            assets += 1

            try:
                item = json.loads(raw)

                if not isinstance(item, dict):
                    raise ValueError("Invalid metadata")

            except (TypeError, ValueError):

                invalid_json += 1
                continue

            if item.get("id") != aid:
                mismatched_id += 1

            owner = item.get("ownerId")

            if not isinstance(owner, str) or not owner:
                missing_owner += 1
            else:
                owners[owner] += 1

    report = {
        "assets": assets,
        "distinct_owners": len(owners),
        "owner_distribution": sorted(
            owners.values(), reverse=True
        ),
        "missing_owner": missing_owner,
        "invalid_json": invalid_json,
        "mismatched_id": mismatched_id,
    }

    return report, owners


with execution_lock(DATA / "inventory.lock"):

    print("=== COMPARAISON DES INVENTAIRES ===")

    comparator = InventoryComparator(
        REFERENCE,
        STAGING,
    )

    print(json.dumps(
        comparator.compare(),
        indent=2
    ))

    print("\n=== IDENTITE HISTORIQUE ===")

    reference, reference_owners = inspect_owners(
        REFERENCE
    )

    print(json.dumps(reference, indent=2))

    print("\n=== IDENTITE STAGING ===")

    staging, staging_owners = inspect_owners(
        STAGING
    )

    print(json.dumps(staging, indent=2))

    print("\n=== IDENTITE SESSION AMAZON ===")

    with BrowserAmazonClient() as client:

        client.authenticate()

        result = client._get(
            "/nodes",
            {"filters": "isRoot:true"},
        )

        root = result["data"][0]

        root_owner = root.get("ownerId")

        owner_present = (
            isinstance(root_owner, str)
            and bool(root_owner)
        )

        report = {
            "root_id_matches_session": (
                root.get("id") == client.root_id
            ),
            "root_owner_available": owner_present,
            "root_owner_in_reference": (
                root_owner in reference_owners
                if owner_present else None
            ),
            "root_owner_in_staging": (
                root_owner in staging_owners
                if owner_present else None
            ),
            "same_owner_set": (
                set(reference_owners)
                == set(staging_owners)
            ),
            "new_owners": len(
                set(staging_owners)
                - set(reference_owners)
            ),
            "missing_owners": len(
                set(reference_owners)
                - set(staging_owners)
            ),
        }

        print(json.dumps(report, indent=2))

print("\nIDENTITY_DIAGNOSTIC_COMPLETE")
print("Aucune base modifiee")
