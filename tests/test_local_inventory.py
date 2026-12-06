import os
import sys
import hashlib
import sqlite3

from pathlib import Path
from contextlib import closing

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.local_inventory import (
    LocalInventoryManager,
)


class FakeAdapter:

    def __init__(self, assets):
        self.assets = assets

    def iter_assets(self):
        yield from self.assets


def make_asset(root, name="test.jpg", content=b"photo"):

    path = root / name
    path.write_bytes(content)

    return {
        "path": str(path),
        "relative_path": "Photos totales/" + name,
        "filename": name,
        "kind": "PHOTO",
        "extension": Path(name).suffix.lower(),
        "capture_date": "2020-06-15",
        "indexed_size": len(content),
    }


@pytest.fixture
def env(tmp_path):

    root = tmp_path / "photos"
    root.mkdir()

    asset = make_asset(root)

    db = tmp_path / "local.db"

    adapter = FakeAdapter([asset])

    with LocalInventoryManager(
        adapter, db
    ) as manager:

        yield {
            "root": root,
            "asset": asset,
            "path": Path(asset["path"]),
            "db": db,
            "adapter": adapter,
            "manager": manager,
        }


def get_row(env):

    return env["manager"].db.execute("""
        SELECT * FROM assets
        WHERE path=?
    """, (str(env["path"]),)).fetchone()


def test_97_initialization(env):

    tables = {
        row[0]
        for row in env["manager"].db.execute("""
            SELECT name FROM sqlite_master
            WHERE type='table'
        """)
    }

    assert "assets" in tables
    assert "errors" in tables


def test_98_md5_accuracy(env):

    result = env["manager"].run()

    assert result["hashed"] == 1
    assert result["errors"] == 0

    expected = hashlib.md5(b"photo").hexdigest()

    assert get_row(env)["md5"] == expected


def test_99_metadata_mapping(env):

    env["manager"].run()

    row = get_row(env)

    assert row["filename"] == "test.jpg"
    assert row["kind"] == "PHOTO"
    assert row["extension"] == ".jpg"
    assert row["size"] == 5
    assert row["capture_date"] == "2020-06-15"
    assert row["relative_path"] == (
        "Photos totales/test.jpg"
    )


def test_100_cache_reuse(env):

    first = env["manager"].run()
    second = env["manager"].run()

    assert first["hashed"] == 1
    assert second["hashed"] == 0
    assert second["cached"] == 1
    assert second["bytes_read"] == 0


def test_101_size_change(env):

    env["manager"].run()

    env["path"].write_bytes(b"new photo content")

    result = env["manager"].run()

    assert result["hashed"] == 1
    assert result["cached"] == 0

    assert get_row(env)["md5"] == hashlib.md5(
        b"new photo content"
    ).hexdigest()


def test_102_same_size_change(env):

    env["manager"].run()

    before = env["path"].stat()

    env["path"].write_bytes(b"PHOTO")

    os.utime(
        env["path"],
        ns=(
            before.st_atime_ns,
            before.st_mtime_ns + 1_000_000_000
        )
    )

    result = env["manager"].run()

    assert result["hashed"] == 1

    assert get_row(env)["md5"] == hashlib.md5(
        b"PHOTO"
    ).hexdigest()


def test_103_metadata_change(env):

    env["manager"].run()

    env["asset"]["capture_date"] = "2021-01-01"

    result = env["manager"].run()

    assert result["cached"] == 1
    assert result["hashed"] == 0

    assert get_row(env)["capture_date"] == (
        "2021-01-01"
    )


def test_104_missing_file(env):

    env["manager"].run()

    env["path"].unlink()

    result = env["manager"].run()

    assert result["errors"] == 1
    assert get_row(env) is None

    assert env["manager"].db.execute("""
        SELECT COUNT(*) FROM errors
    """).fetchone()[0] == 1


def test_105_unreadable_file(env, monkeypatch):

    original = Path.open

    def denied(self, *args, **kwargs):

        if self == env["path"]:
            raise PermissionError("Simulated denial")

        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied)

    result = env["manager"].run()

    assert result["errors"] == 1
    assert result["hashed"] == 0
    assert get_row(env) is None


