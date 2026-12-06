import json
import sqlite3
import hashlib
import sys

from pathlib import Path
from contextlib import closing

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.diskoptim_adapter import DiskoptimAdapter


@pytest.fixture
def env(tmp_path, monkeypatch):

    root = tmp_path / "disk"
    root.mkdir()

    photos = root / "Photos totales"
    photos.mkdir()

    database = tmp_path / "files.db"
    config_path = tmp_path / "local_scope.json"

    config = {
        "diskoptim_db": str(database),
        "root": str(root),
        "include_directories": ["Photos totales"],
        "photo_extensions": [
            ".jpg", ".jpeg", ".png", ".heic", ".cr2"
        ],
        "video_extensions": [
            ".mp4", ".mov", ".avi"
        ],
    }

    config_path.write_text(json.dumps(config))

    # Simulation du montage du disque.
    monkeypatch.setattr(
        Path,
        "is_mount",
        lambda self: self == root
    )

    with closing(sqlite3.connect(database)) as db:

        db.executescript("""
            CREATE TABLE meta (
                key TEXT,
                value TEXT
            );

            CREATE TABLE files (
                id INTEGER PRIMARY KEY,
                path TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                size INTEGER NOT NULL,
                created TEXT,
                modified TEXT NOT NULL,
                hash TEXT,
                exif_date TEXT
            );
        """)

        db.executemany("""
            INSERT INTO meta VALUES (?, ?)
        """, [
            ("root", str(root)),
            ("build_date", "2026-12-06 09:00:00"),
            ("errors", "0"),
        ])

        db.commit()

    return {
        "root": root,
        "db": database,
        "config": config,
        "config_path": config_path,
    }


def insert_file(
    env,
    path,
    size=1234,
    sha256="a" * 64,
    exif_date="2020-01-15"
):

    with closing(sqlite3.connect(env["db"])) as db:

        db.execute("""
            INSERT INTO files (
                path, name, size,
                created, modified,
                hash, exif_date
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            str(path),
            Path(path).name,
            size,
            "2020-01-15 10:00:00",
            "2020-01-15 11:00:00",
            sha256,
            exif_date,
        ))

        db.commit()


def adapter(env):

    return DiskoptimAdapter(env["config_path"])


def test_81_valid_configuration(env):

    a = adapter(env)

    assert a.root == env["root"]
    assert a.db_path == env["db"]


def test_82_missing_database(env):

    env["db"].unlink()

    with pytest.raises(FileNotFoundError):
        adapter(env)


def test_83_disk_not_mounted(env, monkeypatch):

    monkeypatch.setattr(
        Path,
        "is_mount",
        lambda self: False
    )

    with pytest.raises(
        RuntimeError,
        match="not mounted"
    ):
        adapter(env)


def test_84_classify_photos(env):

    a = adapter(env)

    for ext in [
        ".jpg", ".jpeg", ".png", ".heic", ".cr2"
    ]:

        assert a.classify(
            Path("image" + ext)
        ) == "PHOTO"


def test_85_classify_videos(env):

    a = adapter(env)

    for ext in [".mp4", ".mov", ".avi"]:

        assert a.classify(
            Path("video" + ext)
        ) == "VIDEO"


def test_86_unsupported_extensions(env):

    a = adapter(env)

    for filename in [
        "document.pdf",
        "script.py",
        "archive.zip",
        "README",
    ]:

        assert a.classify(
            Path(filename)
        ) is None


def test_87_uppercase_extensions(env):

    a = adapter(env)

    assert a.classify(Path("A.JPG")) == "PHOTO"
    assert a.classify(Path("B.HEIC")) == "PHOTO"
    assert a.classify(Path("C.MP4")) == "VIDEO"


def test_88_directory_scope(env):

    insert_file(env, "Photos totales/a.jpg")
    insert_file(env, "Photos totales/2020/b.jpg")
    insert_file(env, "NextCloudFreebox/c.jpg")
    insert_file(env, "Videos/d.mp4")
    insert_file(env, "Photos totales/readme.txt")

    assets = list(adapter(env).iter_assets())

    paths = {
        a["relative_path"]
        for a in assets
    }

    assert paths == {
        "Photos totales/a.jpg",
        "Photos totales/2020/b.jpg",
    }


def test_89_similar_directory_name(env):

    insert_file(env, "Photos totales/a.jpg")
    insert_file(env, "Photos totales backup/b.jpg")
    insert_file(env, "Photos totaless/c.jpg")

    assets = list(adapter(env).iter_assets())

    assert len(assets) == 1

    assert (
        assets[0]["relative_path"]
        == "Photos totales/a.jpg"
    )


def test_90_metadata_mapping(env):

    relative = "Photos totales/2020/test.JPG"

    insert_file(
        env,
        relative,
        size=5678,
        sha256="b" * 64,
        exif_date="2021-06-15",
    )

    assets = list(adapter(env).iter_assets())

    assert len(assets) == 1

    a = assets[0]

    assert a["source_id"] == 1
    assert a["relative_path"] == relative
    assert a["path"] == str(env["root"] / relative)
    assert a["filename"] == "test.JPG"
    assert a["indexed_size"] == 5678

    assert (
        a["indexed_modified"]
        == "2020-01-15 11:00:00"
    )

    assert a["sha256"] == "b" * 64
    assert a["capture_date"] == "2021-06-15"
    assert a["kind"] == "PHOTO"
    assert a["extension"] == ".jpg"


def test_91_root_mismatch(env):

    with closing(sqlite3.connect(env["db"])) as db:

        db.execute("""
            UPDATE meta
            SET value='/different/disk'
            WHERE key='root'
        """)

        db.commit()

    with pytest.raises(
        RuntimeError,
        match="root mismatch"
    ):

        list(adapter(env).iter_assets())


def test_92_absolute_path_refused(env):

    insert_file(
        env,
        "/tmp/external.jpg"
    )

    with pytest.raises(
        RuntimeError,
        match="Invalid relative path"
    ):

        list(adapter(env).iter_assets())


def test_93_parent_traversal_refused(env):

    insert_file(
        env,
        "Photos totales/../../external.jpg"
    )

    with pytest.raises(
        RuntimeError,
        match="Invalid relative path"
    ):

        list(adapter(env).iter_assets())


def test_94_external_symlink_refused(env, tmp_path):

    external = tmp_path / "external"
    external.mkdir()

    photo = external / "outside.jpg"
    photo.write_bytes(b"test")

    link = env["root"] / "Photos totales/link"

    link.symlink_to(
        external,
        target_is_directory=True
    )

    insert_file(
        env,
        "Photos totales/link/outside.jpg"
    )

    with pytest.raises(
        RuntimeError,
        match="outside local root"
    ):

        list(adapter(env).iter_assets())


def test_95_database_not_modified(env):

    insert_file(env, "Photos totales/test.jpg")

    before = hashlib.sha256(
        env["db"].read_bytes()
    ).hexdigest()

    assets = list(adapter(env).iter_assets())

    after = hashlib.sha256(
        env["db"].read_bytes()
    ).hexdigest()

    assert len(assets) == 1
    assert before == after


def test_96_empty_scope(env):

    insert_file(env, "Videos/test.mp4")
    insert_file(env, "Photos totales/readme.txt")

    assert list(adapter(env).iter_assets()) == []
