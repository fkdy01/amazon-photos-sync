"""Discover the configured media directly, independently of diskoptim's index."""

import json
import os
import stat
from pathlib import Path


class PhysicalInventoryAdapter:
    def __init__(self, config_path, capture_dates=None):
        config = json.loads(Path(config_path).read_text())
        self.root = Path(config["root"]).absolute()
        self.photos = {value.lower() for value in config["photo_extensions"]}
        self.videos = {value.lower() for value in config["video_extensions"]}
        self.capture_dates = capture_dates or {}
        self.directories = []
        for value in config["include_directories"]:
            relative = Path(value)
            if relative.is_absolute() or ".." in relative.parts or relative == Path("."):
                raise ValueError("Invalid inventory directory")
            directory = self.root / relative
            if any(directory.is_relative_to(old) or old.is_relative_to(directory)
                   for old in self.directories):
                raise ValueError("Overlapping inventory directories")
            self.directories.append(directory)
        if not self.directories:
            raise ValueError("Empty inventory scope")
        self.check_mount()
        self.device = self.root.stat().st_dev

    def check_mount(self):
        if self.root.is_symlink() or not self.root.is_mount():
            raise RuntimeError("Expected disk is not mounted")
        if hasattr(self, "device") and self.root.stat().st_dev != self.device:
            raise RuntimeError("Mounted disk changed during scan")

    def check_directory(self, directory):
        relative = directory.relative_to(self.root)
        current = self.root
        for part in relative.parts:
            current = current / part
            info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_dev != self.device:
                raise RuntimeError("Invalid directory or nested mount in inventory")

    @staticmethod
    def on_error(error):
        raise error

    def iter_assets(self):
        self.check_mount()
        for included in self.directories:
            self.check_directory(included)
            for directory, dirs, files in os.walk(included, onerror=self.on_error):
                self.check_mount()
                directory = Path(directory)
                self.check_directory(directory)
                dirs.sort()
                for name in dirs:
                    self.check_directory(directory / name)
                for name in sorted(files):
                    path = directory / name
                    extension = path.suffix.lower()
                    kind = ("PHOTO" if extension in self.photos else
                            "VIDEO" if extension in self.videos else None)
                    if kind is None:
                        continue
                    info = path.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_dev != self.device:
                        raise RuntimeError("Non-regular media or nested mount")
                    yield {
                        "path": str(path),
                        "relative_path": str(path.relative_to(self.root)),
                        "filename": name,
                        "kind": kind,
                        "extension": extension,
                        "capture_date": self.capture_dates.get(str(path)),
                    }
        self.check_mount()
