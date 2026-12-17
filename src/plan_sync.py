import json
import os
import sqlite3

from pathlib import Path
from contextlib import closing, ExitStack

from amazon_sync.download_manager import execution_lock
from amazon_sync.plan_generator import build_plan, render_csv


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

        result = build_plan(
            local,
            remote,
            history,
            local_other,
            remote_other,
            pilot_uploads=pilot,
            is_photo=is_photo,
            # Comportement historique preserve a l'identique.
            review_invalid_content=False,
        )

        counts = result["counts"]
        volumes = result["volumes"]

        output = DATA / "sync-plan.csv"

        with output.open(
            "w", newline="", encoding="utf-8"
        ) as f:
            f.write(render_csv(result["entries"]))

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
        print("Total patrimoine :", result["total"])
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
