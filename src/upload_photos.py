import argparse
import csv
import hashlib
import json
import os
import sqlite3
import tempfile
import time

from pathlib import Path
from contextlib import ExitStack, closing

from amazon_sync.browser_upload import BrowserUploadClient
from amazon_sync.upload_store import UploadStore
from amazon_sync.upload_manager import UploadManager
from amazon_sync.download_manager import execution_lock
from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.account_identity import load_anchor
from amazon_sync.inventory_qualification import (
    IdentityBoundClient, read_identity, fingerprint, require
)
from amazon_sync.client import AmazonClient
from amazon_sync.exceptions import TransientError
from refresh_heritage import validate_source

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

config = json.loads(
    (ROOT / "config/local_scope.json").read_text()
)

MOUNT = Path(config["root"])
PHOTOS = MOUNT / "Photos totales"

parser = argparse.ArgumentParser()
parser.add_argument("--batches", type=int, default=1)
parser.add_argument("--execute", action="store_true")
parser.add_argument("--include-review", action="store_true")
args = parser.parse_args()


class VerifiedClient(BrowserUploadClient):

    def get_node(self, aid):
        item = super().get_node(aid)
        require(
            item.get("ownerId") == self.owner,
            "Remote owner mismatch"
        )
        return item


def run():

    require(args.batches > 0, "Invalid batch count")
    require(MOUNT.is_mount(), "Seagate absent")

    plans = sorted(DATA.glob("upload-plans/*/manifest.json"))
    require(bool(plans), "No upload plan")

    manifest = json.loads(plans[-1].read_text())
    directory = plans[-1].parent

    plan_bytes = (DATA / "sync-plan.csv").read_bytes()

    require(
        hashlib.sha256(plan_bytes).hexdigest()
        == manifest["source_plan_sha256"],
        "Upload plan obsolete"
    )

    with (DATA / "sync-plan.csv").open() as f:
        allowed = {
            (r["md5"], int(r["size"]), r["local_path"])
            for r in csv.DictReader(f, delimiter=";")
            if r["action"] == "UPLOAD"
        }

    with (directory / "batches.csv").open() as f:
        rows = [
            r for r in csv.DictReader(f, delimiter=";")
            if 1 <= int(r["batch"]) <= args.batches
        ]

    if args.include_review:

        require(
            args.batches == manifest["batch_count"],
            "Review requires all original batches"
        )

        with (directory / "review.csv").open() as f:
            review = list(csv.DictReader(f, delimiter=";"))

        require(
            len(review) == manifest["review_photos"],
            "Review plan mismatch"
        )

        additional = []

        for row in review:

            extension = Path(row["filename"]).suffix.lower()
            size = int(row["size"])

            if (
                row["reason"] == "FORMAT_NOT_QUALIFIED"
                and extension in (".png", ".gif")
                and 0 < size <= 5_000_000
            ):
                additional.append(row)

            else:
                print(
                    "REVUE MANUELLE :",
                    row["filename"],
                    "taille =", size,
                    "motif =", row["reason"],
                    flush=True
                )

        # Traiter un PNG et un GIF en premier,
        # avant les autres fichiers de ces formats.

        first = []

        for extension in (".png", ".gif"):

            candidate = next(
                (r for r in additional
                 if Path(r["filename"]).suffix.lower()
                 == extension),
                None
            )

            if candidate is not None:
                additional.remove(candidate)
                first.append(candidate)

        rows.extend(first + additional)

        print(
            "Photos multiformat ajoutees :",
            len(first) + len(additional),
            flush=True
        )

    require(bool(rows), "Empty batch selection")

    keys = set()

    with closing(sqlite3.connect(
        (DATA / "heritage.db").as_uri() + "?mode=ro",
        uri=True
    )) as heritage:

        protected = set(heritage.execute("""
            SELECT lower(c.md5), c.size
            FROM contents c
            WHERE c.desired_state='DELETE'
               OR EXISTS (
                   SELECT 1 FROM deletion_requests d
                   WHERE d.content_id=c.content_id
                   AND d.status NOT IN (
                       'REJECTED','CANCELLED','DONE'
                   )
               )
        """))

    def check_photo(row):

        path = Path(row["local_path"])
        size = int(row["size"])
        md5 = row["md5"].lower()

        require(MOUNT.is_mount(), "Seagate absent")

        require(
            path.is_absolute()
            and path.resolve() == path
            and path.is_relative_to(PHOTOS)
            and path.suffix.lower() in (".jpg", ".jpeg", ".png", ".gif")
            and 0 < size <= 5_000_000
            and path.name == row["filename"]
            and (md5, size) not in protected
            and AmazonClient.verify_file(path, size, md5),
            "Local photo invalid or changed"
        )

        with path.open("rb") as handle:
            header = handle.read(8)

        if path.suffix.lower() == ".png":
            require(
                header == b"\x89PNG\r\n\x1a\n",
                "Invalid PNG signature"
            )

        if path.suffix.lower() == ".gif":
            require(
                header.startswith((b"GIF87a", b"GIF89a")),
                "Invalid GIF signature"
            )

        return path, md5, size

    for row in rows:

        path, md5, size = check_photo(row)

        require(
            (md5, size, str(path)) in allowed,
            "Photo absent from sync plan"
        )

        require((md5, size) not in keys, "Duplicate plan")
        keys.add((md5, size))

    print("Plan :", directory.name)
    print("Photos selectionnees :", len(rows))
    print("Volume Mo :", round(
        sum(int(r["size"]) for r in rows) / 1e6, 2
    ))

    if not args.execute:
        print("DRY-RUN OK : aucun upload")
        return

    with closing(sqlite3.connect(
        (DATA / "local.db").as_uri() + "?mode=ro",
        uri=True
    )) as db:
        validate_source(db, "LOCAL")

    anchor = load_anchor(DATA / "account-identity.json")

    with VerifiedClient(headless=False) as client:

        identity = read_identity(client)

        require(
            fingerprint(identity)
            == anchor["account_fingerprint"],
            "Account mismatch"
        )

        client.owner = identity[1]

        print("Collecte distante avant upload", flush=True)

        with tempfile.TemporaryDirectory(
            prefix="upload-check-", dir=DATA
        ) as tmp:

            with FullInventoryManager(
                IdentityBoundClient(client, identity),
                Path(tmp) / "remote.db",
                delay=1
            ) as inventory:

                state = inventory.run()

                require(
                    state["completed"] == 1,
                    "Incomplete remote inventory"
                )

                remote = {}
                remote_names = {
                    name.casefold()
                    for (name,) in inventory.db.execute(
                        "SELECT filename FROM assets"
                    )
                    if name
                }
                ids = set()
                remote_by_id = {}

                for aid, md5, size in inventory.db.execute("""
                    SELECT amazon_id, md5, size FROM assets
                """):
                    ids.add(aid)
                    remote[(md5.lower(), size)] = aid
                    remote_by_id[aid] = (md5.lower(), size)

        print("Inventaire distant :", len(ids))

        with closing(sqlite3.connect(
            (DATA / "amazon.db").as_uri() + "?mode=ro",
            uri=True
        )) as db:

            known_ids = {
                r[0] for r in db.execute(
                    "SELECT amazon_id FROM assets"
                )
            }

        require(
            known_ids <= ids,
            "Previously known remote objects missing"
        )

        def check_remote_inventory(after_upload=False):

            delays = (0, 1, 2, 4, 8, 15, 30)

            for delay in delays:

                if delay:
                    time.sleep(delay)

                current = client.search(offset=0, limit=20)

                observed = current["count"]
                expected = len(ids)

                unexpected = sum(
                    item.get("ownerId") != client.owner
                    or item.get("id") not in ids
                    for item in current["data"]
                )

                require(
                    unexpected == 0,
                    "Unexpected remote objects"
                )

                if observed == expected:

                    if after_upload:
                        print(
                            "INDEX AMAZON OK :", observed,
                            flush=True
                        )

                    return

                print(
                    "INDEX AMAZON :",
                    "observe =", observed,
                    "attendu =", expected,
                    flush=True
                )

                require(
                    observed < expected,
                    "Unexpected remote count"
                )

            raise TransientError(
                "Amazon index propagation timeout"
            )

        def lookup(md5, size):

            check_remote_inventory()

            aid = remote.get((md5, size))

            return client.get_node(aid) if aid else None

        with UploadStore(DATA / "uploads.db") as store:

            store.recover()

            manager = UploadManager(
                client, store, lookup,
                DATA / "upload.lock"
            )

            # Aucun rejeu automatique d'un upload incertain, meme
            # apres interruption : revue manuelle requise.
            require(
                not store.uncertain(),
                "Previous uncertain upload requires review"
            )

            for index, row in enumerate(rows, 1):

                path, md5, size = check_photo(row)

                print(
                    f"[{index}/{len(rows)}]",
                    path.name, flush=True
                )

                store.enqueue(path)

                task = store.db.execute("""
                    SELECT * FROM uploads
                    WHERE md5=? AND size=?
                """, (md5, size)).fetchone()

                require(task is not None, "Queue mismatch")

                if task["status"] in (
                    "DONE", "ALREADY_PRESENT"
                ):
                    require(
                        remote_by_id.get(task["amazon_id"])
                            == (md5, size),
                        "Previously uploaded photo missing or changed"
                    )
                    print("DEJA TRAITE - INVENTAIRE OK", flush=True)
                    continue

                require(
                    task["status"] in (
                        "PENDING", "PAUSED_AUTH"
                    )
                    and task["path"] == str(path),
                    "Upload requires review"
                )

                remote_name = path.name

                if remote_name.casefold() in remote_names:
                    remote_name = (
                        f"{path.stem}_{md5}{path.suffix}"
                    )

                    if (md5, size) not in remote:
                        require(
                            remote_name.casefold() not in remote_names,
                            "Deterministic filename already occupied"
                        )

                    print("NOM DISTANT :", remote_name, flush=True)

                manager.process(task, remote_name=remote_name)

                result = store.db.execute("""
                    SELECT * FROM uploads WHERE id=?
                """, (task["id"],)).fetchone()

                print(
                    result["status"],
                    result["amazon_id"],
                    flush=True
                )

                require(
                    result["status"] in (
                        "DONE", "ALREADY_PRESENT"
                    ),
                    "Upload batch suspended"
                )

                aid = result["amazon_id"]

                newly_uploaded = aid not in ids

                ids.add(aid)
                remote[(md5, size)] = aid

                uploaded_item = client.get_node(aid)
                remote_names.add(
                    uploaded_item["name"].casefold()
                )

                if newly_uploaded:
                    check_remote_inventory(after_upload=True)

                time.sleep(2)

            print("=== BILAN ===")

            for row in store.stats():
                print(dict(row))

            print("UPLOAD_BATCH_OK")


os.umask(0o077)

with ExitStack() as stack:

    for name in (
        "inventory.lock",
        "local.lock",
        "heritage.lock",
        "upload.lock"
    ):
        stack.enter_context(execution_lock(DATA / name))

    run()
