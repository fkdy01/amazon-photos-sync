import json
import hashlib
import os
import sqlite3
import stat
import time

from pathlib import Path
from datetime import datetime, timezone

from .progress import notify_progress


def fingerprint(info):
    return (
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_dev,
        info.st_ino,
    )


class LocalInventoryManager:

    def __init__(self, adapter, db_path):

        self.adapter = adapter
        self.db = sqlite3.connect(db_path)

        # Ensemble des chemins reellement observes par le dernier
        # parcours ; consomme par la qualification des disparitions.
        self.last_seen = None

        self.db.row_factory = sqlite3.Row

        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")

        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS assets (
                path TEXT PRIMARY KEY,
                relative_path TEXT NOT NULL,
                filename TEXT NOT NULL,
                kind TEXT NOT NULL,
                extension TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                ctime_ns INTEGER NOT NULL,
                device INTEGER NOT NULL,
                inode INTEGER NOT NULL,
                md5 TEXT NOT NULL,
                capture_date TEXT,
                indexed_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_local_md5
            ON assets(md5, size);


            CREATE TABLE IF NOT EXISTS scan_history (
                scan_id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL CHECK(status IN (
                    'RUNNING',
                    'COMPLETE',
                    'PARTIAL',
                    'EMPTY',
                    'FAILED',
                    'INTERRUPTED'
                )),
                scan_limit INTEGER,
                cleanup_requested INTEGER NOT NULL,
                qualified_for_absence INTEGER NOT NULL
                    DEFAULT 0,
                stats_json TEXT,
                error_message TEXT
            );

            CREATE TABLE IF NOT EXISTS errors (
                path TEXT PRIMARY KEY,
                error TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)

    @staticmethod
    def now():
        return datetime.now(timezone.utc).isoformat()

    def process(self, asset):

        path = Path(asset["path"])

        before = path.stat()

        if not stat.S_ISREG(before.st_mode):
            raise OSError("Not a regular file")

        current = fingerprint(before)

        cached = self.db.execute("""
            SELECT size, mtime_ns, ctime_ns,
                   device, inode, md5,
                   relative_path, filename,
                   kind, extension, capture_date
            FROM assets
            WHERE path=?
        """, (str(path),)).fetchone()

        reused = (
            cached is not None
            and tuple(cached)[:5] == current
        )

        if reused:

            md5 = cached["md5"]

        else:

            with path.open("rb") as f:

                if fingerprint(os.fstat(f.fileno())) != current:
                    raise OSError("File changed before reading")

                md5 = hashlib.file_digest(
                    f, "md5"
                ).hexdigest()

                if fingerprint(os.fstat(f.fileno())) != current:
                    raise OSError("File changed during reading")

        if fingerprint(path.stat()) != current:
            raise OSError("File changed after reading")

        if reused:

            metadata_unchanged = all(
                cached[key] == asset[key]
                for key in (
                    "relative_path",
                    "filename",
                    "kind",
                    "extension",
                    "capture_date",
                )
            )

            pending_error = self.db.execute(
                "SELECT 1 FROM errors WHERE path=?",
                (str(path),)
            ).fetchone()

            if metadata_unchanged and not pending_error:
                return True, before.st_size

        with self.db:

            self.db.execute("""
                INSERT INTO assets (
                    path, relative_path, filename,
                    kind, extension, size,
                    mtime_ns, ctime_ns, device,
                    inode, md5, capture_date,
                    indexed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    relative_path=excluded.relative_path,
                    filename=excluded.filename,
                    kind=excluded.kind,
                    extension=excluded.extension,
                    size=excluded.size,
                    mtime_ns=excluded.mtime_ns,
                    ctime_ns=excluded.ctime_ns,
                    device=excluded.device,
                    inode=excluded.inode,
                    md5=excluded.md5,
                    capture_date=excluded.capture_date,
                    indexed_at=excluded.indexed_at
            """, (
                str(path),
                asset["relative_path"],
                asset["filename"],
                asset["kind"],
                asset["extension"],
                *current,
                md5,
                asset["capture_date"],
                self.now(),
            ))

            self.db.execute("""
                DELETE FROM errors WHERE path=?
            """, (str(path),))

        return reused, before.st_size

    def start_scan(self, limit, cleanup):

        with self.db:

            cursor = self.db.execute("""
                INSERT INTO scan_history (
                    started_at,
                    status,
                    scan_limit,
                    cleanup_requested
                )
                VALUES (?, 'RUNNING', ?, ?)
            """, (
                self.now(),
                limit,
                int(cleanup),
            ))

        return cursor.lastrowid

    def finish_scan(
        self, scan_id, status, stats, error=None
    ):

        with self.db:

            self.db.execute("""
                UPDATE scan_history
                SET finished_at=?,
                    status=?,
                    stats_json=?,
                    error_message=?
                WHERE scan_id=?
                  AND status='RUNNING'
            """, (
                self.now(),
                status,
                json.dumps(stats),
                error,
                scan_id,
            ))

    def latest_scan(self):

        row = self.db.execute("""
            SELECT *
            FROM scan_history
            ORDER BY scan_id DESC
            LIMIT 1
        """).fetchone()

        return dict(row) if row else None

    def run(
        self,
        limit=None,
        cleanup=False,
        adapter_factory=None,
        *,
        on_progress=None,
    ):

        scan_id = self.start_scan(limit, cleanup)
        stats = {"scan_id": scan_id}

        try:

            if adapter_factory is not None:
                self.adapter = adapter_factory()

            result = self._run(
                limit, cleanup, stats, on_progress
            )

            if result["errors"]:
                status = "FAILED"
            elif not result["processed"]:
                status = "EMPTY"
            elif limit is not None:
                status = "PARTIAL"
            else:
                status = "COMPLETE"

            result["scan_status"] = status
            result["qualified_for_absence"] = False

            self.finish_scan(
                scan_id, status, result
            )

            return result

        except BaseException as exc:

            self.db.rollback()

            status = (
                "INTERRUPTED"
                if isinstance(
                    exc, (KeyboardInterrupt, SystemExit)
                )
                else "FAILED"
            )

            try:
                self.finish_scan(
                    scan_id,
                    status,
                    stats,
                    f"{type(exc).__name__}: {exc}",
                )
            except Exception as journal_error:
                exc.add_note(
                    f"Scan journal failure: {journal_error}"
                )

            raise

    def _run(self, limit, cleanup, stats, on_progress=None):

        stats.update({
            "processed": 0,
            "hashed": 0,
            "cached": 0,
            "errors": 0,
            "bytes_read": 0,
            "obsolete_removed": 0,
            "obsolete_errors_removed": 0,
            "cleanup_performed": False,
        })

        seen = set()

        started = time.monotonic()

        for asset in self.adapter.iter_assets():

            if limit is not None and stats["processed"] >= limit:
                break

            if asset["path"] in seen:
                raise RuntimeError(
                    "Duplicate asset in source inventory"
                )

            seen.add(asset["path"])

            try:

                reused, size = self.process(asset)

                if reused:
                    stats["cached"] += 1
                else:
                    stats["hashed"] += 1
                    stats["bytes_read"] += size

            except OSError as exc:

                stats["errors"] += 1

                with self.db:

                    self.db.execute("""
                        DELETE FROM assets WHERE path=?
                    """, (asset["path"],))

                    self.db.execute("""
                        INSERT INTO errors
                        VALUES (?, ?, ?)
                        ON CONFLICT(path) DO UPDATE SET
                            error=excluded.error,
                            updated_at=excluded.updated_at
                    """, (
                        asset["path"],
                        str(exc),
                        self.now(),
                    ))

            stats["processed"] += 1

            notify_progress(
                on_progress,
                stats["processed"],
                None,
                cached=stats["cached"],
                hashed=stats["hashed"],
                errors=stats["errors"],
            )

            if stats["processed"] % 100 == 0:

                elapsed = time.monotonic() - started

                print(
                    f"Fichiers={stats['processed']} "
                    f"MD5={stats['hashed']} "
                    f"Cache={stats['cached']} "
                    f"Erreurs={stats['errors']} "
                    f"Debit={stats['bytes_read']/1e6/max(elapsed, 0.001):.2f} MB/s",
                    flush=True
                )

        # Nettoyage des metadonnees uniquement.
        # Jamais de suppression de fichiers physiques.

        if (
            cleanup
            and limit is None
            and seen
            and not stats["errors"]
        ):

            obsolete = [
                (path,)
                for (path,) in self.db.execute(
                    "SELECT path FROM assets"
                )
                if path not in seen
            ]

            obsolete_errors = [
                (path,)
                for (path,) in self.db.execute(
                    "SELECT path FROM errors"
                )
                if path not in seen
            ]

            if obsolete or obsolete_errors:

                with self.db:

                    self.db.executemany(
                        "DELETE FROM assets WHERE path=?",
                        obsolete
                    )

                    self.db.executemany(
                        "DELETE FROM errors WHERE path=?",
                        obsolete_errors
                    )

            stats["obsolete_removed"] = len(obsolete)
            stats["obsolete_errors_removed"] = len(
                obsolete_errors
            )
            stats["cleanup_performed"] = True

        elapsed = time.monotonic() - started

        stats["duration_seconds"] = round(elapsed, 2)

        stats["read_MB_per_second"] = round(
            stats["bytes_read"] / 1e6
            / max(elapsed, 0.001),
            2
        )

        stats["read_GB"] = round(
            stats["bytes_read"] / 1e9, 3
        )

        stats["cache_assets"] = self.db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]

        stats["cache_errors"] = self.db.execute(
            "SELECT COUNT(*) FROM errors"
        ).fetchone()[0]

        self.last_seen = seen

        stats["unseen_assets"] = sum(
            1
            for (path,) in self.db.execute(
                "SELECT path FROM assets"
            )
            if path not in seen
        )

        return stats

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
