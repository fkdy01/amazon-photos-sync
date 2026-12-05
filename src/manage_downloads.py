import argparse
import re
import sqlite3

from pathlib import Path

from amazon_sync.client import AmazonClient
from amazon_sync.transfers import TransferStore
from amazon_sync.download_manager import DownloadManager
from amazon_sync.exceptions import AmazonError


ROOT = Path(__file__).resolve().parents[1]

DATA = ROOT / "data"

INVENTORY = DATA / "amazon.db"
TRANSFERS = DATA / "transfers.db"

INCOMING = DATA / "incoming-test"

parser = argparse.ArgumentParser()

parser.add_argument(
    "command",
    choices=["prepare", "status", "run", "errors"]
)

parser.add_argument(
    "--limit",
    type=int,
    default=10
)

parser.add_argument(
    "--execute",
    action="store_true"
)

args = parser.parse_args()

if not 1 <= args.limit <= 100:
    parser.error("Limite autorisee : 1 a 100")


def prepare(store):

    with sqlite3.connect(
        f"file:{INVENTORY}?mode=ro",
        uri=True
    ) as db:

        db.row_factory = sqlite3.Row

        rows = db.execute("""
            SELECT amazon_id, filename, md5, size
            FROM (
                SELECT *,
                    ROW_NUMBER() OVER (
                        PARTITION BY LOWER(md5)
                        ORDER BY amazon_id
                    ) AS rn
                FROM assets
                WHERE LENGTH(md5) = 32
                  AND size BETWEEN 100000 AND 5000000
                  AND mime_type = 'image/jpeg'
            )
            WHERE rn = 1
            ORDER BY amazon_id
            LIMIT ?
        """, (args.limit,)).fetchall()

    added = 0

    for asset in rows:

        md5 = asset["md5"].lower()

        if not re.fullmatch(r"[a-f0-9]{32}", md5):
            continue

        destination = INCOMING / (md5 + ".jpg")

        if store.enqueue(asset, destination):
            added += 1

    print("Fichiers selectionnes :", len(rows))
    print("Nouveaux transferts :", added)


def status(store):

    print("\n--- Etat des transferts ---")

    for row in store.stats():

        volume = row["bytes"] / 1e6

        print(
            f"{row['status']:12} "
            f"{row['count']:5} fichiers "
            f"{volume:10.2f} Mo"
        )


def errors(store):

    rows = store.db.execute("""
        SELECT filename, status,
               attempts, last_error
        FROM transfers
        WHERE status IN (
            'RETRY', 'FAILED', 'PAUSED_AUTH'
        )
        ORDER BY id
    """)

    for row in rows:
        print(dict(row))


try:

    with TransferStore(TRANSFERS) as store:

        if args.command == "prepare":
            prepare(store)

        elif args.command == "status":
            status(store)

        elif args.command == "errors":
            errors(store)

        elif args.command == "run":

            if not args.execute:

                print("DRY-RUN : aucun transfert")
                print(
                    "Transferts eligibles :",
                    len(store.ready()[:args.limit])
                )

            else:

                with AmazonClient() as client:

                    manager = DownloadManager(
                        client,
                        store,
                        DATA / "download.lock"
                    )

                    manager.run(args.limit)

        status(store)

except (AmazonError, RuntimeError) as exc:

    raise SystemExit(
        f"{type(exc).__name__}: {exc}"
    )
