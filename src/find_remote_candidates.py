import sqlite3
import time

from pathlib import Path
from collections import defaultdict
from contextlib import closing

from amazon_sync.download_manager import execution_lock


ROOT = Path(__file__).resolve().parents[1]

DISKOPTIM = (
    Path.home()
    / "diskoptim/analysis/database/files.db"
)


def connect_ro(path):

    db = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro",
        uri=True
    )

    db.execute("PRAGMA query_only=ON")

    return db


def load_keys(path):

    with closing(connect_ro(path)) as db:

        return {
            (md5.lower(), size)
            for md5, size in db.execute("""
                SELECT md5, size
                FROM assets
            """)
        }


def run():

    started = time.monotonic()

    local_keys = load_keys(ROOT / "data/local.db")
    remote_keys = load_keys(ROOT / "data/amazon.db")

    remote_only = remote_keys - local_keys

    target_sizes = {
        size for md5, size in remote_only
    }

    stats = defaultdict(
        lambda: {"count": 0, "bytes": 0}
    )

    formats = defaultdict(
        lambda: {"count": 0, "bytes": 0}
    )

    examined = 0
    candidates = 0
    candidate_bytes = 0
    matched_sizes = set()

    with closing(connect_ro(DISKOPTIM)) as db:

        metadata = dict(
            db.execute("SELECT key, value FROM meta")
        )

        disk_root = Path(metadata["root"])

        if not disk_root.is_mount():
            raise RuntimeError("Disque non monte")

        print("Racine :", disk_root)
        print("Inventaire diskoptim :", metadata["build_date"])

        for path, size in db.execute("""
            SELECT path, size
            FROM files
        """):

            p = Path(path)

            if not p.parts:
                continue

            if p.parts[0] == "Photos totales":
                continue

            examined += 1

            if size not in target_sizes:
                continue

            candidates += 1
            candidate_bytes += size
            matched_sizes.add(size)

            directory = p.parts[0]
            extension = p.suffix.lower() or "(sans)"

            stats[directory]["count"] += 1
            stats[directory]["bytes"] += size

            formats[extension]["count"] += 1
            formats[extension]["bytes"] += size

    potential = {
        (md5, size)
        for md5, size in remote_only
        if size in matched_sizes
    }

    no_candidate = remote_only - potential

    print("\n=== RECHERCHE HORS PHOTOS TOTALES ===")

    print("Contenus Amazon manquants :", len(remote_only))
    print("Tailles distinctes :", len(target_sizes))
    print("Fichiers examines :", examined)
    print("Fichiers candidats :", candidates)
    print("Volume candidats GB :", round(candidate_bytes/1e9, 3))

    print("\n=== CANDIDATS PAR REPERTOIRE ===")

    for name, data in sorted(
        stats.items(),
        key=lambda item: -item[1]["count"]
    ):

        print(
            f"{name:40s}",
            f"{data['count']:7d} fichiers",
            f"{data['bytes']/1e9:9.3f} GB"
        )

    print("\n=== CANDIDATS PAR EXTENSION ===")

    for name, data in sorted(
        formats.items(),
        key=lambda item: -item[1]["count"]
    ):

        print(
            f"{name:15s}",
            f"{data['count']:7d} fichiers",
            f"{data['bytes']/1e9:9.3f} GB"
        )

    print("\n=== POTENTIEL DE RECUPERATION LOCALE ===")

    print(
        "Contenus Amazon avec candidat :",
        len(potential)
    )

    print(
        "Volume potentiellement recuperable GB :",
        round(sum(s for _, s in potential)/1e9, 3)
    )

    print(
        "Contenus Amazon sans candidat :",
        len(no_candidate)
    )

    print(
        "Volume sans candidat GB :",
        round(sum(s for _, s in no_candidate)/1e9, 3)
    )

    print(
        "Potentiel de recuperation :",
        round(100 * len(potential) / max(len(remote_only), 1), 2),
        "%"
    )

    print(
        "\nDuree :",
        round(time.monotonic()-started, 2),
        "secondes"
    )

    print("Aucun contenu physique lu.")
    print("Aucune base modifiee.")


if __name__ == "__main__":

    with execution_lock(ROOT / "data/inventory.lock"):
        with execution_lock(ROOT / "data/local.lock"):
            run()
