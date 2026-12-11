import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from amazon_sync.local_inventory import LocalInventoryManager
from amazon_sync.physical_inventory import PhysicalInventoryAdapter


@pytest.fixture
def scope(tmp_path, monkeypatch):
    root = tmp_path / "disk"
    photos = root / "Photos totales"
    photos.mkdir(parents=True)
    config = tmp_path / "scope.json"
    config.write_text(json.dumps({
        "root": str(root), "include_directories": ["Photos totales"],
        "photo_extensions": [".jpg"], "video_extensions": [".mp4"],
    }))
    monkeypatch.setattr(Path, "is_mount", lambda self: self == root)
    return root, photos, config


def test_discovers_downloads_without_diskoptim_and_reuses_md5(scope, tmp_path):
    root, photos, config = scope
    old = photos / "old.jpg"
    old.write_bytes(b"old photo")
    with LocalInventoryManager(PhysicalInventoryAdapter(config), tmp_path / "local.db") as manager:
        assert manager.run()["hashed"] == 1
        new = photos / "NEW.JPG"
        new.write_bytes(b"downloaded photo")
        (photos / "video.mp4").write_bytes(b"video")
        (photos / "ignored.txt").write_text("ignore")
        result = manager.run()
        assert result["cached"] == 1
        assert result["hashed"] == 2
        assert result["unseen_assets"] == 0
        row = manager.db.execute("SELECT * FROM assets WHERE path=?", (str(new),)).fetchone()
        assert row["md5"] == hashlib.md5(b"downloaded photo").hexdigest()
        assert row["kind"] == "PHOTO"


@pytest.mark.parametrize("kind", ["file", "directory", "scope"])
def test_refuses_symlinks(scope, tmp_path, kind):
    root, photos, config = scope
    if kind == "file":
        target = tmp_path / "outside.jpg"
        target.write_bytes(b"outside")
        (photos / "linked.jpg").symlink_to(target)
    elif kind == "directory":
        (photos / "linked").symlink_to(tmp_path, target_is_directory=True)
    else:
        photos.rmdir()
        photos.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(RuntimeError):
        list(PhysicalInventoryAdapter(config).iter_assets())


def test_mount_disappearance_stops_scan(scope, monkeypatch):
    root, photos, config = scope
    adapter = PhysicalInventoryAdapter(config)
    monkeypatch.setattr(Path, "is_mount", lambda self: False)
    with pytest.raises(RuntimeError, match="not mounted"):
        list(adapter.iter_assets())


def test_missing_scope_fails_instead_of_empty_inventory(scope):
    root, photos, config = scope
    photos.rmdir()
    with pytest.raises(FileNotFoundError):
        list(PhysicalInventoryAdapter(config).iter_assets())


@pytest.mark.parametrize("directories", [["../outside"], ["/outside"], ["."], [],
                                         ["Photos totales", "Photos totales/sub"]])
def test_invalid_scope_refused(scope, directories):
    root, photos, config = scope
    value = json.loads(config.read_text())
    value["include_directories"] = directories
    config.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        PhysicalInventoryAdapter(config)


def test_missing_known_file_is_retained_and_reported(scope, tmp_path):
    root, photos, config = scope
    first = photos / "first.jpg"
    first.write_bytes(b"first")
    (photos / "second.jpg").write_bytes(b"second")
    with LocalInventoryManager(PhysicalInventoryAdapter(config), tmp_path / "local.db") as manager:
        manager.run()
        first.unlink()
        result = manager.run()
        assert result["unseen_assets"] == 1
        assert result["cache_assets"] == 2
        assert not result["cleanup_performed"]
