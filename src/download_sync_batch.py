import argparse
import csv
import re
from collections import Counter
from datetime import date
from pathlib import Path

from amazon_sync.browser_download import BrowserDownloadClient
from amazon_sync.client import AmazonClient
from amazon_sync.account_identity import load_anchor
from amazon_sync.inventory_qualification import (
    read_identity, fingerprint, require
)
from amazon_sync.download_manager import execution_lock

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DEST = DATA / "download-pilot"

parser = argparse.ArgumentParser()
parser.add_argument("--execute", action="store_true")
parser.add_argument("--limit", type=int, default=20)
args = parser.parse_args()

require(1 <= args.limit <= 100, "Invalid limit")


def valid_date(year, month, day):
    try:
        value = date(int(year), int(month), int(day))
        if 1900 <= value.year and value <= date.today():
            return value
    except ValueError:
        pass
    return None


def classify_date(row):

    captured = row["capture_date"] or ""

    match = re.match(
        r"(\d{4})[-:](\d{2})[-:](\d{2})", captured
    )

    if match:
        value = valid_date(*match.groups())
        if value:
            return value.strftime("%Y-%m"), "AMAZON"

    match = re.search(
        r"(?<!\d)(19\d{2}|20\d{2})[-_]?(\d{2})[-_]?(\d{2})",
        row["filename"],
    )

    if match:
        value = valid_date(*match.groups())
        if value:
            return value.strftime("%Y-%m"), "FILENAME"

    return "Date inconnue", "UNKNOWN"


def destination_for(row):

    name = row["filename"]

    require(
        name not in ("", ".", "..")
        and Path(name).name == name
        and "\\" not in name
        and "\x00" not in name,
        "Invalid filename",
    )

    month, source = classify_date(row)
    folder = DEST / month
    destination = folder / name
    size = int(row["size"])

    n = 0

    while destination.exists() or destination.is_symlink():

        if not destination.is_symlink() and \
                AmazonClient.verify_file(
                    destination, size, row["md5"]
                ):
            break

        n += 1
        destination = folder / (
            f"{Path(name).stem}_{n:02d}{Path(name).suffix}"
        )

    require(
        destination.resolve().is_relative_to(DEST.resolve()),
        "Invalid destination",
    )

    return destination, source


with (DATA / "sync-plan.csv").open(
    encoding="utf-8", newline=""
) as f:

    candidates = [
        row for row in csv.DictReader(f, delimiter=";")
        if row["action"] == "DOWNLOAD"
        and 0 < int(row["size"]) <= 20_000_000
    ]

# Selection representative des formats et sources de dates.

groups = {}

for row in candidates:
    ext = Path(row["filename"]).suffix.lower()
    _, source = classify_date(row)
    groups.setdefault((ext, source), row)

selected = list(groups.values())[:args.limit]

for row in candidates:
    if len(selected) >= args.limit:
        break
    if row not in selected:
        selected.append(row)

require(bool(selected), "No candidate")

print("=== LOT DE TELECHARGEMENT ===")

for row in selected:

    destination, source = destination_for(row)

    print(
        source,
        destination.relative_to(DEST),
        row["size"], "octets",
    )

print("Photos selectionnees :", len(selected))
print("Volume :", round(
    sum(int(r["size"]) for r in selected) / 1e6, 2
), "Mo")

if not args.execute:
    print("DRY-RUN : aucun transfert")
    raise SystemExit(0)

anchor = load_anchor(DATA / "account-identity.json")
stats = Counter()

with execution_lock(DATA / "download.lock"):

    with BrowserDownloadClient() as client:

        identity = read_identity(client)

        require(
            fingerprint(identity)
            == anchor["account_fingerprint"],
            "Account mismatch",
        )

        for index, row in enumerate(selected, 1):

            aid = row["amazon_id"]
            size = int(row["size"])
            md5 = row["md5"]

            item = client.get_node(aid)
            cp = item.get("contentProperties") or {}

            require(
                item.get("id") == aid
                and item.get("ownerId") == identity[1]
                and item.get("name") == row["filename"]
                and cp.get("size") == size
                and str(cp.get("md5", "")).lower() == md5,
                "Remote metadata changed",
            )

            if not (cp.get("contentType") or "").startswith("image/"):
                stats["review_format"] += 1
                print("FORMAT A VERIFIER :", row["filename"])
                continue

            destination, source = destination_for(row)

            result = client.download(
                aid, destination, metadata=item
            )

            require(
                AmazonClient.verify_file(
                    destination, size, md5
                ),
                "Integrity failure",
            )

            stats[result["status"]] += 1

            print(
                f"[{index}/{len(selected)}]",
                result["status"],
                destination.relative_to(DEST),
                flush=True,
            )

print("=== BILAN ===")
print(dict(stats))
print("DOWNLOAD_BATCH_OK")