def test_106_directory_refused(env):

    env["path"].unlink()
    env["path"].mkdir()

    result = env["manager"].run()

    assert result["errors"] == 1
    assert get_row(env) is None


def test_107_changed_before_read(env, monkeypatch):

    original = Path.open

    def changed(self, *args, **kwargs):

        if self == env["path"]:

            with original(self, "ab") as f:
                f.write(b"changed")

        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", changed)

    result = env["manager"].run()

    assert result["errors"] == 1
    assert get_row(env) is None


def test_108_changed_during_read(env, monkeypatch):

    original = hashlib.file_digest

    def changed(fileobj, algorithm):

        digest = original(fileobj, algorithm)

        with env["path"].open("ab") as f:
            f.write(b"changed")

        return digest

    monkeypatch.setattr(
        hashlib,
        "file_digest",
        changed
    )

    result = env["manager"].run()

    assert result["errors"] == 1
    assert get_row(env) is None


def test_109_changed_after_read(env, monkeypatch):

    original = Path.stat
    calls = 0

    def changed(self, *args, **kwargs):

        nonlocal calls

        if self == env["path"]:

            calls += 1

            if calls == 2:

                with self.open("ab") as f:
                    f.write(b"changed")

        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", changed)

    result = env["manager"].run()

    assert result["errors"] == 1
    assert get_row(env) is None


def test_110_error_recovery(env):

    env["path"].unlink()

    first = env["manager"].run()

    assert first["errors"] == 1

    env["path"].write_bytes(b"restored")

    second = env["manager"].run()

    assert second["errors"] == 0
    assert second["hashed"] == 1

    assert env["manager"].db.execute("""
        SELECT COUNT(*) FROM errors
    """).fetchone()[0] == 0


def test_111_scan_limit(env):

    second = make_asset(
        env["root"],
        "second.jpg",
        b"another photo"
    )

    env["adapter"].assets.append(second)

    result = env["manager"].run(limit=1)

    assert result["processed"] == 1
    assert result["hashed"] == 1

    assert env["manager"].db.execute("""
        SELECT COUNT(*) FROM assets
    """).fetchone()[0] == 1


def test_112_persistent_cache(env):

    env["manager"].run()

    with LocalInventoryManager(
        env["adapter"],
        env["db"]
    ) as reopened:

        result = reopened.run()

        assert result["cached"] == 1
        assert result["hashed"] == 0
        assert result["bytes_read"] == 0


def test_113_progress_reporting(env, capsys):

    env["adapter"].assets.clear()

    for i in range(100):

        env["adapter"].assets.append(
            make_asset(
                env["root"],
                f"photo-{i}.jpg",
                str(i).encode()
            )
        )

    result = env["manager"].run()

    assert result["processed"] == 100
    assert result["hashed"] == 100
    assert result["errors"] == 0

    output = capsys.readouterr().out

    assert "Fichiers=100" in output
    assert "MD5=100" in output


def test_114_empty_inventory(env):

    env["adapter"].assets.clear()

    result = env["manager"].run()

    assert result["processed"] == 0
    assert result["hashed"] == 0
    assert result["cached"] == 0
    assert result["errors"] == 0
    assert result["bytes_read"] == 0


def test_115_interrupted_scan(env):

    second = make_asset(
        env["root"],
        "second.jpg",
        b"second photo"
    )

    class InterruptedAdapter:

        def iter_assets(self):

            yield env["asset"]

            raise KeyboardInterrupt()

    env["manager"].adapter = InterruptedAdapter()

    with pytest.raises(KeyboardInterrupt):

        env["manager"].run()

    with LocalInventoryManager(
        FakeAdapter([env["asset"], second]),
        env["db"]
    ) as resumed:

        result = resumed.run()

        assert result["processed"] == 2
        assert result["cached"] == 1
        assert result["hashed"] == 1
        assert result["errors"] == 0


def test_116_cache_without_database_write(env):

    manager = env["manager"]

    manager.run()

    before = manager.db.total_changes

    old_indexed_at = get_row(env)["indexed_at"]

    result = manager.run()

    assert result["cached"] == 1
    assert result["hashed"] == 0
    assert result["bytes_read"] == 0

    assert manager.db.total_changes == before + 2

    assert get_row(env)["indexed_at"] == old_indexed_at


