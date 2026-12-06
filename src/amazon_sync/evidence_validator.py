from datetime import datetime, timezone

from .exceptions import ProtocolError
from .inventory_qualification import (
    require,
    fingerprint,
    inspect_snapshot,
    checkpoint_digest,
)
from .staging_validator import validate_checkpoint


SCOPE = {
    "origin": "https://www.amazon.fr",
    "filters": "type:(PHOTOS OR VIDEOS)",
    "searchContext": "customer",
}

MAX_EVIDENCE_AGE = 3600
MAX_STAGING_AGE = 86400


def parse_timestamp(value):

    try:

        result = datetime.fromisoformat(value)

        if result.utcoffset() is None:
            raise ValueError()

        return result.astimezone(timezone.utc)

    except (ValueError, TypeError):

        raise ProtocolError(
            "Invalid evidence timestamp"
        ) from None


def verify_evidence(
    evidence,
    reference_db,
    staging_db,
    expected_account,
    current_time=None,
):

    require(
        isinstance(evidence, dict),
        "Invalid evidence"
    )

    require(
        type(evidence.get("evidence_version")) is int
        and evidence["evidence_version"] == 1,
        "Unsupported evidence version"
    )

    require(
        evidence.get("scope") == SCOPE,
        "Evidence scope mismatch"
    )

    require(
        evidence.get("identity_verified") is True,
        "Identity not verified"
    )

    require(
        isinstance(expected_account, str)
        and len(expected_account) == 64
        and evidence.get("account_fingerprint")
            == expected_account,
        "Account fingerprint mismatch"
    )

    validation = evidence.get("validation")

    require(
        isinstance(validation, dict),
        "Missing validation report"
    )

    require(
        validation.get("integrity") == "ok"
        and validation.get("structure_valid") is True
        and validation.get("status") == "COMPLETE"
        and validation.get("validation_mode") == "GLOBAL"
        and validation.get("remote_revalidated") is True
        and validation.get("full_remote_revalidated") is True,
        "Incomplete validation evidence"
    )

    require(
        reference_db.in_transaction
        and staging_db.in_transaction,
        "Read transactions required"
    )

    checkpoint = validate_checkpoint(staging_db)

    require(
        checkpoint["status"] == "COMPLETE",
        "Complete staging required"
    )

    reference = inspect_snapshot(reference_db)
    staging = inspect_snapshot(staging_db)

    require(
        reference["owner"] == staging["owner"]
        and fingerprint(reference["owner"])
            == evidence.get("owner_fingerprint"),
        "Owner fingerprint mismatch"
    )

    require(
        reference["digest"]
            == evidence.get("reference_digest"),
        "Reference digest mismatch"
    )

    require(
        staging["digest"]
            == evidence.get("staging_digest"),
        "Staging digest mismatch"
    )

    require(
        checkpoint_digest(staging_db)
            == evidence.get("checkpoint_digest"),
        "Checkpoint digest mismatch"
    )

    require(
        reference["assets"]
            == evidence.get("reference_assets")
        and staging["assets"]
            == evidence.get("staging_assets")
        and staging["assets"]
            == validation.get("validated_assets")
        and staging["assets"]
            == checkpoint["expected_count"]
        and checkpoint["pages"]
            == validation.get("validated_pages"),
        "Evidence count mismatch"
    )

    now = current_time or datetime.now(timezone.utc)

    started = parse_timestamp(
        evidence.get("started_at")
    )

    finished = parse_timestamp(
        evidence.get("finished_at")
    )

    remote_started = parse_timestamp(
        validation.get("validation_started_at")
    )

    remote_finished = parse_timestamp(
        validation.get("validation_finished_at")
    )

    scan = staging_db.execute("""
        SELECT started_at, updated_at
        FROM scan WHERE id=1
    """).fetchone()

    scan_started = parse_timestamp(scan[0])
    scan_finished = parse_timestamp(scan[1])

    require(
        scan_started <= scan_finished
        <= started <= remote_started
        <= remote_finished <= finished <= now,
        "Inconsistent evidence chronology"
    )

    evidence_age = (now - started).total_seconds()
    staging_age = (now - scan_started).total_seconds()

    require(
        evidence_age <= MAX_EVIDENCE_AGE,
        "Evidence expired"
    )

    require(
        staging_age <= MAX_STAGING_AGE,
        "Staging expired"
    )

    return {
        "evidence_id": evidence.get("evidence_id"),
        "evidence_verified": True,
        "identity_verified": True,
        "digests_verified": True,
        "freshness_verified": True,
        "assets": staging["assets"],
        "evidence_age_seconds": round(evidence_age, 2),
        "staging_age_seconds": round(staging_age, 2),
        "publication_authorized": False,
        "qualified_for_absence": False,
    }
