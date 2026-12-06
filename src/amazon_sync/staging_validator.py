import re

from .exceptions import ProtocolError


def require(condition, message):

    if not condition:
        raise ProtocolError(message)


def validate_checkpoint(db):

    integrity = db.execute(
        "PRAGMA integrity_check"
    ).fetchall()

    require(
        len(integrity) == 1
        and integrity[0][0] == "ok",
        "Invalid SQLite integrity"
    )

    states = db.execute("""
        SELECT id, next_offset, expected_count,
               completed, page_size
        FROM scan
    """).fetchall()

    require(
        len(states) == 1,
        "Invalid scan state count"
    )

    sid, offset, expected, completed, page_size = (
        states[0]
    )

    require(sid == 1, "Invalid scan ID")

    require(
        type(page_size) is int
        and 1 <= page_size <= 200,
        "Invalid page size"
    )

    require(
        type(offset) is int and offset >= 0,
        "Invalid checkpoint offset"
    )

    require(
        completed in (0, 1),
        "Invalid completion flag"
    )

    assets = db.execute("""
        SELECT COUNT(*) FROM assets
    """).fetchone()[0]

    pages = db.execute("""
        SELECT offset, ids, count
        FROM pages
        ORDER BY offset
    """).fetchall()

    invalid = db.execute("""
        SELECT COUNT(*)
        FROM assets
        WHERE amazon_id IS NULL
           OR typeof(amazon_id) != 'text'
           OR length(trim(amazon_id)) = 0
           OR md5 IS NULL
           OR length(md5) != 32
           OR lower(md5) GLOB '*[^0-9a-f]*'
           OR size IS NULL
           OR typeof(size) != 'integer'
           OR size < 0
    """).fetchone()[0]

    require(
        invalid == 0,
        "Invalid asset metadata"
    )

    if expected is None:

        require(
            offset == 0
            and assets == 0
            and not pages
            and completed == 0,
            "Invalid initial checkpoint"
        )

        status = "INITIAL"

    else:

        require(
            type(expected) is int
            and expected >= 0,
            "Invalid expected count"
        )

        require(
            offset <= expected,
            "Checkpoint exceeds expected count"
        )

        require(
            assets == offset,
            "Asset count mismatch"
        )

        require(
            bool(pages),
            "Missing pages"
        )

        cursor = 0

        for page_offset, signature, count in pages:

            require(
                page_offset == cursor,
                "Page discontinuity"
            )

            require(
                isinstance(signature, str)
                and re.fullmatch(
                    r"[a-f0-9]{64}", signature
                ),
                "Invalid page signature"
            )

            require(
                type(count) is int
                and count == min(
                    page_size, expected - cursor
                ),
                "Invalid page count"
            )

            require(
                count > 0
                or (
                    expected == 0
                    and len(pages) == 1
                ),
                "Unexpected empty page"
            )

            cursor += count

        require(
            cursor == offset,
            "Page total mismatch"
        )

        require(
            bool(completed) == (offset == expected),
            "Inconsistent completion flag"
        )

        status = (
            "EMPTY" if expected == 0
            else "COMPLETE" if completed
            else "PARTIAL"
        )

    return {
        "integrity": "ok",
        "structure_valid": True,
        "status": status,
        "assets": assets,
        "pages": len(pages),
        "page_size": page_size,
        "next_offset": offset,
        "expected_count": expected,
        "remaining": (
            expected - offset
            if expected is not None
            else None
        ),
        "remote_revalidated": False,
        "qualified_for_absence": False,
    }
