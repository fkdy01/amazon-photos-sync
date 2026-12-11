import csv
import json
import os
import sqlite3

from pathlib import Path
from collections import Counter
from contextlib import closing, ExitStack

from amazon_sync.download_manager import execution_lock


os.umask(0o077)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

config = json.loads(
    (ROOT / "config/local_scope.json").read_text()
)

MOUNT = Path(config["root"])
PHOTOS = MOUNT / "Photos totales"

EXTENSIONS = {
    e.lower() for e in config["photo_extensions"]
}


def uri(name):
    return (DATA / name).as_uri() + "?mode=ro"


def key(row):
    return row["md5"].lower(), row["size"]


def is_photo(name):
    return Path(name or "").suffix.lower() in EXTENSIONS


def plan():

    if not MOUNT.is_mount() or not PHOTOS.is_dir():
        raise RuntimeError("Disque ou repertoire absent")

    with closing(sqlite3.connect(
        uri("local.db"), uri=True
    )) as db:

        db.row_factory = sqlite3.Row

        for schema, filename in (
            ("amazon", "amazon.db"),
            ("heritage", "heritage.db"),
        ):
            db.execute(
                f"ATTACH DATABASE ? AS {schema}",
                (uri(filename),),
            )

        has_pilot = (DATA / "uploads-pilot.db").is_file()

        if has_pilot:
            db.execute(
                "ATTACH DATABASE ? AS pilot",
                (uri("uploads-pilot.db"),),
            )

        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")

        local = {}
        remote = {}
        history = {}
        pilot = {}

        local_other = set()
        remote_other = set()

        for row in db.execute("""
            SELECT * FROM main.assets ORDER BY path
        """):
            k = key(row)

            if (
                row["kind"] == "PHOTO"
                and is_photo(row["filename"])
                and Path(row["path"]).is_relative_to(PHOTOS)
            ):
                local.setdefault(k, row)
            else:
                local_other.add(k)

        for row in db.execute("""
            SELECT * FROM amazon.assets
            ORDER BY amazon_id
        """):
            k = key(row)

            if (
                is_photo(row["filename"])
                and not (row["mime_type"] or "")
                    .lower().startswith("video/")
            ):
                remote.setdefault(k, row)
            else:
                remote_other.add(k)

        for row in db.execute("""
            SELECT c.*,
                EXISTS (
                    SELECT 1 FROM heritage.locations l
                    WHERE l.content_id=c.content_id
                      AND l.backend='LOCAL'
                ) AS known_local,
                EXISTS (
                    SELECT 1 FROM heritage.locations l
                    WHERE l.content_id=c.content_id
                      AND l.backend='AMAZON'
                ) AS known_amazon,
                EXISTS (
                    SELECT 1
                    FROM heritage.deletion_requests d
                    WHERE d.content_id=c.content_id
                      AND d.status NOT IN (
                        'REJECTED', 'CANCELLED', 'DONE'
                      )
                ) AS pending_deletion
            FROM heritage.contents c
        """):
            history[key(row)] = row

        if has_pilot:
            for row in db.execute("""
                SELECT * FROM pilot.uploads
            """):
                pilot[key(row)] = row

        keys = (
            set(local)
            | set(remote)
            | {
                k for k, row in history.items()
                if is_photo(row["reference_filename"])
                and k not in local_other
                and k not in remote_other
            }
        )

        counts = Counter()
        volumes = Counter()

        output = DATA / "sync-plan.csv"

        with output.open(
            "w", newline="", encoding="utf-8"
        ) as f:

            writer = csv.writer(f, delimiter=";")

            writer.writerow([
                "action", "md5", "size",
                "filename", "capture_date",
                "local_path", "amazon_id",
            ])

            for k in sorted(keys):

                l = local.get(k)
                r = remote.get(k)
                h = history.get(k)
                p = pilot.get(k)

                if h and (
                    h["desired_state"] == "DELETE"
                    or h["pending_deletion"]
                ):
                    action = "REVIEW_DELETION"

                elif l and r:
                    action = "COMMON"

                elif p and p["status"] in (
                    "DONE", "ALREADY_PRESENT"
                ):
                    action = "REINDEX_UPLOAD_PILOT"

                elif p:
                    action = "REVIEW_UPLOAD_PILOT"

                elif (
                    k in local_other
                    or k in remote_other
                ):
                    action = "REVIEW_FORMAT"

                elif not l and not r:
                    action = "REVIEW_MISSING_BOTH"

                elif l:
                    action = (
                        "REVIEW_MISSING_AMAZON"
                        if h and h["known_amazon"]
                        else "UPLOAD"
                    )

                else:
                    action = (
                        "REVIEW_MISSING_LOCAL"
                        if h and h["known_local"]
                        else "DOWNLOAD"
                    )

                counts[action] += 1
                volumes[action] += k[1]

                if action == "COMMON":
                    continue

                source = l or r

                name = (
                    source["filename"] if source
                    else h["reference_filename"]
                )

                captured = (
                    source["capture_date"] if source
                    else h["capture_date"]
                )

                writer.writerow([
                    action,
                    k[0],
                    k[1],
                    name,
                    captured,
                    l["path"] if l else "",
                    r["amazon_id"] if r else (
                        p["amazon_id"] if p else ""
                    ),
                ])

        print("=== PLAN DE SYNCHRONISATION ===")
        print("Photos uniques Ubuntu :", len(local))
        print("Photos uniques Amazon :", len(remote))
        print()

        for action in sorted(counts):
            print(
                f"{action:28}"
                f"{counts[action]:8} photos"
                f"{volumes[action] / 1e9:12.3f} Go"
            )

        print()
        print("Total patrimoine :", len(keys))
        print("Plan :", output)
        print("SIMULATION : aucun transfert")
        print("Aucune base modifiee")
        print("Aucune photo supprimee")


with ExitStack() as stack:
    for name in (
        "inventory.lock", "local.lock", "heritage.lock"
    ):
        stack.enter_context(execution_lock(DATA / name))

    plan()
