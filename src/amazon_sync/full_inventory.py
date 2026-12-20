import sqlite3
import time

from pathlib import Path

from .inventory_manager import InventoryManager, now
from .exceptions import ProtocolError
from .progress import notify_progress


class FullInventoryManager:

    def __init__(
        self,
        client,
        staging_path,
        page_size=200,
        delay=1,
    ):

        if not 1 <= page_size <= 200:
            raise ValueError("Invalid page size")

        self.client = client
        self.page_size = page_size
        self.delay = delay

        path = Path(staging_path)

        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row

        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")

        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS assets (
                amazon_id TEXT PRIMARY KEY,
                filename TEXT,
                md5 TEXT,
                size INTEGER,
                mime_type TEXT,
                created_date TEXT,
                modified_date TEXT,
                capture_date TEXT,
                raw_json TEXT,
                indexed_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_staging_md5
            ON assets(md5);

            CREATE TABLE IF NOT EXISTS pages (
                offset INTEGER PRIMARY KEY,
                ids TEXT NOT NULL,
                count INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scan (
                id INTEGER PRIMARY KEY CHECK(id=1),
                next_offset INTEGER NOT NULL DEFAULT 0,
                expected_count INTEGER,
                completed INTEGER NOT NULL DEFAULT 0,
                page_size INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)

        with self.db:

            self.db.execute("""
                INSERT OR IGNORE INTO scan (
                    id, page_size,
                    started_at, updated_at
                )
                VALUES (1, ?, ?, ?)
            """, (
                page_size,
                now(),
                now(),
            ))

        if self.state()["page_size"] != page_size:
            raise ProtocolError(
                "Page size changed during scan"
            )

    def state(self):

        return dict(self.db.execute("""
            SELECT * FROM scan WHERE id=1
        """).fetchone())

    def fetch(self, offset):

        result = self.client.search(
            offset=offset,
            limit=self.page_size,
        )

        total = int(result["count"])
        rows = [
            InventoryManager.normalize(item)
            for item in result["data"]
        ]

        if total < 0:
            raise ProtocolError("Invalid count")

        if len(rows) != min(
            self.page_size,
            max(0, total - offset)
        ):
            raise ProtocolError(
                "Unexpected page length"
            )

        return total, rows

    @staticmethod
    def signature(rows):

        import json
        import hashlib

        content = [
            (
                row[0],
                row[1],
                row[2],
                row[3],
                row[5],
                row[6],
            )
            for row in rows
        ]

        return hashlib.sha256(
            json.dumps(
                content,
                ensure_ascii=False
            ).encode()
        ).hexdigest()

    def validate_resume(self, on_progress=None):

        state = self.state()

        if state["next_offset"] == 0:
            return

        pages = self.db.execute("""
            SELECT *
            FROM pages
            ORDER BY offset
        """).fetchall()

        # Compare the complete collected prefix by ID. Amazon may reorder
        # equal-date results without changing the inventory's contents.
        from .staging_validator import validate_checkpoint

        validate_checkpoint(self.db)

        seen = set()
        for index, page in enumerate(pages, 1):

            total, rows = self.fetch(
                page["offset"]
            )

            if total != state["expected_count"] or len(rows) != page["count"]:
                raise ProtocolError(
                    "Inventory changed: "
                    "staging must be rebuilt"
                )

            for row in rows:
                if row[0] in seen:
                    raise ProtocolError("Duplicate asset during resume validation")
                cached = self.db.execute("""
                    SELECT amazon_id, filename, md5, size, mime_type,
                           created_date, modified_date, capture_date
                    FROM assets WHERE amazon_id=?
                """, (row[0],)).fetchone()
                if cached is None or tuple(cached) != row[:8]:
                    raise ProtocolError("Collected prefix changed: staging must be rebuilt")
                seen.add(row[0])

            notify_progress(
                on_progress, len(seen), state["expected_count"]
            )

            if index % 10 == 0:
                print(f"Resume pages={index}/{len(pages)} assets={len(seen)}", flush=True)

            time.sleep(self.delay)

        if len(seen) != state["next_offset"]:
            raise ProtocolError("Resume validation coverage mismatch")

        print(
            "Resume validation : OK",
            len(pages),
            "pages",
            flush=True
        )

    def run(self, max_pages=None, *, on_progress=None):

        self.client.authenticate()

        state = self.state()

        if state["completed"]:
            return state

        self.validate_resume(on_progress)

        processed = 0

        while True:

            state = self.state()
            offset = state["next_offset"]

            if (
                max_pages is not None
                and processed >= max_pages
            ):
                return state

            expected = state["expected_count"]
            for attempt in range(3):
                total, rows = self.fetch(offset)
                if expected is not None and total != expected:
                    raise ProtocolError("Remote count changed")
                ids = [row[0] for row in rows]
                duplicate = len(ids) != len(set(ids)) or any(
                    self.db.execute("SELECT 1 FROM assets WHERE amazon_id=?", (aid,)).fetchone()
                    for aid in ids
                )
                if not duplicate:
                    break
                if attempt == 2:
                    raise ProtocolError("Duplicate asset or page after retries")
                print(f"Duplicate page at offset={offset}; retry={attempt + 1}/2", flush=True)
                time.sleep(self.delay)

            next_offset = offset + len(rows)
            completed = int(next_offset == total)

            if next_offset > total:
                raise ProtocolError(
                    "Pagination overflow"
                )

            try:

                with self.db:

                    self.db.executemany("""
                        INSERT INTO assets
                        VALUES (
                            ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?
                        )
                    """, rows)

                    self.db.execute("""
                        INSERT INTO pages (
                            offset, ids, count
                        )
                        VALUES (?, ?, ?)
                    """, (
                        offset,
                        self.signature(rows),
                        len(rows),
                    ))

                    self.db.execute("""
                        UPDATE scan
                        SET next_offset = ?,
                            expected_count = ?,
                            completed = ?,
                            updated_at = ?
                        WHERE id=1
                    """, (
                        next_offset,
                        total,
                        completed,
                        now(),
                    ))

            except sqlite3.IntegrityError as exc:

                raise ProtocolError(
                    "Duplicate asset or page"
                ) from exc

            processed += 1

            notify_progress(on_progress, next_offset, total)

            print(
                f"Offset={next_offset}/{total} "
                f"Progress={100 * next_offset / max(total, 1):.2f}%",
                flush=True
            )

            if completed:

                count = self.db.execute("""
                    SELECT COUNT(*) FROM assets
                """).fetchone()[0]

                if count != total:
                    raise ProtocolError(
                        "Final count mismatch"
                    )

                return self.state()

            time.sleep(self.delay)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
