import argparse
import sqlite3

from pathlib import Path
from contextlib import closing

from amazon_sync.browser_upload import BrowserUploadClient
from amazon_sync.client import AmazonClient
from amazon_sync.upload_store import UploadStore
from amazon_sync.upload_manager import UploadManager
from amazon_sync.account_identity import load_anchor
from amazon_sync.inventory_qualification import (
    read_identity, fingerprint, require
)
from amazon_sync.download_manager import execution_lock


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

MOUNT = Path("/run/media/m3117/Seagate3to")
PHOTOS = MOUNT / "Photos totales"

parser = argparse.ArgumentParser()
parser.add_argument("--execute", action="store_true")
args = parser.parse_args()

require(MOUNT.is_mount(), "Seagate not mounted")

with execution_lock(DATA / "inventory.lock"):
    with execution_lock(DATA / "local.lock"):

        with closing(sqlite3.connect(
            (DATA / "local.db").as_uri() + "?mode=ro",
            uri=True,
        )) as db:

            db.execute(
                "ATTACH DATABASE ? AS amazon",
                ((DATA / "amazon.db").as_uri()
                 + "?mode=ro",)
            )

            db.execute("PRAGMA query_only=ON")

            remote_count = db.execute(
                "SELECT COUNT(*) FROM amazon.assets"
            ).fetchone()[0]

            row = db.execute("""
                SELECT path, md5, size
                FROM main.assets l
                WHERE LOWER(extension) IN ('.jpg', '.jpeg')
                  AND size BETWEEN 100000 AND 5000000
                  AND NOT EXISTS (
                      SELECT 1 FROM amazon.assets a
                      WHERE a.md5 = l.md5
                        AND a.size = l.size
                  )
                ORDER BY path
                LIMIT 1
            """).fetchone()

        require(row is not None, "No candidate")

        path, md5, size = row
        path = Path(path)

        require(
            path.resolve().is_relative_to(PHOTOS.resolve())
            and AmazonClient.verify_file(path, size, md5),
            "Local photo invalid or changed",
        )

        print("=== PILOTE UPLOAD ===")
        print("Photo :", path)
        print("Taille :", size)
        print("MD5 :", md5)

        if not args.execute:
            print("DRY-RUN : aucun upload")
            raise SystemExit(0)

        anchor = load_anchor(
            DATA / "account-identity.json"
        )

        with BrowserUploadClient() as client:

            identity = read_identity(client)

            require(
                fingerprint(identity)
                == anchor["account_fingerprint"],
                "Account mismatch",
            )

            def lookup(expected_md5, expected_size):

                recent = client.search(
                    offset=0, limit=200
                )

                for item in recent["data"]:

                    cp = item.get("contentProperties") or {}

                    if (
                        cp.get("md5", "").lower() == expected_md5
                        and cp.get("size") == expected_size
                    ):
                        require(
                            item.get("ownerId") == identity[1],
                            "Owner mismatch",
                        )
                        return item

                require(
                    recent["count"] == remote_count,
                    "Remote inventory changed: refresh required",
                )

                return None

            with UploadStore(
                DATA / "uploads-pilot.db"
            ) as store:

                existing = store.db.execute("""
                    SELECT md5, size FROM uploads
                """).fetchall()

                require(
                    not existing
                    or (
                        len(existing) == 1
                        and tuple(existing[0]) == (md5, size)
                    ),
                    "Pilot already assigned to another photo",
                )

                store.enqueue(path)

                manager = UploadManager(
                    client,
                    store,
                    lookup,
                    DATA / "upload.lock",
                )

                manager.run(limit=1, execute=True)

                result = store.db.execute("""
                    SELECT filename, status, attempts,
                           amazon_id, last_error
                    FROM uploads
                """).fetchone()

                print(dict(result))

                require(
                    result["status"] in (
                        "DONE", "ALREADY_PRESENT"
                    ),
                    "Upload not confirmed",
                )

                item = client.get_node(result["amazon_id"])

                cp = item.get("contentProperties") or {}

                require(
                    item.get("ownerId") == identity[1]
                    and cp.get("md5", "").lower() == md5
                    and cp.get("size") == size,
                    "Final remote verification failed",
                )

print("UPLOAD_PILOT_OK")
