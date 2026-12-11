"""Prepare small upload batches within the currently qualified JPEG limits."""

import argparse
import csv
import hashlib
import io
import json
import os
import sqlite3
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync.download_manager import execution_lock
from amazon_sync.local_inventory import fingerprint
from refresh_heritage import validate_source


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


def partition(rows, batch_size=20, byte_limit=50_000_000):
    if not 1 <= batch_size <= 100 or byte_limit < 5_000_000:
        raise ValueError("Invalid batch limits")
    batches, review, current = [], [], []
    total = 0
    seen = set()
    for row in rows:
        size = int(row["size"])
        key = (row["md5"].lower(), size)
        if key in seen:
            raise ValueError("Duplicate content in upload plan")
        seen.add(key)
        if Path(row["filename"]).suffix.lower() not in (".jpg", ".jpeg"):
            review.append(row | {"reason": "FORMAT_NOT_QUALIFIED"})
            continue
        if not 0 < size <= 5_000_000:
            review.append(row | {"reason": "SIZE_OUTSIDE_PILOT_LIMIT"})
            continue
        if current and (len(current) >= batch_size or total + size > byte_limit):
            batches.append(current)
            current, total = [], 0
        current.append(row)
        total += size
    if current:
        batches.append(current)
    return batches, review


def prepare(batch_size=20):
    os.umask(0o077)
    config = json.loads((ROOT / "config/local_scope.json").read_text())
    root = Path(config["root"])
    if not root.is_mount():
        raise RuntimeError("Photo disk is not mounted")
    scopes = [root / relative for relative in config["include_directories"]]
    with ExitStack() as stack:
        for name in ("inventory.lock", "local.lock", "heritage.lock", "upload.lock"):
            stack.enter_context(execution_lock(DATA / name))
        connections = {}
        for name in ("local", "amazon", "heritage"):
            db = stack.enter_context(closing(sqlite3.connect(
                (DATA / f"{name}.db").as_uri() + "?mode=ro", uri=True,
            )))
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            connections[name] = db
        for name in ("local", "amazon"):
            validate_source(connections[name], name.upper())
        remote = set(connections["amazon"].execute("SELECT lower(md5), size FROM assets"))
        protected = set(connections["heritage"].execute("""
            SELECT lower(c.md5), c.size FROM contents c
            WHERE c.desired_state='DELETE' OR EXISTS (
                SELECT 1 FROM deletion_requests d WHERE d.content_id=c.content_id
                AND d.status NOT IN ('REJECTED', 'CANCELLED', 'DONE')
            )
        """))
        plan = DATA / "sync-plan.csv"
        plan_bytes = plan.read_bytes()
        rows = [row for row in csv.DictReader(io.StringIO(plan_bytes.decode()), delimiter=";")
                if row["action"] == "UPLOAD"]
        rows.sort(key=lambda row: (row["capture_date"], row["local_path"]))
        for row in rows:
            key = row["md5"].lower(), int(row["size"])
            path = Path(row["local_path"])
            cached = connections["local"].execute("""
                SELECT lower(md5), size, mtime_ns, ctime_ns, device, inode, kind
                FROM assets WHERE path=?
            """, (str(path),)).fetchone()
            if (not cached or tuple(cached[:2]) != key or cached[6] != "PHOTO"
                    or key in remote or key in protected or path.is_symlink()
                    or not any(path.resolve().is_relative_to(scope.resolve()) for scope in scopes)
                    or fingerprint(path.stat()) != tuple(cached[1:6])):
                raise RuntimeError("Upload plan is obsolete or contains an unqualified photo")
        batches, review = partition(rows, batch_size)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        destination = DATA / "upload-plans" / stamp
        destination.mkdir(parents=True, mode=0o700)
        fields = ["batch", "md5", "size", "filename", "capture_date", "local_path"]
        with (destination / "batches.csv").open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields, delimiter=";", extrasaction="ignore")
            writer.writeheader()
            for number, batch in enumerate(batches, 1):
                writer.writerows(row | {"batch": number} for row in batch)
        with (destination / "review.csv").open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields[1:] + ["reason"],
                                    delimiter=";", extrasaction="ignore")
            writer.writeheader()
            writer.writerows(review)
        report = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
            "batch_size": batch_size,
            "batch_count": len(batches),
            "ready_photos": sum(len(batch) for batch in batches),
            "ready_bytes": sum(int(row["size"]) for batch in batches for row in batch),
            "review_photos": len(review),
            "review_bytes": sum(int(row["size"]) for row in review),
            "first_batch_photos": len(batches[0]) if batches else 0,
            "first_batch_bytes": sum(int(row["size"]) for row in batches[0]) if batches else 0,
            "uploaded": 0,
            "execution_requires_remote_revalidation": True,
        }
        (destination / "manifest.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))
        print("UPLOAD_BATCHES_PREPARED", destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=20)
    args = parser.parse_args()
    prepare(args.batch_size)
