import json
import re
import sqlite3

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone


class HeritageStore:

    SCHEMA_VERSION = 2

    SUPPORTED_SCHEMA_VERSIONS = (0, 1, 2)

    REFRESH_HISTORY_DDL = """
            CREATE TABLE IF NOT EXISTS refresh_history (
                refresh_id INTEGER PRIMARY KEY,

                local_scan_id INTEGER NOT NULL,

                amazon_publication_id INTEGER NOT NULL,

                finished_at TEXT NOT NULL,

                stats_json TEXT NOT NULL
            );
    """

    def __init__(self, db_path, migrate=True):

        self.db = sqlite3.connect(db_path, uri=True)
        self.db.row_factory = sqlite3.Row

        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")

        version = self.db.execute(
            "PRAGMA user_version"
        ).fetchone()[0]

        if version not in self.SUPPORTED_SCHEMA_VERSIONS:
            self.db.close()
            raise RuntimeError(
                f"Unsupported schema version: {version}"
            )

        if migrate:
            self.create_schema()

    @staticmethod
    def now():
        return datetime.now(timezone.utc).isoformat()

    def create_schema(self):

        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS contents (
                content_id INTEGER PRIMARY KEY,

                md5 TEXT NOT NULL,
                size INTEGER NOT NULL CHECK(size >= 0),

                reference_filename TEXT,
                capture_date TEXT,

                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,

                desired_state TEXT NOT NULL
                    DEFAULT 'KEEP'
                    CHECK(desired_state IN (
                        'KEEP', 'DELETE'
                    )),

                UNIQUE(md5, size)
            );

            CREATE TABLE IF NOT EXISTS locations (
                location_id INTEGER PRIMARY KEY,

                content_id INTEGER NOT NULL
                    REFERENCES contents(content_id),

                backend TEXT NOT NULL
                    CHECK(backend IN (
                        'LOCAL', 'AMAZON'
                    )),

                locator TEXT NOT NULL,

                observed_state TEXT NOT NULL
                    DEFAULT 'PRESENT'
                    CHECK(observed_state IN (
                        'PRESENT',
                        'ABSENT',
                        'UNKNOWN'
                    )),

                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,

                UNIQUE(content_id, backend, locator)
            );

            CREATE INDEX IF NOT EXISTS idx_locations_content
            ON locations(content_id, backend, observed_state);

            CREATE TABLE IF NOT EXISTS deletion_requests (
                request_id INTEGER PRIMARY KEY,

                content_id INTEGER NOT NULL
                    REFERENCES contents(content_id),

                status TEXT NOT NULL
                    DEFAULT 'PENDING_REVIEW'
                    CHECK(status IN (
                        'PENDING_REVIEW',
                        'APPROVED',
                        'REJECTED',
                        'CANCELLED',
                        'QUARANTINED',
                        'EXECUTING',
                        'DONE',
                        'FAILED'
                    )),

                requested_at TEXT NOT NULL,
                requested_by TEXT NOT NULL,
                reason TEXT,

                approved_at TEXT,
                approved_by TEXT,
                approval_reason TEXT,

                plan_digest TEXT,
                retention_until TEXT
            );

            CREATE TABLE IF NOT EXISTS events (
                event_id INTEGER PRIMARY KEY,

                content_id INTEGER NOT NULL
                    REFERENCES contents(content_id),

                event_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                details_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_events_content
            ON events(content_id, occurred_at);
            """ + self.REFRESH_HISTORY_DDL + """

            CREATE TRIGGER IF NOT EXISTS protect_contents
            BEFORE DELETE ON contents
            BEGIN
                SELECT RAISE(
                    ABORT,
                    'Permanent heritage record'
                );
            END;

            CREATE TRIGGER IF NOT EXISTS protect_events_delete
            BEFORE DELETE ON events
            BEGIN
                SELECT RAISE(
                    ABORT,
                    'Heritage events cannot be deleted'
                );
            END;

            CREATE TRIGGER IF NOT EXISTS protect_events_update
            BEFORE UPDATE ON events
            BEGIN
                SELECT RAISE(
                    ABORT,
                    'Heritage events cannot be updated'
                );
            END;

            PRAGMA user_version=2;
        """)

    def migrate_refresh_history(self):
        """Migration additive V1 -> V2 de refresh_history.

        A executer dans une transaction externe : CREATE TABLE et
        PRAGMA user_version sont transactionnels en SQLite et annules
        par ROLLBACK, sans executescript ni COMMIT implicite.
        """

        self.db.execute(self.REFRESH_HISTORY_DDL)
        self.db.execute("PRAGMA user_version=2")

    @contextmanager
    def transaction(self):
        """Transaction externe unique : BEGIN IMMEDIATE, aucun
        COMMIT intermediaire, ROLLBACK complet en cas d'erreur.

        Les observations effectuees dans ce contexte sont validees
        par un seul COMMIT a la sortie reussie.
        """

        self.db.execute("BEGIN IMMEDIATE")

        try:
            yield self
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def record_event(
        self,
        content_id,
        event_type,
        details=None
    ):

        self.db.execute("""
            INSERT INTO events (
                content_id,
                event_type,
                occurred_at,
                details_json
            )
            VALUES (?, ?, ?, ?)
        """, (
            content_id,
            event_type,
            self.now(),
            json.dumps(
                details or {},
                ensure_ascii=False
            ),
        ))

    def record_refresh(
        self,
        local_scan_id,
        amazon_publication_id,
        finished_at,
        stats,
    ):
        """Preuve additive d'une publication patrimoniale.

        Doit etre appelee dans la transaction de publication ;
        un arret avant COMMIT ne laisse aucune ligne publiee.
        """

        cursor = self.db.execute("""
            INSERT INTO refresh_history (
                local_scan_id,
                amazon_publication_id,
                finished_at,
                stats_json
            )
            VALUES (?, ?, ?, ?)
        """, (
            local_scan_id,
            amazon_publication_id,
            finished_at,
            json.dumps(stats, ensure_ascii=False),
        ))

        return cursor.lastrowid

    def observe(
        self,
        md5,
        size,
        backend,
        locator,
        filename=None,
        capture_date=None,
    ):

        md5 = md5.lower()

        if not re.fullmatch(r"[a-f0-9]{32}", md5):
            raise ValueError("Invalid MD5")

        if type(size) is not int or size < 0:
            raise ValueError("Invalid size")

        if backend not in ("LOCAL", "AMAZON"):
            raise ValueError("Invalid backend")

        if not locator:
            raise ValueError("Missing locator")

        now = self.now()

        # Dans une transaction externe (HeritageStore.transaction),
        # aucune validation intermediaire n'est emise.
        scope = (
            nullcontext()
            if self.db.in_transaction
            else self.db
        )

        with scope:

            existing = self.db.execute("""
                SELECT content_id, desired_state
                FROM contents
                WHERE md5=? AND size=?
            """, (md5, size)).fetchone()

            if existing is None:

                cursor = self.db.execute("""
                    INSERT INTO contents (
                        md5, size,
                        reference_filename,
                        capture_date,
                        first_seen, last_seen
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    md5, size,
                    filename,
                    capture_date,
                    now, now
                ))

                content_id = cursor.lastrowid

                self.record_event(
                    content_id,
                    "CONTENT_DISCOVERED",
                    {"backend": backend}
                )

                desired_state = "KEEP"

            else:

                content_id = existing["content_id"]
                desired_state = existing["desired_state"]

                self.db.execute("""
                    UPDATE contents
                    SET last_seen=?,
                        reference_filename=COALESCE(
                            reference_filename, ?
                        ),
                        capture_date=COALESCE(
                            capture_date, ?
                        )
                    WHERE content_id=?
                """, (
                    now,
                    filename,
                    capture_date,
                    content_id,
                ))

            location = self.db.execute("""
                SELECT observed_state
                FROM locations
                WHERE content_id=?
                  AND backend=?
                  AND locator=?
            """, (
                content_id,
                backend,
                locator,
            )).fetchone()

            self.db.execute("""
                INSERT INTO locations (
                    content_id,
                    backend,
                    locator,
                    observed_state,
                    first_seen,
                    last_seen
                )
                VALUES (?, ?, ?, 'PRESENT', ?, ?)
                ON CONFLICT(
                    content_id, backend, locator
                ) DO UPDATE SET
                    observed_state='PRESENT',
                    last_seen=excluded.last_seen
            """, (
                content_id,
                backend,
                locator,
                now,
                now,
            ))

            if (
                location is None
                or location["observed_state"] != "PRESENT"
            ):

                event = (
                    "DELETED_CONTENT_REAPPEARED"
                    if desired_state == "DELETE"
                    else "LOCATION_DISCOVERED"
                )

                self.record_event(
                    content_id,
                    event,
                    {
                        "backend": backend,
                        "locator": locator,
                    }
                )

        return content_id

    def stats(self):

        return {
            "contents": self.db.execute("""
                SELECT COUNT(*) FROM contents
            """).fetchone()[0],

            "locations": self.db.execute("""
                SELECT COUNT(*) FROM locations
            """).fetchone()[0],

            "events": self.db.execute("""
                SELECT COUNT(*) FROM events
            """).fetchone()[0],

            "deletion_requests": self.db.execute("""
                SELECT COUNT(*) FROM deletion_requests
            """).fetchone()[0],

            "unique_bytes": self.db.execute("""
                SELECT COALESCE(SUM(size), 0)
                FROM contents
            """).fetchone()[0],
        }

    def close(self):
        self.db.close()

    def commit(self):
        self.db.commit()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
