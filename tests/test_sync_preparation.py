import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from amazon_sync.heritage_store import HeritageStore
from amazon_sync.local_inventory import LocalInventoryManager
from prepare_upload_batches import partition
from refresh_heritage import refresh, require_recent, validate_source


def upload(name, size, number):
    return {"filename": name, "size": str(size), "md5": f"{number:032x}"}


def test_batch_limits_and_unqualified_formats():
    rows = [upload(f"{i}.jpg", 5_000_000, i) for i in range(23)]
    rows += [upload("png.png", 100, 30), upload("big.jpg", 5_000_001, 31)]
    batches, review = partition(rows)
    assert [len(batch) for batch in batches] == [10, 10, 3]
    assert {row["reason"] for row in review} == {
        "FORMAT_NOT_QUALIFIED", "SIZE_OUTSIDE_PILOT_LIMIT",
    }
    batches, _ = partition(rows[:3], batch_size=2)
    assert [len(batch) for batch in batches] == [2, 1]


def test_duplicate_upload_content_rejected():
    with pytest.raises(ValueError, match="Duplicate"):
        partition([upload("a.jpg", 5, 1), upload("b.jpg", 5, 1)])


@pytest.mark.parametrize("value", [datetime.now(timezone.utc) - timedelta(days=2),
                                  datetime.now(timezone.utc) + timedelta(days=1),
                                  datetime.now()])
def test_stale_future_or_naive_inventory_rejected(value):
    with pytest.raises(RuntimeError):
        require_recent(value.isoformat())


@pytest.fixture
def inventory(tmp_path):
    path = tmp_path / "photo.jpg"
    path.write_bytes(b"photo")
    asset = {"path": str(path), "relative_path": "photo.jpg", "filename": "photo.jpg",
             "kind": "PHOTO", "extension": ".jpg", "capture_date": None}
    class Adapter:
        def iter_assets(self):
            yield asset
    with LocalInventoryManager(Adapter(), tmp_path / "local.db") as manager:
        manager.run()
    with HeritageStore(tmp_path / "heritage.db"):
        pass
    return tmp_path, path


def test_changed_local_file_refuses_heritage_refresh(inventory):
    directory, path = inventory
    path.write_bytes(b"changed")
    with sqlite3.connect(directory / "local.db") as db:
        with pytest.raises(RuntimeError, match="changed"):
            validate_source(db, "LOCAL")


def test_incomplete_or_unseen_scan_refuses_observation(inventory):
    directory, _ = inventory
    with sqlite3.connect(directory / "local.db") as db:
        db.execute("UPDATE scan_history SET status='PARTIAL'")
        with pytest.raises(RuntimeError, match="Complete"):
            validate_source(db, "LOCAL")
        stats = json.loads(db.execute("SELECT stats_json FROM scan_history").fetchone()[0])
        stats["unseen_assets"] = 1
        db.execute("UPDATE scan_history SET status='COMPLETE', stats_json=?", (json.dumps(stats),))
        with pytest.raises(RuntimeError, match="review"):
            validate_source(db, "LOCAL")


def test_heritage_refresh_is_idempotent_and_dry_run_does_not_observe(inventory):
    directory, _ = inventory
    refresh(["LOCAL"], data=directory)
    with HeritageStore(directory / "heritage.db") as store:
        assert store.stats()["contents"] == 0
    refresh(["LOCAL"], execute=True, data=directory)
    with HeritageStore(directory / "heritage.db") as store:
        before = store.stats()
        assert before["contents"] == 1
        assert before["locations"] == 1
    refresh(["LOCAL"], execute=True, data=directory)
    with HeritageStore(directory / "heritage.db") as store:
        assert store.stats() == before
    assert len(list((directory / "backups").glob("*.db"))) == 2
