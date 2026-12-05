import sqlite3

from pathlib import Path
from contextlib import closing

from .exceptions import ProtocolError


class InventoryComparator:

    def __init__(self, reference, staging):

        self.reference = Path(reference).resolve()
        self.staging = Path(staging).resolve()

        if self.reference == self.staging:
            raise ValueError("Identical databases")

    def compare(self):

        reference_uri = (
            self.reference.as_uri() + "?mode=ro"
        )

        staging_uri = (
            self.staging.as_uri() + "?mode=ro"
        )

        with closing(sqlite3.connect(
            reference_uri,
            uri=True
        )) as db:

            db.row_factory = sqlite3.Row

            db.execute(
                "ATTACH DATABASE ? AS staging",
                (staging_uri,)
            )

            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")

            state = db.execute("""
                SELECT *
                FROM staging.scan
                WHERE id=1
            """).fetchone()

            if not state:
                raise ProtocolError(
                    "Missing staging state"
                )

            def scalar(sql):
                return db.execute(sql).fetchone()[0]

            reference_count = scalar("""
                SELECT COUNT(*) FROM main.assets
            """)

            staging_count = scalar("""
                SELECT COUNT(*) FROM staging.assets
            """)

            expected = state["expected_count"]
            completed = bool(state["completed"])

            if staging_count != state["next_offset"]:
                raise ProtocolError(
                    "Staging checkpoint mismatch"
                )

            if (
                completed
                and staging_count != expected
            ):
                raise ProtocolError(
                    "Completed staging count mismatch"
                )

            if (
                expected is not None
                and staging_count > expected
            ):
                raise ProtocolError(
                    "Staging count overflow"
                )

            added = scalar("""
                SELECT COUNT(*)
                FROM staging.assets s
                LEFT JOIN main.assets a
                    ON a.amazon_id = s.amazon_id
                WHERE a.amazon_id IS NULL
            """)

            content_changed = scalar("""
                SELECT COUNT(*)
                FROM staging.assets s
                JOIN main.assets a
                    ON a.amazon_id = s.amazon_id
                WHERE
                    LOWER(a.md5) IS NOT LOWER(s.md5)
                    OR a.size IS NOT s.size
            """)

            metadata_changed = scalar("""
                SELECT COUNT(*)
                FROM staging.assets s
                JOIN main.assets a
                    ON a.amazon_id = s.amazon_id
                WHERE
                    LOWER(a.md5) IS LOWER(s.md5)
                    AND a.size IS s.size
                    AND (
                        a.filename IS NOT s.filename
                        OR a.mime_type IS NOT s.mime_type
                        OR a.created_date IS NOT s.created_date
                        OR a.modified_date IS NOT s.modified_date
                        OR a.capture_date IS NOT s.capture_date
                    )
            """)

            unchanged = (
                staging_count
                - added
                - content_changed
                - metadata_changed
            )

            removed = None

            if completed:

                removed = scalar("""
                    SELECT COUNT(*)
                    FROM main.assets a
                    LEFT JOIN staging.assets s
                        ON a.amazon_id = s.amazon_id
                    WHERE s.amazon_id IS NULL
                """)

            return {
                "reference_count": reference_count,
                "staging_count": staging_count,
                "remote_expected": expected,
                "scan_completed": completed,
                "added": added,
                "removed": removed,
                "content_changed": content_changed,
                "metadata_changed": metadata_changed,
                "unchanged": unchanged,
                "unexamined_reference": (
                    reference_count
                    - staging_count
                    + added
                    if not completed
                    else 0
                ),
                "publication_eligible": completed,
            }
