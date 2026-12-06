import sqlite3

from contextlib import contextmanager, closing

from .inventory_qualification import (
    require,
    fingerprint,
    now,
)

from .exceptions import ProtocolError


SCHEMA = """
CREATE TABLE IF NOT EXISTS qualification_attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK (
        status IN (
            'RUNNING',
            'SUCCESS',
            'FAILED',
            'INTERRUPTED'
        )
    ),
    evidence_id TEXT UNIQUE,
    evidence_digest TEXT,
    error_type TEXT
)
"""


def begin_attempt(db):

    with db:

        db.execute(SCHEMA)

        cursor = db.execute("""
            INSERT INTO qualification_attempts
                (started_at, status)
            VALUES (?, 'RUNNING')
        """, (now(),))

        return cursor.lastrowid


def finish_attempt(
    db,
    attempt_id,
    status,
    evidence_id=None,
    evidence_digest=None,
    error_type=None,
):

    with db:

        cursor = db.execute("""
            UPDATE qualification_attempts
            SET finished_at=?,
                status=?,
                evidence_id=?,
                evidence_digest=?,
                error_type=?
            WHERE attempt_id=?
              AND status='RUNNING'
        """, (
            now(),
            status,
            evidence_id,
            evidence_digest,
            error_type,
            attempt_id,
        ))

        require(
            cursor.rowcount == 1,
            "Invalid attempt transition"
        )


class QualificationAttempt:

    def __init__(self, attempt_id):

        self.attempt_id = attempt_id
        self.evidence_id = None
        self.evidence_digest = None

    def complete(self, evidence):

        require(
            self.evidence_id is None,
            "Attempt already completed"
        )

        require(
            evidence.get("attempt_id") == self.attempt_id,
            "Evidence attempt mismatch"
        )

        require(
            isinstance(evidence.get("evidence_id"), str)
            and bool(evidence["evidence_id"]),
            "Missing evidence ID"
        )

        self.evidence_digest = fingerprint(evidence)
        self.evidence_id = evidence["evidence_id"]


@contextmanager
def qualification_attempt(path):

    with closing(sqlite3.connect(path)) as db:

        db.execute("PRAGMA synchronous=FULL")

        attempt = QualificationAttempt(
            begin_attempt(db)
        )

        try:

            yield attempt

            require(
                attempt.evidence_id is not None,
                "Qualification completed without evidence"
            )

        except BaseException as exc:

            status = (
                "INTERRUPTED"
                if isinstance(
                    exc, (KeyboardInterrupt, SystemExit)
                )
                else "FAILED"
            )

            try:

                finish_attempt(
                    db,
                    attempt.attempt_id,
                    status,
                    error_type=type(exc).__name__,
                )

            except Exception:
                exc.add_note(
                    "Unable to record attempt failure"
                )

            raise

        else:

            finish_attempt(
                db,
                attempt.attempt_id,
                "SUCCESS",
                evidence_id=attempt.evidence_id,
                evidence_digest=attempt.evidence_digest,
            )


def verify_latest_attempt(db, evidence):

    require(
        type(evidence.get("attempt_id")) is int,
        "Evidence has no registered attempt"
    )

    try:

        row = db.execute("""
            SELECT attempt_id, status,
                   evidence_id, evidence_digest
            FROM qualification_attempts
            ORDER BY attempt_id DESC
            LIMIT 1
        """).fetchone()

    except sqlite3.Error:

        raise ProtocolError(
            "Attempt history unavailable"
        ) from None

    require(
        row is not None,
        "No registered qualification"
    )

    require(
        row[1] == "SUCCESS",
        "Latest qualification unsuccessful"
    )

    require(
        row[0] == evidence["attempt_id"],
        "Evidence superseded by newer attempt"
    )

    require(
        row[2] == evidence.get("evidence_id"),
        "Evidence ID mismatch"
    )

    require(
        row[3] == fingerprint(evidence),
        "Evidence record digest mismatch"
    )

    return {
        "attempt_id": row[0],
        "latest_attempt_verified": True,
    }
