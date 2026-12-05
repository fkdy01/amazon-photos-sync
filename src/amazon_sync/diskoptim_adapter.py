import json
import sqlite3

from pathlib import Path
from contextlib import closing


class DiskoptimAdapter:

    def __init__(self, config_path):

        config = json.loads(
            Path(config_path).read_text()
        )

        self.db_path = Path(
            config["diskoptim_db"]
        ).resolve()

        self.root = Path(
            config["root"]
        ).resolve()

        self.directories = {
            Path(p).as_posix()
            for p in config["include_directories"]
        }

        self.photos = {
            e.lower()
            for e in config["photo_extensions"]
        }

        self.videos = {
            e.lower()
            for e in config["video_extensions"]
        }

        if not self.db_path.is_file():
            raise FileNotFoundError(self.db_path)

        if not self.root.is_mount():
            raise RuntimeError(
                "Expected disk is not mounted"
            )

    def classify(self, path):

        ext = path.suffix.lower()

        if ext in self.photos:
            return "PHOTO"

        if ext in self.videos:
            return "VIDEO"

        return None

    def in_scope(self, path):

        return any(
            path.as_posix().startswith(
                directory + "/"
            )
            for directory in self.directories
        )

    def iter_assets(self):

        with closing(sqlite3.connect(
            self.db_path.as_uri() + "?mode=ro",
            uri=True,
        )) as db:

            db.row_factory = sqlite3.Row

            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")

            metadata = dict(
                db.execute(
                    "SELECT key, value FROM meta"
                )
            )

            indexed_root = Path(
                metadata["root"]
            ).resolve()

            if indexed_root != self.root:
                raise RuntimeError(
                    "Diskoptim root mismatch"
                )

            rows = db.execute("""
                SELECT
                    id, path, name, size,
                    modified, hash, exif_date
                FROM files
                ORDER BY path
            """)

            for row in rows:

                relative = Path(row["path"])

                if (
                    relative.is_absolute()
                    or ".." in relative.parts
                ):
                    raise RuntimeError(
                        "Invalid relative path"
                    )

                if not self.in_scope(relative):
                    continue

                kind = self.classify(relative)

                if kind is None:
                    continue

                absolute = (
                    self.root / relative
                ).resolve()

                if not absolute.is_relative_to(
                    self.root
                ):
                    raise RuntimeError(
                        "Path outside local root"
                    )

                yield {
                    "source_id": row["id"],
                    "relative_path": str(relative),
                    "path": str(absolute),
                    "filename": row["name"],
                    "indexed_size": row["size"],
                    "indexed_modified": row["modified"],
                    "sha256": row["hash"],
                    "capture_date": row["exif_date"],
                    "kind": kind,
                    "extension": relative.suffix.lower(),
                }
