import json
import sqlite3

from pathlib import Path
from contextlib import closing

from amazon_sync.browser_client import BrowserAmazonClient
from amazon_sync.remote_revalidator import RemoteRevalidator
from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import AmazonError


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

STAGING = DATA / "amazon-staging-browser.db"

try:

    with execution_lock(DATA / "inventory.lock"):

        with closing(sqlite3.connect(
            STAGING.as_uri() + "?mode=ro",
            uri=True,
        )) as db:

            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")

            with BrowserAmazonClient() as client:

                validator = RemoteRevalidator(
                    client,
                    db,
                    delay=1,
                )

                result = validator.validate(
                    order_independent=True
                )

                print(
                    "\n=== REVALIDATION GLOBALE ==="
                )

                print(json.dumps(
                    result,
                    indent=2
                ))

    print("\nGLOBAL_REVALIDATION_OK")
    print("Aucune base modifiee")

except (
    AmazonError,
    sqlite3.Error,
    RuntimeError,
) as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
