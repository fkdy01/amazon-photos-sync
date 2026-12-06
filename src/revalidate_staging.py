import json
import sqlite3

from pathlib import Path
from contextlib import closing

from amazon_sync.client import AmazonClient
from amazon_sync.remote_revalidator import (
    RemoteRevalidator,
)
from amazon_sync.download_manager import (
    execution_lock,
)
from amazon_sync.exceptions import AmazonError


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

try:

    with execution_lock(DATA / "inventory.lock"):

        path = DATA / "amazon-staging.db"

        with closing(sqlite3.connect(
            path.as_uri() + "?mode=ro",
            uri=True,
        )) as db:

            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")

            with AmazonClient() as client:

                validator = RemoteRevalidator(
                    client, db
                )

                result = validator.validate()

                print(
                    "\n=== REVALIDATION DISTANTE ==="
                )

                print(json.dumps(
                    result,
                    indent=2
                ))

except (
    AmazonError,
    sqlite3.Error,
    RuntimeError,
) as exc:

    raise SystemExit(
        f"Revalidation refusee : {exc}"
    )
