import hashlib
import sqlite3

from pathlib import Path
from datetime import datetime, timezone

from .exceptions import IntegrityError


def now():
    return datetime.now(timezone.utc).isoformat()


class UploadStore:

    def __init__(self, path):

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)

        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row

        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")

        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY,
                path TEXT NOT NULL,
                filename TEXT NOT NULL,
                md5 TEXT NOT NULL,
                size INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                amazon_id TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,

                UNIQUE(md5, size)
            );

            CREATE INDEX IF NOT EXISTS idx_upload_status
            ON uploads(status);
        """)

        # Migration additive compatible : nom distant reellement
        # utilise (D59=A), sans toucher aux donnees existantes.
        present = {
            row[1]
            for row in self.db.execute("PRAGMA table_info(uploads)")
        }
        if "remote_name" not in present:
            self.db.execute(
                "ALTER TABLE uploads ADD COLUMN remote_name TEXT"
            )

    def enqueue(self, path, *, expected_md5=None, expected_size=None):

        path = Path(path).resolve()

        if not path.is_file():
            raise FileNotFoundError(path)

        with path.open("rb") as f:
            md5 = hashlib.file_digest(f, "md5").hexdigest()

        size = path.stat().st_size

        # F01 : jamais d'insertion d'une identite differente du
        # contenu confirme ; divergence = refusal avant ecriture.
        if (
            expected_md5 is not None
            and md5 != str(expected_md5).lower()
        ):
            raise IntegrityError("Contenu local divergent")
        if expected_size is not None and size != expected_size:
            raise IntegrityError("Contenu local divergent")

        with self.db:

            cursor = self.db.execute("""
                INSERT INTO uploads (
                    path, filename, md5, size,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(md5, size) DO NOTHING
            """, (
                str(path),
                path.name,
                md5,
                size,
                now(),
                now()
            ))

        return cursor.rowcount == 1

    def ready(self):

        return self.db.execute("""
            SELECT *
            FROM uploads
            WHERE status IN ('PENDING', 'PAUSED_AUTH')
            ORDER BY id
        """).fetchall()

    def uncertain(self):

        return self.db.execute("""
            SELECT *
            FROM uploads
            WHERE status IN ('UNCERTAIN', 'VERIFY_REMOTE')
            ORDER BY id
        """).fetchall()

    def recover(self):

        with self.db:

            self.db.execute("""
                UPDATE uploads
                SET status = 'UNCERTAIN',
                    last_error = 'Interrupted upload',
                    updated_at = ?
                WHERE status = 'UPLOADING'
            """, (now(),))

    def start_upload(self, tid, remote_name=None):
        """Checkpoint durable AVANT le POST. remote_name (D59=A)
        est persiste des ce point pour survivre a un crash ;
        l'appel historique sans remote_name est inchangé."""

        with self.db:

            cursor = self.db.execute("""
                UPDATE uploads
                SET status = 'UPLOADING',
                    attempts = attempts + 1,
                    remote_name = COALESCE(?, remote_name),
                    updated_at = ?
                WHERE id = ?
                  AND status IN (
                      'PENDING', 'PAUSED_AUTH'
                  )
            """, (remote_name, now(), tid))

            if cursor.rowcount != 1:
                raise RuntimeError(
                    "Transition upload invalide"
                )

    def finish(
        self,
        tid,
        status,
        amazon_id=None,
        error=None,
        remote_name=None,
    ):

        with self.db:

            self.db.execute("""
                UPDATE uploads
                SET status = ?,
                    amazon_id = COALESCE(?, amazon_id),
                    remote_name = COALESCE(?, remote_name),
                    last_error = ?,
                    updated_at = ?
                WHERE id = ?
            """, (
                status,
                amazon_id,
                remote_name,
                error,
                now(),
                tid
            ))

    def stats(self):

        return self.db.execute("""
            SELECT status,
                   COUNT(*) AS count,
                   SUM(size) AS bytes
            FROM uploads
            GROUP BY status
            ORDER BY status
        """).fetchall()

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
