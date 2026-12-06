import argparse
import os
import sqlite3

from pathlib import Path
from contextlib import closing

from amazon_sync.account_identity import enroll_anchor
from amazon_sync.browser_client import BrowserAmazonClient
from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import AmazonError, ProtocolError


os.umask(0o077)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

parser = argparse.ArgumentParser()

parser.add_argument(
    "--expected-account",
    required=True,
)

args = parser.parse_args()

try:

    with execution_lock(DATA / "inventory.lock"):

        with closing(sqlite3.connect(
            (DATA / "amazon.db").as_uri() + "?mode=ro",
            uri=True,
        )) as db:

            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")

            if db.execute(
                "PRAGMA integrity_check"
            ).fetchall() != [("ok",)]:

                raise ProtocolError(
                    "Reference integrity failure"
                )

            with BrowserAmazonClient() as client:

                enroll_anchor(
                    DATA / "account-identity.json",
                    client,
                    db,
                    args.expected_account,
                )

    print("ACCOUNT_IDENTITY_PINNED")
    print("Reference owner : OK")
    print("Expected account : OK")
    print("Aucune base modifiee")

except (
    AmazonError,
    sqlite3.Error,
    OSError,
    RuntimeError,
) as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
