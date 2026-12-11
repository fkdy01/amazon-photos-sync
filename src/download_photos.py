import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import tempfile

from datetime import date, datetime, timezone
from pathlib import Path
from contextlib import closing, ExitStack
from collections import Counter

from amazon_sync.browser_download import BrowserDownloadClient
from amazon_sync.client import AmazonClient
from amazon_sync.local_inventory import fingerprint as file_fp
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


def check_mount():
    require(MOUNT.is_mount(), "Seagate absent")
    require(
        PHOTOS.is_dir() and not PHOTOS.is_symlink(),
        "Photos totales absent or invalid",
    )


def scan_local():

    check_mount()

    with closing(sqlite3.connect(
        (DATA / "local.db").as_uri() + "?mode=ro",
        uri=True,
    )) as db:

        cache = {
            r[0]: (tuple(r[1:6]), r[6])
            for r in db.execute("""
                SELECT path, size, mtime_ns, ctime_ns,
                       device, inode, md5
                FROM assets
                WHERE kind='PHOTO'
            """)
        }

    contents = set()
    paths = set()
    stats = Counter()

    def onerror(exc):
        raise exc

    for directory, dirs, files in os.walk(
        PHOTOS, onerror=onerror
    ):

        for d in dirs:
            require(
                not (Path(directory) / d).is_symlink(),
                "Directory symlink refused",
            )

        for name in files:

            path = Path(directory) / name

            if path.suffix.lower() not in EXT:
                continue

            info = path.lstat()

            require(
                stat.S_ISREG(info.st_mode),
                "Non regular photo",
            )

            current = file_fp(info)
            cached = cache.get(str(path))

            if cached and cached[0] == current:
                md5 = cached[1]
                stats["cached"] += 1
            else:
                with path.open("rb") as f:
                    md5 = hashlib.file_digest(f, "md5").hexdigest()

                require(
                    file_fp(path.stat()) == current,
                    "Local photo changed during scan",
                )

                stats["hashed"] += 1

            contents.add((md5.lower(), info.st_size))
            paths.add(str(path))

    require(bool(contents), "Empty local inventory")

    require(
        not (set(cache) - paths),
        "Previously known local files missing",
    )

    print("Inventaire physique :", len(paths))
    print("Contenus uniques :", len(contents))
    print("MD5 :", dict(stats))

    return contents


def parse_date(value):

    match = re.match(
        r"(\d{4})[-:](\d{2})[-:](\d{2})",
        value or "",
    )

    if match:
        try:
            d = date(*map(int, match.groups()))
            if 1900 <= d.year and d <= date.today():
                return d
        except ValueError:
            pass

    return None


def classify(path, captured):

    result = subprocess.run(
        [
            "exiftool", "-j",
            "-DateTimeOriginal",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    metadata = json.loads(result.stdout)[0]

    d = parse_date(metadata.get("DateTimeOriginal"))

    if d:
        return d.strftime("%Y-%m"), "EXIF"

    d = parse_date(captured)

    if d:
        return d.strftime("%Y-%m"), "AMAZON"

    match = re.search(
        r"(?<!\d)(19\d{2}|20\d{2})[-_]?(\d{2})[-_]?(\d{2})",
        path.name,
    )

    if match:
        d = parse_date("-".join(match.groups()))

        if d:
            return d.strftime("%Y-%m"), "FILENAME"

    if re.fullmatch(r"\d{13}", path.stem):

        d = datetime.fromtimestamp(
            int(path.stem) / 1000,
            tz=timezone.utc,
        ).date()

        if 2000 <= d.year and d <= date.today():
            return d.strftime("%Y-%m"), "TIMESTAMP"

    return "Date inconnue", "UNKNOWN"


def publish_photo(source, month, size, md5):

    check_mount()

    folder = PHOTOS / month

    require(
        not folder.is_symlink(),
        "Invalid destination directory",
    )

    folder.mkdir(exist_ok=True)

    destination = folder / source.name
    n = 0

    while destination.exists() or destination.is_symlink():

        if not destination.is_symlink() and \
                AmazonClient.verify_file(destination, size, md5):
            return destination, "already_present"

        n += 1

        destination = folder / (
            f"{source.stem}_{n:02d}{source.suffix}"
        )

    # Publication sans ecrasement, sur le meme disque.
    os.link(source, destination)

    require(
        AmazonClient.verify_file(destination, size, md5),
        "Final integrity failure",
    )

    return destination, "downloaded"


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

            check_mount()

            aid = row["amazon_id"]
            name = row["filename"]
            size = int(row["size"])
            md5 = row["md5"].lower()

            require(
                Path(name).name == name
                and not re.search(r'[<>:"/\\|?*\x00]', name),
                "Invalid filename",
            )

            item = client.get_node(aid)
            cp = item.get("contentProperties") or {}

            require(
                item.get("id") == aid
                and item.get("ownerId") == identity[1]
                and item.get("name") == name
                and cp.get("size") == size
                and cp.get("md5", "").lower() == md5,
                "Remote metadata changed",
            )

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
                    source, month, size, md5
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
