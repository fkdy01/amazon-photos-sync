import argparse
import sqlite3

from datetime import date
from pathlib import Path
from contextlib import closing

from amazon_sync.browser_download import BrowserDownloadClient
from amazon_sync.account_identity import load_anchor
from amazon_sync.inventory_qualification import (
    read_identity, fingerprint, require
)
from amazon_sync.client import AmazonClient


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DEST = DATA / "download-pilot"

parser = argparse.ArgumentParser()
parser.add_argument("--execute", action="store_true")
args = parser.parse_args()

with closing(sqlite3.connect(
    (DATA / "amazon.db").as_uri() + "?mode=ro",
    uri=True,
)) as db:

    db.execute(
        "ATTACH DATABASE ? AS local",
        ((DATA / "local.db").as_uri() + "?mode=ro",)
    )

    db.execute("PRAGMA query_only=ON")

    rows = db.execute("""
        SELECT amazon_id, filename, md5,
               size, capture_date
        FROM main.assets a
        WHERE mime_type = 'image/jpeg'
          AND size BETWEEN 100000 AND 5000000
          AND capture_date IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM local.assets l
              WHERE l.md5 = a.md5
                AND l.size = a.size
          )
        ORDER BY amazon_id
        LIMIT 100
    """).fetchall()

selected = []
seen = set()

for aid, name, md5, size, captured in rows:

    if not name or Path(name).name != name or "\\" in name:
        continue

    if Path(name).suffix.lower() not in (".jpg", ".jpeg", ".jpe"):
        continue

    try:
        captured = date.fromisoformat(captured[:10])
    except (ValueError, TypeError):
        continue

    if not 1900 <= captured.year <= date.today().year:
        continue

    key = (md5, size)

    if key in seen:
        continue

    seen.add(key)

    folder = DEST / captured.strftime("%Y-%m")
    destination = folder / name

    n = 0

    while destination.exists():

        if AmazonClient.verify_file(destination, size, md5):
            break

        n += 1
        destination = folder / (
            f"{Path(name).stem}_{n:02d}{Path(name).suffix}"
        )

    selected.append((aid, md5, size, destination))

    if len(selected) == 3:
        break

require(len(selected) == 3, "Three photos required")

print("=== PLAN DE TELECHARGEMENT ===")

for aid, md5, size, destination in selected:
    print(destination.relative_to(DEST), size, "octets")

if not args.execute:
    print("DRY-RUN : aucun transfert")
    raise SystemExit(0)

anchor = load_anchor(DATA / "account-identity.json")

with BrowserDownloadClient() as client:

    identity = read_identity(client)

    require(
        fingerprint(identity) == anchor["account_fingerprint"],
        "Account mismatch",
    )

    for aid, md5, size, destination in selected:

        item = client.get_node(aid)
        cp = item.get("contentProperties") or {}

        require(
            item.get("ownerId") == identity[1]
            and cp.get("size") == size
            and cp.get("md5", "").lower() == md5
            and cp.get("contentType") == "image/jpeg",
            "Remote metadata changed",
        )

        result = client.download(
            aid, destination, metadata=item
        )

        require(
            AmazonClient.verify_file(destination, size, md5),
            "Integrity failure",
        )

        print(result["status"], destination.relative_to(DEST))

print("DOWNLOAD_PILOT_OK")
