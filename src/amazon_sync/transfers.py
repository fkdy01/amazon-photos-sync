import sqlite3

from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


class TransferStore:

    def __init__(self, path):

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)

        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row

        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")

        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS transfers (
                id INTEGER PRIMARY KEY,
                direction TEXT NOT NULL DEFAULT 'download',
                amazon_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                md5 TEXT NOT NULL,
                size INTEGER NOT NULL,
                destination TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'PENDING',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,

                UNIQUE(direction, md5)
            );

            CREATE INDEX IF NOT EXISTS idx_transfer_status
            ON transfers(status);
        """)

    def enqueue(self, asset, destination):

        with self.db:

            cursor = self.db.execute("""
                INSERT INTO transfers (
                    amazon_id, filename, md5, size,
                    destination, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(direction, md5) DO NOTHING
            """, (
                asset["amazon_id"],
                asset["filename"],
                asset["md5"].lower(),
                asset["size"],
                str(Path(destination).resolve()),
                now(),
                now()
            ))

        return cursor.rowcount == 1

    def recover(self):

        with self.db:

            self.db.execute("""
                UPDATE transfers
                SET status = 'RETRY',
                    last_error = 'Interrupted',
                    updated_at = ?
                WHERE status = 'RUNNING'
            """, (now(),))

    def resume_auth(self):

        with self.db:

            self.db.execute("""
                UPDATE transfers
                SET status = 'RETRY',
                    updated_at = ?
                WHERE status = 'PAUSED_AUTH'
            """, (now(),))

    def ready(self):

        return self.db.execute("""
            SELECT *
            FROM transfers
            WHERE direction = 'download'
              AND status IN ('PENDING', 'RETRY')
            ORDER BY id
        """).fetchall()

    def mark_running(self, transfer_id):

        with self.db:

            self.db.execute("""
                UPDATE transfers
                SET status = 'RUNNING',
                    attempts = attempts + 1,
                    updated_at = ?
                WHERE id = ?
            """, (now(), transfer_id))

    def pause_auth(self, transfer_id):

        with self.db:

            self.db.execute("""
                UPDATE transfers
                SET status = 'PAUSED_AUTH',
                    attempts = MAX(0, attempts - 1),
                    last_error = 'Authentication required',
                    updated_at = ?
                WHERE id = ?
                  AND status = 'RUNNING'
            """, (now(), transfer_id))

    def finish(self, transfer_id, status, error=None):

        with self.db:

            self.db.execute("""
                UPDATE transfers
                SET status = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE id = ?
            """, (status, error, now(), transfer_id))

    def stats(self):

        return self.db.execute("""
            SELECT status,
                   COUNT(*) AS count,
                   SUM(size) AS bytes
            FROM transfers
            GROUP BY status
            ORDER BY status
        """).fetchall()

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
