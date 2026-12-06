import os
import stat
import time
import json
import hashlib
import sqlite3

from pathlib import Path
from collections import Counter
from contextlib import closing

from amazon_sync.download_manager import execution_lock
from amazon_sync.local_inventory import fingerprint
from find_remote_candidates import connect_ro, load_keys

ROOT = Path(__file__).resolve().parents[1]

DISKOPTIM = (
    Path.home()
    / "diskoptim/analysis/database/files.db"
)


def run():

    started = time.monotonic()

    local = load_keys(ROOT / "data/local.db")
    remote = load_keys(ROOT / "data/amazon.db")

    missing = remote - local

    sizes = {size for _, size in missing}

    with closing(connect_ro(DISKOPTIM)) as db:

        meta = dict(db.execute(
            "SELECT key, value FROM meta"
        ))

        disk = Path(meta["root"]).resolve()

        if not disk.is_mount():
            raise RuntimeError("Disque non monte")

        candidates = [
            (path, size)
            for path, size in db.execute("""
                SELECT path, size
                FROM files
                ORDER BY path
            """)
            if Path(path).parts
            and Path(path).parts[0] != "Photos totales"
            and size in sizes
        ]

    print("Candidats :", len(candidates))

    stats = Counter()
    found = set()
    directories = Counter()

    with closing(sqlite3.connect(
        ROOT / "data/recovery.db"
    )) as db:

        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")

        db.execute("""
            CREATE TABLE IF NOT EXISTS candidates (
                path TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                fingerprint TEXT NOT NULL,
                md5 TEXT NOT NULL
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS matches (
                path TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                md5 TEXT NOT NULL
            )
        """)

        # Ne pas conserver les correspondances
        # d'une analyse precedente.

        with db:
            db.execute("DELETE FROM matches")

        for relative, indexed_size in candidates:

            stats["processed"] += 1

            try:

                rel = Path(relative)

                if rel.is_absolute() or ".." in rel.parts:
                    raise OSError("Invalid path")

                path = (disk / rel).resolve()

                if not path.is_relative_to(disk):
                    raise OSError("Path outside disk")

                before = path.stat()

                if not stat.S_ISREG(before.st_mode):
                    raise OSError("Not a regular file")

                if before.st_size != indexed_size:
                    raise OSError("Size changed")

                fp = json.dumps(fingerprint(before))

                cached = db.execute("""
                    SELECT md5
                    FROM candidates
                    WHERE path=?
                      AND fingerprint=?
                """, (str(path), fp)).fetchone()

                if cached:

                    md5 = cached[0]
                    stats["cached"] += 1

                else:

                    with path.open("rb") as f:

                        if fingerprint(
                            os.fstat(f.fileno())
                        ) != fingerprint(before):
                            raise OSError(
                                "File changed before read"
                            )

                        md5 = hashlib.file_digest(
                            f, "md5"
                        ).hexdigest()

                        if fingerprint(
                            os.fstat(f.fileno())
                        ) != fingerprint(before):
                            raise OSError(
                                "File changed during read"
                            )

                    stats["hashed"] += 1
                    stats["bytes_read"] += before.st_size

                if fingerprint(path.stat()) != fingerprint(before):
                    raise OSError("File changed")

                key = (md5, before.st_size)

                with db:

                    db.execute("""
                        INSERT OR REPLACE INTO candidates
                        VALUES (?, ?, ?, ?)
                    """, (
                        str(path),
                        before.st_size,
                        fp,
                        md5
                    ))

                    if key in missing:

                        db.execute("""
                            INSERT OR REPLACE INTO matches
                            VALUES (?, ?, ?)
                        """, (
                            str(path),
                            before.st_size,
                            md5
                        ))

                if key in missing:

                    found.add(key)
                    stats["matched_files"] += 1
                    directories[rel.parts[0]] += 1

            except OSError as exc:

                stats["errors"] += 1
                print("ERREUR :", relative, str(exc))

            if stats["processed"] % 100 == 0:

                print(
                    "Traites :", stats["processed"],
                    "MD5 :", stats["hashed"],
                    "Cache :", stats["cached"],
                    "Retrouves :", len(found),
                    "Erreurs :", stats["errors"],
                    flush=True
                )

        remaining = missing - found

        print("\n=== BILAN RECUPERATION ===")

        report = {
            "processed": stats["processed"],
            "hashed": stats["hashed"],
            "cached": stats["cached"],
            "errors": stats["errors"],
            "matched_files": stats["matched_files"],
            "unique_recovered": len(found),
            "recovered_GB": round(
                sum(s for _, s in found)/1e9, 3
            ),
            "remaining_download": len(remaining),
            "remaining_download_GB": round(
                sum(s for _, s in remaining)/1e9, 3
            ),
            "read_GB": round(
                stats["bytes_read"]/1e9, 3
            ),
            "duration_seconds": round(
                time.monotonic()-started, 2
            ),
        }

        print(json.dumps(report, indent=2))

        print("\n=== COPIES RETROUVEES PAR REPERTOIRE ===")

        for name, count in directories.most_common():
            print(name, ":", count)

        print("\nAucun fichier physique modifie.")
        print("Aucun transfert Amazon.")

        if stats["errors"]:
            raise SystemExit(2)


if __name__ == "__main__":

    with execution_lock(ROOT / "data/inventory.lock"):
        with execution_lock(ROOT / "data/local.lock"):
            run()
