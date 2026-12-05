import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.inventory_comparator import (
    InventoryComparator,
)

from amazon_sync.exceptions import ProtocolError


SCHEMA = """
CREATE TABLE assets (
    amazon_id TEXT PRIMARY KEY,
    filename TEXT,
    md5 TEXT,
    size INTEGER,
    mime_type TEXT,
    created_date TEXT,
    modified_date TEXT,
    capture_date TEXT,
    raw_json TEXT,
    indexed_at TEXT
)
"""


def create_db(path, ids, staging=False):

    with sqlite3.connect(path) as db:

        db.execute(SCHEMA)

        for aid in ids:

            db.execute("""
                INSERT INTO assets
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                aid,
                aid + ".jpg",
                "a" * 32,
                100,
                "image/jpeg",
                "2026-12-05",
                "2026-12-05",
                None,
                "{}",
                "2026-12-05",
            ))

        if staging:

            db.execute("""
                CREATE TABLE scan (
                    id INTEGER PRIMARY KEY,
                    next_offset INTEGER,
                    expected_count INTEGER,
                    completed INTEGER
                )
            """)

            db.execute("""
                INSERT INTO scan
                VALUES (1, ?, ?, 1)
            """, (
                len(ids),
                len(ids),
            ))


@pytest.fixture
def env(tmp_path):

    reference = tmp_path / "amazon.db"
    staging = tmp_path / "staging.db"

    create_db(
        reference,
        ["A", "B", "C"]
    )

    create_db(
        staging,
        ["A", "B", "C"],
        staging=True
    )

    comparator = InventoryComparator(
        reference,
        staging
    )

    return reference, staging, comparator


def modify(path, sql):

    with sqlite3.connect(path) as db:
        db.execute(sql)


def test_65_identical(env):

    reference, staging, comparator = env

    result = comparator.compare()

    assert result["unchanged"] == 3
    assert result["added"] == 0
    assert result["removed"] == 0
    assert result["publication_eligible"]


def test_66_partial_scan(env):

    reference, staging, comparator = env

    modify(staging, """
        DELETE FROM assets
        WHERE amazon_id = 'C'
    """)

    modify(staging, """
        UPDATE scan
        SET completed=0, next_offset=2
    """)

    result = comparator.compare()

    assert result["removed"] is None
    assert result["unexamined_reference"] == 1
    assert not result["publication_eligible"]


def test_67_added(env):

    reference, staging, comparator = env

    modify(reference, """
        DELETE FROM assets
        WHERE amazon_id='C'
    """)

    result = comparator.compare()

    assert result["added"] == 1
    assert result["unchanged"] == 2


def test_68_removed(env):

    reference, staging, comparator = env

    modify(staging, """
        DELETE FROM assets
        WHERE amazon_id='C'
    """)

    modify(staging, """
        UPDATE scan
        SET next_offset=2, expected_count=2
    """)

    result = comparator.compare()

    assert result["removed"] == 1
    assert result["unchanged"] == 2


def test_69_content_changed(env):

    reference, staging, comparator = env

    modify(staging, """
        UPDATE assets SET size=200
        WHERE amazon_id='A'
    """)

    result = comparator.compare()

    assert result["content_changed"] == 1
    assert result["unchanged"] == 2


def test_70_metadata_changed(env):

    reference, staging, comparator = env

    modify(staging, """
        UPDATE assets SET filename='renamed.jpg'
        WHERE amazon_id='A'
    """)

    result = comparator.compare()

    assert result["metadata_changed"] == 1
    assert result["unchanged"] == 2


def test_71_invalid_checkpoint(env):

    reference, staging, comparator = env

    modify(staging, """
        UPDATE scan SET next_offset=2
    """)

    with pytest.raises(ProtocolError):

        comparator.compare()


def test_72_invalid_completed_count(env):

    reference, staging, comparator = env

    modify(staging, """
        UPDATE scan SET expected_count=4
    """)

    with pytest.raises(ProtocolError):

        comparator.compare()
