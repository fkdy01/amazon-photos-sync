import sqlite3

from pathlib import Path
from datetime import datetime
from contextlib import closing

from amazon_sync.download_manager import execution_lock


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

backup_dir = DATA / "backups"
backup_dir.mkdir(exist_ok=True)

stamp = datetime.now().strftime(
    "%Y%m%d-%H%M%S-%f"
)

destination = backup_dir / f"heritage-{stamp}.db"

with execution_lock(DATA / "heritage.lock"):

    with closing(sqlite3.connect(
        (DATA / "heritage.db").as_uri() + "?mode=ro",
        uri=True
    )) as source:

        expected = source.execute(
            "SELECT COUNT(*) FROM contents"
        ).fetchone()[0]

        if not expected:
            raise RuntimeError("Empty heritage database")

        with closing(sqlite3.connect(destination)) as target:

            source.backup(target)

            integrity = target.execute(
                "PRAGMA integrity_check"
            ).fetchone()[0]

            if integrity != "ok":
                raise RuntimeError("Backup integrity failure")

            count = target.execute(
                "SELECT COUNT(*) FROM contents"
            ).fetchone()[0]

            if count != expected:
                raise RuntimeError("Content count mismatch")

            if target.execute(
                "PRAGMA foreign_key_check"
            ).fetchone():
                raise RuntimeError("Foreign key violation")

destination.chmod(0o600)

print("=== SAUVEGARDE PATRIMONIALE ===")
print("Fichier :", destination)
print("Integrite :", integrity)
print("Contenus :", count)
print("Taille MB :", round(
    destination.stat().st_size/1e6, 2
))
