import sqlite3
import sys

from pathlib import Path
from contextlib import closing

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.exceptions import ProtocolError

from amazon_sync.qualification_history import (
    begin_attempt,
    qualification_attempt,
    verify_latest_attempt,
)


def successful_attempt(path):

    with qualification_attempt(path) as attempt:

        evidence = {
            "attempt_id": attempt.attempt_id,
            "evidence_id": f"proof-{attempt.attempt_id}",
        }

        attempt.complete(evidence)

    return evidence


def verify(path, evidence):

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
    )) as db:

        return verify_latest_attempt(db, evidence)


def latest_status(path):

    with closing(sqlite3.connect(path)) as db:

        return db.execute("""
            SELECT status
            FROM qualification_attempts
            ORDER BY attempt_id DESC
            LIMIT 1
        """).fetchone()[0]


def test_220_successful_attempt(tmp_path):

    path = tmp_path / "history.db"

    evidence = successful_attempt(path)

    assert latest_status(path) == "SUCCESS"
    assert verify(path, evidence)[
        "latest_attempt_verified"
    ]


def test_221_failure_invalidates_previous(tmp_path):

    path = tmp_path / "history.db"

    evidence = successful_attempt(path)

    with pytest.raises(RuntimeError):

        with qualification_attempt(path):
            raise RuntimeError("Simulated failure")

    assert latest_status(path) == "FAILED"

    with pytest.raises(
        ProtocolError,
        match="Latest qualification unsuccessful"
    ):

        verify(path, evidence)


def test_222_interruption_invalidates_previous(tmp_path):

    path = tmp_path / "history.db"

    evidence = successful_attempt(path)

    with pytest.raises(KeyboardInterrupt):

        with qualification_attempt(path):
            raise KeyboardInterrupt()

    assert latest_status(path) == "INTERRUPTED"

    with pytest.raises(ProtocolError):

        verify(path, evidence)


def test_223_running_attempt_blocks_publication(tmp_path):

    path = tmp_path / "history.db"

    evidence = successful_attempt(path)

    with closing(sqlite3.connect(path)) as db:

        begin_attempt(db)

    # Simulation d'un arret brutal :
    # RUNNING persiste sans transition finale.

    assert latest_status(path) == "RUNNING"

    with pytest.raises(ProtocolError):

        verify(path, evidence)


def test_224_new_success_supersedes_previous(tmp_path):

    path = tmp_path / "history.db"

    old = successful_attempt(path)
    new = successful_attempt(path)

    with pytest.raises(
        ProtocolError,
        match="Evidence superseded"
    ):

        verify(path, old)

    assert verify(path, new)[
        "latest_attempt_verified"
    ]


def test_225_modified_evidence_refused(tmp_path):

    path = tmp_path / "history.db"

    evidence = successful_attempt(path)

    evidence["modified"] = True

    with pytest.raises(
        ProtocolError,
        match="Evidence record digest mismatch"
    ):

        verify(path, evidence)


def test_226_legacy_evidence_refused(tmp_path):

    path = tmp_path / "history.db"

    evidence = successful_attempt(path)

    del evidence["attempt_id"]

    with pytest.raises(
        ProtocolError,
        match="Evidence has no registered attempt"
    ):

        verify(path, evidence)


def test_227_no_evidence_means_failure(tmp_path):

    path = tmp_path / "history.db"

    with pytest.raises(
        ProtocolError,
        match="Qualification completed without evidence"
    ):

        with qualification_attempt(path):
            pass

    assert latest_status(path) == "FAILED"


def test_228_missing_history_refused(tmp_path):

    path = tmp_path / "history.db"

    with closing(sqlite3.connect(path)) as db:

        with pytest.raises(
            ProtocolError,
            match="Attempt history unavailable"
        ):

            verify_latest_attempt(
                db,
                {"attempt_id": 1}
            )
