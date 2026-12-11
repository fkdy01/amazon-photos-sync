"""Refresh the MD5 cache from the disk without removing any known entry."""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync.download_manager import execution_lock
from amazon_sync.local_inventory import LocalInventoryManager
from amazon_sync.physical_inventory import PhysicalInventoryAdapter


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


def refresh():
    os.umask(0o077)
    with execution_lock(DATA / "local.lock"):
        adapter = PhysicalInventoryAdapter(ROOT / "config/local_scope.json")
        source_path = DATA / "local.db"
        with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source:
            if source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("Local database integrity failure")
            adapter.capture_dates = dict(source.execute("SELECT path, capture_date FROM assets"))
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            backup = DATA / "backups" / f"local-before-physical-{stamp}.db"
            backup.parent.mkdir(exist_ok=True)
            with closing(sqlite3.connect(backup)) as target:
                source.backup(target)
                if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise RuntimeError("Backup integrity failure")
            print("Sauvegarde :", backup, flush=True)

        with LocalInventoryManager(adapter, source_path) as manager:
            result = manager.run()
            print(json.dumps(result, indent=2), flush=True)
            if (result["scan_status"] != "COMPLETE" or result["cache_errors"]
                    or result["unseen_assets"]):
                raise RuntimeError("Physical inventory requires review; no plan may be executed")
        print("PHYSICAL_INVENTORY_OK", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Update the inventory cache")
    args = parser.parse_args()
    if not args.execute:
        print("DRY-RUN: use --execute to scan the disk and update local.db; no photo is modified")
    else:
        refresh()
