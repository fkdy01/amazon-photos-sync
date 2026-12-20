import argparse
import csv
import json
import tempfile

from pathlib import Path
from contextlib import ExitStack
from collections import Counter

from amazon_sync.browser_download import BrowserDownloadClient
from amazon_sync.download_flow import (
    check_mount,
    check_photo_name,
    check_remote_item,
    classify,
    load_md5_cache,
    publish_photo,
    scan_photos,
)
from amazon_sync.account_identity import load_anchor
from amazon_sync.inventory_qualification import (
    read_identity, fingerprint, require
)
from amazon_sync.download_manager import execution_lock


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

config = json.loads(
    (ROOT / "config/local_scope.json").read_text()
)

MOUNT = Path(config["root"])
PHOTOS = MOUNT / "Photos totales"
EXT = set(config["photo_extensions"])

parser = argparse.ArgumentParser()
parser.add_argument("--limit", type=int, default=100)
parser.add_argument("--execute", action="store_true")
args = parser.parse_args()

require(args.limit > 0, "Invalid limit")


def scan_local():

    check_mount(MOUNT, PHOTOS)

    cache = load_md5_cache(DATA)
    contents, paths, stats = scan_photos(
        MOUNT, PHOTOS, EXT, cache
    )

    require(bool(contents), "Empty local inventory")

    require(
        not (set(cache) - paths),
        "Previously known local files missing",
    )

    print("Inventaire physique :", len(paths))
    print("Contenus uniques :", len(contents))
    print("MD5 :", dict(stats))

    return contents


def run():

    contents = scan_local()

    with (DATA / "sync-plan.csv").open(
        encoding="utf-8", newline=""
    ) as f:

        selected = []
        seen = set(contents)

        for row in csv.DictReader(f, delimiter=";"):

            if row["action"] != "DOWNLOAD":
                continue

            name = row["filename"]

            if Path(name).suffix.lower() not in EXT:
                continue

            key = (row["md5"].lower(), int(row["size"]))

            if key in seen:
                continue

            seen.add(key)
            selected.append(row)

            if len(selected) >= args.limit:
                break

    print("Photos selectionnees :", len(selected))
    print("Volume :", round(
        sum(int(r["size"]) for r in selected) / 1e6, 2
    ), "Mo")

    if not args.execute:

        for row in selected[:10]:
            print(row["filename"], row["capture_date"])

        print("DRY-RUN : aucun transfert")
        return

    if not selected:
        print("Aucun téléchargement nécessaire")
        return

    anchor = load_anchor(DATA / "account-identity.json")
    stats = Counter()

    with BrowserDownloadClient(headless=False) as client:

        identity = read_identity(client)

        require(
            fingerprint(identity)
            == anchor["account_fingerprint"],
            "Account mismatch",
        )

        for index, row in enumerate(selected, 1):

            check_mount(MOUNT, PHOTOS)

            aid = row["amazon_id"]
            name = row["filename"]
            size = int(row["size"])
            md5 = row["md5"].lower()

            check_photo_name(name)

            item = client.get_node(aid)

            require(
                check_remote_item(
                    item, aid, identity[1], name, size, md5
                ),
                "Remote metadata changed",
            )

            cp = item.get("contentProperties") or {}

            if not (cp.get("contentType") or "").startswith("image/"):

                stats["review_format"] += 1
                print("FORMAT A VERIFIER :", name)
                continue

            with tempfile.TemporaryDirectory(
                prefix=".amazon-sync-",
                dir=MOUNT,
            ) as tmp:

                source = Path(tmp) / name

                client.download(
                    aid, source, metadata=item
                )

                month, date_source = classify(
                    source, row["capture_date"]
                )

                destination, status = publish_photo(
                    source, month, size, md5, PHOTOS, MOUNT
                )

            stats[status] += 1
            stats[date_source] += 1

            print(
                f"[{index}/{len(selected)}]",
                status, date_source,
                destination.relative_to(PHOTOS),
                flush=True,
            )

    print("=== BILAN ===")
    print(dict(stats))
    print("DOWNLOAD_BATCH_OK")


with ExitStack() as stack:

    for name in (
        "inventory.lock",
        "local.lock",
        "download.lock",
    ):
        stack.enter_context(execution_lock(DATA / name))

    run()