def test_117_metadata_update_without_hash(env):

    manager = env["manager"]

    manager.run()

    before = manager.db.total_changes

    env["asset"]["capture_date"] = "2024-01-01"

    result = manager.run()

    assert result["cached"] == 1
    assert result["hashed"] == 0
    assert result["bytes_read"] == 0

    assert manager.db.total_changes > before

    assert get_row(env)["capture_date"] == "2024-01-01"


def test_118_cache_clears_previous_error(env):

    manager = env["manager"]

    manager.run()

    with manager.db:

        manager.db.execute(
            "INSERT INTO errors VALUES (?, ?, ?)",
            (
                str(env["path"]),
                "Previous error",
                manager.now(),
            )
        )

    result = manager.run()

    assert result["cached"] == 1
    assert result["hashed"] == 0

    assert manager.db.execute(
        "SELECT COUNT(*) FROM errors"
    ).fetchone()[0] == 0


def test_119_multiple_unchanged_files(env):

    manager = env["manager"]

    for i in range(10):

        env["adapter"].assets.append(
            make_asset(
                env["root"],
                f"extra-{i}.jpg",
                str(i).encode(),
            )
        )

    manager.run()

    before = manager.db.total_changes

    result = manager.run()

    assert result["processed"] == 11
    assert result["cached"] == 11
    assert result["hashed"] == 0
    assert manager.db.total_changes == before + 2


def add_obsolete_asset(env):

    asset = make_asset(
        env["root"],
        "obsolete.jpg",
        b"obsolete photo",
    )

    env["adapter"].assets.append(asset)
    env["manager"].run()
    env["adapter"].assets.remove(asset)

    return asset


def asset_count(env):

    return env["manager"].db.execute(
        "SELECT COUNT(*) FROM assets"
    ).fetchone()[0]


def test_120_remove_obsolete_asset(env):

    add_obsolete_asset(env)

    assert asset_count(env) == 2

    result = env["manager"].run(cleanup=True)

    assert result["obsolete_removed"] == 1
    assert result["cleanup_performed"]
    assert asset_count(env) == 1


def test_121_preserve_physical_file(env):

    asset = add_obsolete_asset(env)

    path = Path(asset["path"])
    original = path.read_bytes()

    env["manager"].run(cleanup=True)

    assert path.exists()
    assert path.read_bytes() == original


def test_122_partial_scan_no_cleanup(env):

    add_obsolete_asset(env)

    result = env["manager"].run(
        limit=1,
        cleanup=True
    )

    assert not result["cleanup_performed"]
    assert result["obsolete_removed"] == 0
    assert asset_count(env) == 2


def test_123_empty_scan_no_cleanup(env):

    env["manager"].run()

    env["adapter"].assets.clear()

    result = env["manager"].run(cleanup=True)

    assert not result["cleanup_performed"]
    assert result["obsolete_removed"] == 0
    assert asset_count(env) == 1


def test_124_error_no_cleanup(env):

    obsolete = add_obsolete_asset(env)

    env["path"].unlink()

    result = env["manager"].run(cleanup=True)

    assert result["errors"] == 1
    assert not result["cleanup_performed"]
    assert result["obsolete_removed"] == 0

    row = env["manager"].db.execute(
        "SELECT path FROM assets WHERE path=?",
        (obsolete["path"],)
    ).fetchone()

    assert row is not None


def test_125_interruption_no_cleanup(env):

    add_obsolete_asset(env)

    class InterruptedAdapter:

        def iter_assets(self):

            yield env["asset"]

            raise KeyboardInterrupt()

    env["manager"].adapter = InterruptedAdapter()

    with pytest.raises(KeyboardInterrupt):

        env["manager"].run(cleanup=True)

    assert asset_count(env) == 2


def test_126_cleanup_obsolete_errors(env):

    env["manager"].run()

    manager = env["manager"]

    with manager.db:

        manager.db.execute(
            "INSERT INTO errors VALUES (?, ?, ?)",
            (
                str(env["root"] / "old.jpg"),
                "Old missing file",
                manager.now(),
            )
        )

    result = manager.run(cleanup=True)

    assert result["obsolete_errors_removed"] == 1

    assert manager.db.execute(
        "SELECT COUNT(*) FROM errors"
    ).fetchone()[0] == 0


