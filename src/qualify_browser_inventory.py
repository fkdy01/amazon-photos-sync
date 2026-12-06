import json
import os
import sqlite3

from pathlib import Path
from contextlib import ExitStack, closing

from amazon_sync.browser_client import BrowserAmazonClient
from amazon_sync.account_identity import load_anchor
from amazon_sync.qualification_history import qualification_attempt

from amazon_sync.inventory_qualification import (
    qualify,
    save_evidence,
)

from amazon_sync.download_manager import execution_lock
from amazon_sync.staging_validator import validate_checkpoint
from amazon_sync.exceptions import AmazonError, ProtocolError


os.umask(0o077)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

REFERENCE = DATA / "amazon.db"
STAGING = DATA / "amazon-staging-browser.db"
EVIDENCE = DATA / "validation-evidence"
ANCHOR = DATA / "account-identity.json"
HISTORY = DATA / "qualification-attempts.db"


def open_read_only(stack, path):

    db = stack.enter_context(
        closing(sqlite3.connect(
            path.as_uri() + "?mode=ro",
            uri=True,
        ))
    )

    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")

    integrity = db.execute(
        "PRAGMA integrity_check"
    ).fetchall()

    if integrity != [("ok",)]:

        raise ProtocolError(
            f"SQLite integrity failure: {path.name}"
        )

    return db


def main():

    with execution_lock(DATA / "inventory.lock"):

        with qualification_attempt(HISTORY) as attempt:

            with ExitStack() as stack:

                reference = open_read_only(
                    stack, REFERENCE
                )

                staging = open_read_only(
                    stack, STAGING
                )

                checkpoint = validate_checkpoint(
                    staging
                )

                if checkpoint["status"] != "COMPLETE":

                    raise ProtocolError(
                        "Complete staging required"
                    )

                print("=== PREFLIGHT ===")

                print(json.dumps(
                    checkpoint,
                    indent=2
                ))

                anchor = load_anchor(ANCHOR)

                print("Identity anchor loaded : OK")

                print("\n=== QUALIFICATION ===")

                with BrowserAmazonClient() as client:

                    evidence = qualify(
                        client,
                        reference,
                        staging,
                        delay=1,
                        expected_account=anchor[
                            "account_fingerprint"
                        ],
                    )

                evidence["attempt_id"] = attempt.attempt_id

                path = save_evidence(
                    EVIDENCE,
                    evidence,
                )

                print("\n=== PREUVE PERSISTANTE ===")

                print(json.dumps(
                    evidence,
                    indent=2
                ))

                attempt.complete(evidence)

                print("\nEvidence :", path)

    print("\nINVENTORY_QUALIFICATION_OK")
    print("Aucune publication effectuee")
    print("Aucune photo modifiee")


if __name__ == "__main__":

    try:

        main()

    except (
        AmazonError,
        sqlite3.Error,
        OSError,
        RuntimeError,
    ) as exc:

        raise SystemExit(
            f"{type(exc).__name__}: {exc}"
        )
