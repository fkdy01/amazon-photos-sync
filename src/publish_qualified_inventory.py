import argparse
import json
import os
import sqlite3

from pathlib import Path

from amazon_sync.qualified_publisher import (
    QualifiedInventoryPublisher,
)
from amazon_sync.exceptions import AmazonError


os.umask(0o077)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

parser = argparse.ArgumentParser()

parser.add_argument(
    "--evidence",
    type=Path,
    required=True,
)

parser.add_argument(
    "--execute",
    action="store_true",
)

args = parser.parse_args()

try:

    evidence = json.loads(
        args.evidence.read_text()
    )

    publisher = QualifiedInventoryPublisher(
        DATA / "amazon.db",
        DATA / "amazon-staging-browser.db",
        DATA / "backups",
    )

    result = publisher.publish(
        evidence=evidence,
        anchor_path=DATA / "account-identity.json",
        history_path=DATA / "qualification-attempts.db",
        execute=args.execute,
    )

    print("MODE :", "EXECUTE" if args.execute else "DRY-RUN")

    print(json.dumps(result, indent=2))

except (
    AmazonError,
    sqlite3.Error,
    OSError,
    RuntimeError,
    ValueError,
) as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
