import sqlite3

from pathlib import Path
from contextlib import ExitStack, closing
from datetime import datetime, timezone

from .account_identity import load_anchor
from .download_manager import execution_lock
from .evidence_validator import (
    verify_evidence,
    parse_timestamp,
    MAX_EVIDENCE_AGE,
    MAX_STAGING_AGE,
)
from .inventory_history import record_publication
from .inventory_publisher import InventoryPublisher, COLUMNS
from .inventory_qualification import require, inspect_snapshot
from .qualification_history import verify_latest_attempt


def open_db(stack, path, execute=False):

    mode = "rw" if execute else "ro"

    db = stack.enter_context(closing(sqlite3.connect(
        Path(path).resolve().as_uri() + f"?mode={mode}",
        uri=True,
    )))

    if execute:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
    else:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")

    require(
        db.execute("PRAGMA integrity_check").fetchall()
        == [("ok",)],
        "Database integrity failure",
    )

    return db


def inventory_rows(db):

    return {
        row[0]: tuple(row[1:])
        for row in db.execute("""
            SELECT amazon_id, filename, md5, size,
                   mime_type, created_date,
                   modified_date, capture_date
            FROM assets
        """)
    }


class QualifiedInventoryPublisher(InventoryPublisher):

    def publish(
        self,
        *,
        evidence,
        anchor_path,
        history_path,
        execute=False,
    ):

        with execution_lock(
            self.reference.parent / "inventory.lock"
        ):

            anchor = load_anchor(anchor_path)

            with ExitStack() as stack:

                reference = open_db(
                    stack, self.reference, execute
                )

                staging = open_db(stack, self.staging)
                history = open_db(stack, history_path)

                verify_latest_attempt(history, evidence)

                verify_evidence(
                    evidence,
                    reference,
                    staging,
                    anchor["account_fingerprint"],
                )

                require(
                    evidence["owner_fingerprint"]
                    == anchor["owner_fingerprint"],
                    "Pinned owner mismatch",
                )

                old = inventory_rows(reference)
                new = inventory_rows(staging)

                added = new.keys() - old.keys()
                removed = old.keys() - new.keys()

                require(
                    not removed,
                    "Removed assets forbidden",
                )

                require(
                    all(old[aid] == new[aid] for aid in old),
                    "Changed assets forbidden",
                )

                report = {
                    "reference_count": len(old),
                    "staging_count": len(new),
                    "added": len(added),
                    "removed": 0,
                    "unchanged": len(old),
                    "evidence_id": evidence["evidence_id"],
                    "attempt_id": evidence["attempt_id"],
                    "published": False,
                    "qualified_for_absence": False,
                    "backup": None,
                }

                # Simulation : retour sans publication. Mode
                # effectif : la transaction se poursuit meme sans
                # ajout (D36), afin de publier un inventaire
                # qualifie NO_CHANGE.
                if not execute:
                    return report

                backup = self.backup()

                backup_db = open_db(stack, backup)

                require(
                    inspect_snapshot(backup_db)["digest"]
                    == evidence["reference_digest"],
                    "Backup digest mismatch",
                )

                report["backup"] = str(backup)

                # Insertion des nouveaux objets uniquement.
                # Aucun DELETE, aucun UPDATE des assets existants.

                reference.executemany(
                    f"""
                    INSERT INTO assets ({COLUMNS})
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        tuple(row)
                        for row in staging.execute(
                            f"SELECT {COLUMNS} FROM assets"
                        )
                        if row[0] in added
                    ),
                )

                require(
                    inventory_rows(reference) == new,
                    "Final inventory mismatch",
                )

                state = staging.execute("""
                    SELECT started_at, updated_at,
                           expected_count
                    FROM scan WHERE id=1
                """).fetchone()

                cursor = reference.execute("""
                    UPDATE scan_state
                    SET next_offset=?,
                        expected_count=?,
                        started_at=?,
                        updated_at=?,
                        completed=1
                    WHERE id=1
                """, (
                    state[2], state[2],
                    state[0], state[1],
                ))

                require(
                    cursor.rowcount == 1,
                    "Reference checkpoint missing",
                )

                current = datetime.now(timezone.utc)

                evidence_age = (
                    current - parse_timestamp(
                        evidence["started_at"]
                    )
                ).total_seconds()

                staging_age = (
                    current - parse_timestamp(state[0])
                ).total_seconds()

                require(
                    0 <= evidence_age <= MAX_EVIDENCE_AGE
                    and 0 <= staging_age <= MAX_STAGING_AGE,
                    "Publication evidence expired",
                )

                publication_id = record_publication(
                    reference,
                    kind="FULL",
                    started_at=state[0],
                    finished_at=state[1],
                    previous_count=len(old),
                    new_count=len(new),
                    observed_count=state[2],
                    report=report | {"published": True},
                )

                published_at = reference.execute(
                    "SELECT published_at FROM publication_history "
                    "WHERE publication_id=?",
                    (publication_id,),
                ).fetchone()[0]

                reference.commit()

                report["published"] = True
                report["publication_id"] = publication_id
                report["published_at"] = published_at

                return report
