import json
import re
import time

from datetime import datetime, timezone

from .exceptions import ProtocolError
from .inventory_history import record_publication


def now():
    return datetime.now(timezone.utc).isoformat()


class InventoryManager:

    def __init__(
        self,
        client,
        db,
        page_size=200,
        overlap_pages=3,
        delay=1,
    ):

        if not 1 <= page_size <= 200:
            raise ValueError("Invalid page size")

        if overlap_pages < 1:
            raise ValueError("Invalid overlap")

        self.client = client
        self.db = db
        self.page_size = page_size
        self.overlap_pages = overlap_pages
        self.delay = delay

    @staticmethod
    def normalize(item):

        cp = item.get("contentProperties") or {}
        image = cp.get("image") or {}

        aid = item.get("id")
        md5 = str(cp.get("md5") or "").lower()
        size = cp.get("size")

        if (
            not aid
            or not re.fullmatch(r"[a-f0-9]{32}", md5)
            or not isinstance(size, int)
            or size < 0
        ):
            raise ProtocolError(
                "Invalid asset metadata"
            )

        return (
            aid,
            item.get("name"),
            md5,
            size,
            cp.get("contentType"),
            item.get("createdDate"),
            item.get("modifiedDate"),
            image.get("dateTimeOriginal"),
            json.dumps(item, ensure_ascii=False),
            now(),
        )

    def refresh(
        self,
        *,
        execute=False,
        max_pages=50,
    ):

        started_at = now()

        self.client.authenticate()

        known = {
            row[0]: tuple(row[1:])
            for row in self.db.execute("""
                SELECT amazon_id,
                       LOWER(md5),
                       size,
                       filename,
                       modified_date
                FROM assets
            """)
        }

        local_count = len(known)

        changes = {}
        seen = set()

        offset = 0
        stable_pages = 0
        expected = None
        pages = 0

        completed = False

        while pages < max_pages:

            result = self.client.search(
                offset=offset,
                limit=self.page_size,
            )

            total = int(result["count"])
            items = result["data"]

            if expected is None:
                expected = total

            if total != expected:
                raise ProtocolError(
                    "Remote inventory changed during scan"
                )

            if not items:

                if offset < expected:
                    raise ProtocolError(
                        "Unexpected empty page"
                    )

                completed = True
                break

            page_changes = 0

            for item in items:

                row = self.normalize(item)
                aid = row[0]

                if aid in seen:
                    raise ProtocolError(
                        "Duplicate ID during pagination"
                    )

                seen.add(aid)

                signature = (
                    row[2],
                    row[3],
                    row[1],
                    row[6],
                )

                if known.get(aid) != signature:

                    changes[aid] = row
                    page_changes += 1

            offset += len(items)
            pages += 1

            if offset > expected:
                raise ProtocolError(
                    "Pagination count exceeded"
                )

            stable_pages = (
                stable_pages + 1
                if page_changes == 0
                else 0
            )

            print(
                f"Page={pages} "
                f"Offset={offset}/{expected} "
                f"Changes={page_changes} "
                f"Stable={stable_pages}",
                flush=True
            )

            if (
                stable_pages >= self.overlap_pages
                or offset == expected
            ):
                completed = True
                break

            time.sleep(self.delay)

        finished_at = now()

        added = sum(
            aid not in known
            for aid in changes
        )

        updated = len(changes) - added

        projected_count = local_count + added

        count_matches = projected_count == expected

        result = {
            "pages": pages,
            "scanned": len(seen),
            "local_before": local_count,
            "remote_count": expected,
            "added": added,
            "updated": updated,
            "local_projected": projected_count,
            "count_matches": count_matches,
            "scan_completed": completed,
            "published": False,
        }

        if not completed:
            result["warning"] = "Page limit reached"
            return result

        if not count_matches:
            result["warning"] = (
                "Full inventory required"
            )
            return result

        if execute:

            with self.db:

                self.db.execute("BEGIN IMMEDIATE")

                self.db.executemany("""
                    INSERT INTO assets (
                        amazon_id,
                        filename,
                        md5,
                        size,
                        mime_type,
                        created_date,
                        modified_date,
                        capture_date,
                        raw_json,
                        indexed_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(amazon_id) DO UPDATE SET
                        filename = excluded.filename,
                        md5 = excluded.md5,
                        size = excluded.size,
                        mime_type = excluded.mime_type,
                        created_date = excluded.created_date,
                        modified_date = excluded.modified_date,
                        capture_date = excluded.capture_date,
                        raw_json = excluded.raw_json,
                        indexed_at = excluded.indexed_at
                """, changes.values())

                final_count = self.db.execute(
                    "SELECT COUNT(*) FROM assets"
                ).fetchone()[0]

                if final_count != projected_count:
                    raise ProtocolError(
                        "Publication count mismatch"
                    )

                publication_id = record_publication(
                    self.db,
                    kind="INCREMENTAL",
                    started_at=started_at,
                    finished_at=finished_at,
                    previous_count=local_count,
                    new_count=final_count,
                    observed_count=len(seen),
                    report=result | {"published": True},
                )

            result["published"] = True
            result["publication_id"] = publication_id
            result["qualified_for_absence"] = False

        return result
