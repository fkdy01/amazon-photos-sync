import json
import sqlite3

from pathlib import Path
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

from .inventory_comparator import InventoryComparator
from .exceptions import ProtocolError
from .inventory_manager import now
from .inventory_history import record_publication


COLUMNS = """
amazon_id, filename, md5, size,
mime_type, created_date, modified_date,
capture_date, raw_json, indexed_at
"""


class InventoryPublisher:

    def __init__(
        self,
        reference,
        staging,
        backup_dir,
        max_age_hours=24,
    ):

        self.reference = Path(reference).resolve()
        self.staging = Path(staging).resolve()
        self.backup_dir = Path(backup_dir).resolve()
        self.max_age_hours = max_age_hours

        if max_age_hours <= 0:
            raise ValueError("Invalid maximum age")

        if self.reference == self.staging:
            raise ValueError("Identical databases")

    def validate_staging(self, db):

        state = db.execute("""
            SELECT *
            FROM staging.scan
            WHERE id=1
        """).fetchone()

        if not state or state["completed"] != 1:
            raise ProtocolError(
                "Staging incomplete"
            )

        try:

            started = datetime.fromisoformat(
                state["started_at"]
            )

            updated = datetime.fromisoformat(
                state["updated_at"]
            )

            current = datetime.now(timezone.utc)

            age = (
                current - started
            ).total_seconds() / 3600

            if (
                started > updated
                or updated > current
                or age > self.max_age_hours
            ):
                raise ProtocolError(
                    "Staging expired or invalid dates"
                )

        except (ValueError, TypeError) as exc:

            raise ProtocolError(
                "Invalid staging timestamps"
            ) from exc

        count = db.execute("""
            SELECT COUNT(*)
            FROM staging.assets
        """).fetchone()[0]

        if (
            count != state["expected_count"]
            or count != state["next_offset"]
        ):
            raise ProtocolError(
                "Staging count mismatch"
            )

        if count == 0:
            raise ProtocolError(
                "Empty staging refused"
            )

        invalid = db.execute("""
            SELECT COUNT(*)
            FROM staging.assets
            WHERE amazon_id IS NULL
               OR md5 IS NULL
               OR length(md5) != 32
               OR LOWER(md5) GLOB '*[^0-9a-f]*'
               OR size IS NULL
               OR typeof(size) != 'integer'
               OR size < 0
        """).fetchone()[0]

        if invalid:
            raise ProtocolError(
                "Invalid staging metadata"
            )

        for schema in ("main", "staging"):

            result = db.execute(
                f"PRAGMA {schema}.integrity_check"
            ).fetchall()

            if (
                len(result) != 1
                or result[0][0] != "ok"
            ):
                raise ProtocolError(
                    f"Invalid integrity: {schema}"
                )

        return dict(state)

    def backup(self):

        self.backup_dir.mkdir(
            parents=True,
            exist_ok=True,
            mode=0o700,
        )

        stamp = datetime.now(timezone.utc).strftime(
            "%Y%m%d-%H%M%S"
        )

        target = self.backup_dir / (
            f"amazon-{stamp}-{uuid4().hex[:8]}.db"
        )

        target.touch(mode=0o600, exist_ok=False)

        with closing(sqlite3.connect(
            self.reference.as_uri() + "?mode=ro",
            uri=True,
        )) as source:

            with closing(sqlite3.connect(
                target
            )) as destination:

                source.backup(destination)

                result = destination.execute(
                    "PRAGMA integrity_check"
                ).fetchone()[0]

                if result != "ok":
                    raise ProtocolError(
                        "Invalid backup"
                    )

        return target

    def publish(
        self,
        *,
        execute=False,
        allow_removed=False,
    ):

        comparator = InventoryComparator(
            self.reference,
            self.staging,
        )

        report = comparator.compare()

        report["published"] = False
        report["backup"] = None

        if not report["scan_completed"]:

            report["blocked_reason"] = (
                "Staging incomplete"
            )

            return report

        mode = "rw" if execute else "ro"

        with closing(sqlite3.connect(
            self.reference.as_uri()
            + f"?mode={mode}",
            uri=True,
        )) as db:

            db.row_factory = sqlite3.Row

            db.execute("""
                ATTACH DATABASE ? AS staging
            """, (
                self.staging.as_uri() + "?mode=ro",
            ))

            if not execute:
                db.execute("PRAGMA query_only=ON")

            db.execute(
                "BEGIN IMMEDIATE"
                if execute else "BEGIN"
            )

            try:

                state = self.validate_staging(db)

                removed = db.execute("""
                    SELECT COUNT(*)
                    FROM main.assets a
                    LEFT JOIN staging.assets s
                        ON a.amazon_id = s.amazon_id
                    WHERE s.amazon_id IS NULL
                """).fetchone()[0]

                if removed != report["removed"]:

                    raise ProtocolError(
                        "Comparison changed"
                    )

                if removed and not allow_removed:

                    report["blocked_reason"] = (
                        "Explicit removal approval required"
                    )

                    return report

                report["validated"] = True

                if not execute:
                    return report

                backup = self.backup()

                report["backup"] = str(backup)

                db.execute("""
                    CREATE TABLE IF NOT EXISTS
                    inventory_history (
                        id INTEGER PRIMARY KEY,
                        published_at TEXT NOT NULL,
                        scan_started_at TEXT NOT NULL,
                        scan_completed_at TEXT NOT NULL,
                        previous_count INTEGER NOT NULL,
                        new_count INTEGER NOT NULL,
                        backup_path TEXT NOT NULL,
                        report_json TEXT NOT NULL
                    )
                """)

                # Remplacement transactionnel des
                # metadonnees uniquement.

                db.execute(
                    "DELETE FROM main.assets"
                )

                db.execute(f"""
                    INSERT INTO main.assets (
                        {COLUMNS}
                    )
                    SELECT {COLUMNS}
                    FROM staging.assets
                """)

                final_count = db.execute("""
                    SELECT COUNT(*)
                    FROM main.assets
                """).fetchone()[0]

                if final_count != state["expected_count"]:

                    raise ProtocolError(
                        "Final publication count mismatch"
                    )

                history_report = report | {
                    "published": True
                }

                db.execute("""
                    INSERT INTO inventory_history (
                        published_at,
                        scan_started_at,
                        scan_completed_at,
                        previous_count,
                        new_count,
                        backup_path,
                        report_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    now(),
                    state["started_at"],
                    state["updated_at"],
                    report["reference_count"],
                    final_count,
                    str(backup),
                    json.dumps(history_report),
                ))

                publication_id = record_publication(
                    db,
                    kind="FULL",
                    started_at=state["started_at"],
                    finished_at=state["updated_at"],
                    previous_count=report["reference_count"],
                    new_count=final_count,
                    observed_count=state["expected_count"],
                    report=history_report,
                )

                db.commit()

                report["published"] = True
                report["publication_id"] = publication_id
                report["qualified_for_absence"] = False

                return report

            finally:

                if db.in_transaction:
                    db.rollback()
