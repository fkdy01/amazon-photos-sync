"""Collect, qualify and optionally publish a fresh Amazon inventory."""

import argparse
import json
import os
import sqlite3
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync.account_identity import load_anchor
from amazon_sync.browser_client import BrowserAmazonClient
from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import ProtocolError
from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.inventory_qualification import (
    IdentityBoundClient, fingerprint, qualify, read_identity, require, save_evidence,
)
from amazon_sync.qualification_history import qualification_attempt
from amazon_sync.qualified_publisher import QualifiedInventoryPublisher


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


def refresh(staging, headed=False, execute=False, *, on_event=None,
            page_size=200):

    def emit(phase, status, **counters):
        if on_event is not None:
            on_event({"phase": phase, "status": status, **counters})

    def progress(phase, processed, total):
        emit(phase, "progress", processed=processed, total=total)

    os.umask(0o077)
    anchor_path = DATA / "account-identity.json"
    history_path = DATA / "qualification-attempts.db"
    reference = DATA / "amazon.db"
    anchor = load_anchor(anchor_path)
    staging = Path(staging).resolve()
    require(staging.parent == DATA and staging.name.startswith("amazon-refresh-")
            and staging.suffix == ".db",
            "Staging must be a separate database in data/")
    print("Staging :", staging, flush=True)

    with execution_lock(DATA / "inventory.lock"):
        with qualification_attempt(history_path) as attempt:
            emit("collection", "started")
            with BrowserAmazonClient(headless=not headed) as client:
                identity = read_identity(client)
                require(fingerprint(identity) == anchor["account_fingerprint"],
                        "Account mismatch")
                with FullInventoryManager(
                    IdentityBoundClient(client, identity), staging,
                    page_size=page_size, delay=1,
                ) as manager:
                    result = manager.run(
                        on_progress=lambda processed, total:
                            progress("collection", processed, total)
                    )
                    require(result["completed"] == 1, "Incomplete collection")
                    print("COLLECTION_OK", result["expected_count"], flush=True)
                    emit("collection", "ok",
                         observed=result["expected_count"])

                emit("qualification", "started")
                with ExitStack() as stack:
                    connections = []
                    for path in (reference, staging):
                        db = stack.enter_context(closing(sqlite3.connect(
                            path.as_uri() + "?mode=ro", uri=True,
                        )))
                        db.execute("PRAGMA query_only=ON")
                        db.execute("BEGIN")
                        connections.append(db)
                    evidence = qualify(
                        client, *connections, delay=1,
                        expected_account=anchor["account_fingerprint"],
                        on_progress=lambda processed, total:
                            progress("qualification", processed, total),
                    )
                evidence["attempt_id"] = attempt.attempt_id
                evidence_path = save_evidence(DATA / "validation-evidence", evidence)
                attempt.complete(evidence)
                print("Qualification :", evidence_path, flush=True)

        emit("qualification", "ok",
             reference=evidence["reference_assets"],
             observed=evidence["staging_assets"],
             qualified_at=evidence["finished_at"])

    emit("publication", "started")
    publisher = QualifiedInventoryPublisher(reference, staging, DATA / "backups")
    report = publisher.publish(
        evidence=evidence, anchor_path=anchor_path,
        history_path=history_path, execute=execute,
    )
    print(json.dumps(report, indent=2), flush=True)
    print("REMOTE_REFRESH_OK" if execute else "REMOTE_REFRESH_DRY_RUN_OK", flush=True)
    emit("publication", "ok",
         added=report["added"],
         removed=report["removed"],
         published=report["published"],
         published_at=report.get("published_at"))
    return {"evidence": evidence, "report": report}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    parser.add_argument("--staging", type=Path, default=DATA / f"amazon-refresh-{stamp}.db")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--execute", action="store_true", help="Publish qualified inventory locally (NO_CHANGE included)")
    args = parser.parse_args()
    try:
        refresh(args.staging, args.headed, args.execute)
    except Exception as exc:
        # Browser errors can contain request headers; never print their chain.
        print("REMOTE_REFRESH_FAILED", type(exc).__name__, flush=True)
        if isinstance(exc, ProtocolError):
            print(str(exc), flush=True)
        raise SystemExit(2) from None