def test_127_renamed_file(env):

    env["manager"].run()

    old_path = env["path"]
    new_path = old_path.with_name("renamed.jpg")

    old_path.rename(new_path)

    env["asset"].update({
        "path": str(new_path),
        "relative_path": "Photos totales/renamed.jpg",
        "filename": "renamed.jpg",
    })

    result = env["manager"].run(cleanup=True)

    assert result["hashed"] == 1
    assert result["obsolete_removed"] == 1
    assert asset_count(env) == 1

    row = env["manager"].db.execute(
        "SELECT path, md5 FROM assets"
    ).fetchone()

    assert row["path"] == str(new_path)

    assert row["md5"] == hashlib.md5(
        b"photo"
    ).hexdigest()

    assert new_path.exists()


def test_128_cleanup_disabled_by_default(env):

    add_obsolete_asset(env)

    result = env["manager"].run()

    assert not result["cleanup_performed"]
    assert result["obsolete_removed"] == 0
    assert asset_count(env) == 2


def test_141_no_initial_scan(env):

    assert env["manager"].latest_scan() is None


def test_142_complete_scan(env):

    manager = env["manager"]

    result = manager.run()
    scan = manager.latest_scan()

    assert scan["status"] == "COMPLETE"
    assert scan["finished_at"] is not None
    assert scan["qualified_for_absence"] == 0
    assert result["scan_status"] == "COMPLETE"
    assert result["processed"] == 1
    assert result["unseen_assets"] == 0


def test_143_partial_scan(env):

    manager = env["manager"]

    result = manager.run(limit=1)
    scan = manager.latest_scan()

    assert scan["status"] == "PARTIAL"
    assert scan["scan_limit"] == 1
    assert not result["qualified_for_absence"]


def test_144_empty_scan(env):

    env["adapter"].assets.clear()

    manager = env["manager"]
    manager.run()

    assert manager.latest_scan()["status"] == "EMPTY"


def test_145_failed_scan(env):

    env["path"].unlink()

    manager = env["manager"]

    result = manager.run()

    assert result["errors"] == 1
    assert manager.latest_scan()["status"] == "FAILED"


def test_146_interrupted_scan_history(env):

    class InterruptedAdapter:

        def iter_assets(self):

            yield env["asset"]

            raise KeyboardInterrupt()

    manager = env["manager"]
    manager.adapter = InterruptedAdapter()

    with pytest.raises(KeyboardInterrupt):
        manager.run()

    scan = manager.latest_scan()

    assert scan["status"] == "INTERRUPTED"
    assert scan["finished_at"] is not None


def test_147_running_scan_persistence(env):

    manager = env["manager"]

    scan_id = manager.start_scan(None, False)

    with LocalInventoryManager(
        env["adapter"], env["db"]
    ) as reopened:

        scan = reopened.latest_scan()

        assert scan["scan_id"] == scan_id
        assert scan["status"] == "RUNNING"
        assert scan["finished_at"] is None
        assert scan["qualified_for_absence"] == 0


def test_148_multiple_scan_history(env):

    manager = env["manager"]

    first = manager.run()
    second = manager.run()

    assert first["scan_id"] != second["scan_id"]

    rows = manager.db.execute("""
        SELECT status
        FROM scan_history
        ORDER BY scan_id
    """).fetchall()

    assert [r["status"] for r in rows] == [
        "COMPLETE",
        "COMPLETE",
    ]


def test_149_adapter_initialization_failure(env):

    def factory():
        raise RuntimeError("Disk not mounted")

    manager = env["manager"]

    with pytest.raises(RuntimeError):
        manager.run(adapter_factory=factory)

    scan = manager.latest_scan()

    assert scan["status"] == "FAILED"
    assert "Disk not mounted" in scan["error_message"]
    assert scan["qualified_for_absence"] == 0


def test_150_unseen_assets_without_cleanup(env):

    add_obsolete_asset(env)

    manager = env["manager"]
    result = manager.run()

    assert result["unseen_assets"] == 1
    assert result["cache_assets"] == 2
    assert result["obsolete_removed"] == 0
    assert not result["qualified_for_absence"]
