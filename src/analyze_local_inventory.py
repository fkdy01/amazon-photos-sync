import sqlite3
import time
import stat

from pathlib import Path
from contextlib import closing
from collections import Counter

from amazon_sync.diskoptim_adapter import (
    DiskoptimAdapter,
)


ROOT = Path(__file__).resolve().parents[1]

adapter = DiskoptimAdapter(
    ROOT / "config/local_scope.json"
)

with closing(sqlite3.connect(
    (ROOT / "data/amazon.db").as_uri()
    + "?mode=ro",
    uri=True,
)) as db:

    amazon_sizes = {
        row[0]
        for row in db.execute("""
            SELECT DISTINCT size
            FROM assets
            WHERE size IS NOT NULL
        """)
    }

stats = Counter()
extensions = Counter()
extension_bytes = Counter()

started = time.monotonic()

for asset in adapter.iter_assets():

    stats["indexed"] += 1

    path = Path(asset["path"])

    try:
        info = path.stat()

        if not stat.S_ISREG(info.st_mode):
            stats["not_regular"] += 1
            continue

    except FileNotFoundError:
        stats["missing"] += 1
        continue

    except OSError:
        stats["error"] += 1
        continue

    size = info.st_size

    if size != asset["indexed_size"]:
        stats["size_changed"] += 1

    stats["available"] += 1
    stats["bytes"] += size
    stats[asset["kind"]] += 1

    ext = asset["extension"]

    extensions[ext] += 1
    extension_bytes[ext] += size

    if size in amazon_sizes:

        stats["candidate"] += 1
        stats["candidate_bytes"] += size

    else:

        stats["different_size"] += 1
        stats["different_size_bytes"] += size

    if stats["indexed"] % 5000 == 0:

        print(
            "Progression :",
            stats["indexed"],
            "fichiers",
            flush=True
        )

print("\n--- PATRIMOINE LOCAL ---")

for key in [
    "indexed",
    "available",
    "PHOTO",
    "VIDEO",
    "missing",
    "not_regular",
    "error",
    "size_changed",
]:
    print(f"{key:25s} : {stats[key]}")

print(
    "Volume total :",
    round(stats["bytes"] / 1e9, 3),
    "GB"
)

print("\n--- COMPARAISON PAR TAILLE ---")

print(
    "Candidats communs :",
    stats["candidate"]
)

print(
    "Volume candidats :",
    round(stats["candidate_bytes"] / 1e9, 3),
    "GB"
)

print(
    "Tailles absentes Amazon :",
    stats["different_size"]
)

print(
    "Volume tailles absentes :",
    round(stats["different_size_bytes"] / 1e9, 3),
    "GB"
)

print("\n--- EXTENSIONS ---")

for ext, count in extensions.most_common():

    print(
        f"{ext:10s}",
        f"{count:7d} fichiers",
        f"{extension_bytes[ext]/1e9:9.3f} GB"
    )

print(
    "\nDuree :",
    round(time.monotonic() - started, 2),
    "secondes"
)

print("\nAucun contenu de photo lu.")
print("Aucune base de donnees modifiee.")
