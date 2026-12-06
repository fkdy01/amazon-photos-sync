import json

from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc).isoformat()


def record_publication(
    db,
    *,
    kind,
    started_at,
    finished_at,
    previous_count,
    new_count,
    observed_count,
    report,
):

    if not db.in_transaction:
        raise RuntimeError(
            "Publication transaction required"
        )

    db.execute("""
        CREATE TABLE IF NOT EXISTS
        publication_history (
            publication_id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL CHECK(
                kind IN ('INCREMENTAL', 'FULL')
            ),
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            published_at TEXT NOT NULL,
            previous_count INTEGER NOT NULL,
            new_count INTEGER NOT NULL,
            observed_count INTEGER NOT NULL,
            qualified_for_absence INTEGER NOT NULL
                DEFAULT 0,
            report_json TEXT NOT NULL
        )
    """)

    cursor = db.execute("""
        INSERT INTO publication_history (
            kind,
            started_at,
            finished_at,
            published_at,
            previous_count,
            new_count,
            observed_count,
            report_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        kind,
        started_at,
        finished_at,
        now(),
        previous_count,
        new_count,
        observed_count,
        json.dumps(report),
    ))

    return cursor.lastrowid
