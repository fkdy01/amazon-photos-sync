import time

from .inventory_manager import InventoryManager, now
from .full_inventory import FullInventoryManager
from .staging_validator import validate_checkpoint
from .exceptions import ProtocolError
from .progress import notify_progress


class RemoteRevalidator:

    def __init__(self, client, db, delay=1):

        self.client = client
        self.db = db
        self.delay = delay

    def validate(self, order_independent=False, *, on_progress=None):

        started_at = now()
        started = time.monotonic()

        report = validate_checkpoint(self.db)

        if report["status"] not in (
            "PARTIAL", "COMPLETE"
        ):
            raise ProtocolError(
                "No non-empty staging to validate"
            )

        if (
            order_independent
            and report["status"] != "COMPLETE"
        ):
            raise ProtocolError(
                "Global validation requires complete staging"
            )

        self.client.authenticate()

        expected = report["expected_count"]
        page_size = report["page_size"]

        seen = set()
        validated_pages = 0
        signature_mismatches = 0

        pages = self.db.execute("""
            SELECT offset, ids, count
            FROM pages
            ORDER BY offset
        """).fetchall()

        for offset, signature, count in pages:

            for attempt in range(3):

                result = self.client.search(
                    offset=offset,
                    limit=page_size,
                )

                if int(result["count"]) != expected:
                    raise ProtocolError(
                        "Remote count changed"
                    )

                rows = [
                    InventoryManager.normalize(item)
                    for item in result["data"]
                ]

                if len(rows) != count:
                    raise ProtocolError(
                        f"Page length changed: {offset}"
                    )

                if not order_independent:
                    break

                ids = [row[0] for row in rows]

                duplicate = (
                    len(ids) != len(set(ids))
                    or bool(seen.intersection(ids))
                )

                if not duplicate:
                    break

                if attempt == 2:
                    raise ProtocolError(
                        "Duplicate remote asset"
                    )

                print(
                    f"Duplicate page at offset={offset}; "
                    f"retry={attempt + 1}/2",
                    flush=True,
                )

                time.sleep(self.delay)

            if FullInventoryManager.signature(
                rows
            ) != signature:

                signature_mismatches += 1

                if not order_independent:

                    raise ProtocolError(
                        f"Page signature changed: {offset}"
                    )

                print(
                    f"Page signature differs: {offset} "
                    "(global comparison continues)",
                    flush=True
                )

            for row in rows:

                aid = row[0]

                if aid in seen:

                    raise ProtocolError(
                        "Duplicate remote asset"
                    )

                seen.add(aid)

                cached = self.db.execute("""
                    SELECT amazon_id,
                           filename,
                           md5,
                           size,
                           mime_type,
                           created_date,
                           modified_date,
                           capture_date
                    FROM assets
                    WHERE amazon_id=?
                """, (aid,)).fetchone()

                if (
                    cached is None
                    or tuple(cached) != row[:8]
                ):

                    raise ProtocolError(
                        "Staging metadata mismatch"
                    )

            validated_pages += 1

            notify_progress(on_progress, len(seen), report["assets"])

            print(
                f"Pages={validated_pages}/{len(pages)} "
                f"Assets={len(seen)}/{report['assets']}",
                flush=True
            )

            if validated_pages < len(pages):
                time.sleep(self.delay)

        if len(seen) != report["assets"]:

            raise ProtocolError(
                "Validation coverage mismatch"
            )

        return report | {
            "validation_mode": (
                "GLOBAL"
                if order_independent
                else "STRICT"
            ),
            "signature_mismatches": signature_mismatches,
            "validated_pages": validated_pages,
            "validated_assets": len(seen),
            "remote_revalidated": True,
            "full_remote_revalidated": (
                report["status"] == "COMPLETE"
            ),
            "qualified_for_absence": False,
            "validation_started_at": started_at,
            "validation_finished_at": now(),
            "duration_seconds": round(
                time.monotonic() - started, 2
            ),
        }
