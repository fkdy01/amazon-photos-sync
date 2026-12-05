import sqlite3

from collections import defaultdict
from pathlib import Path
from contextlib import closing


DB = (
    Path.home()
    / "diskoptim/analysis/database/files.db"
)

extensions = defaultdict(
    lambda: {"count": 0, "bytes": 0}
)

directories = defaultdict(
    lambda: {"count": 0, "bytes": 0}
)

with closing(sqlite3.connect(
    DB.as_uri() + "?mode=ro",
    uri=True
)) as db:

    db.execute("PRAGMA query_only=ON")

    print("--- SCHEMA META ---")

    for row in db.execute(
        "PRAGMA table_info(meta)"
    ):
        print(row)

    print("\n--- CONTENU META ---")

    for row in db.execute(
        "SELECT * FROM meta"
    ):
        print(row)

    for path, size in db.execute("""
        SELECT path, size FROM files
    """):

        p = Path(path)

        ext = p.suffix.lower() or "(sans extension)"

        directory = (
            p.parts[0]
            if p.parts else "(unknown)"
        )

        extensions[ext]["count"] += 1
        extensions[ext]["bytes"] += size

        directories[directory]["count"] += 1
        directories[directory]["bytes"] += size

    print("\n--- REPERTOIRES RACINE ---")

    for name, stats in sorted(
        directories.items(),
        key=lambda item: -item[1]["bytes"]
    ):

        print(
            f"{name:40s} "
            f"{stats['count']:8d} fichiers "
            f"{stats['bytes']/1e9:10.3f} GB"
        )

    print("\n--- EXTENSIONS (TOP 60) ---")

    for ext, stats in sorted(
        extensions.items(),
        key=lambda item: -item[1]["count"]
    )[:60]:

        print(
            f"{ext:15s} "
            f"{stats['count']:8d} fichiers "
            f"{stats['bytes']/1e9:10.3f} GB"
        )

    print("\n--- FORMATS DE DATE ---")

    for row in db.execute("""
        SELECT modified, created
        FROM files
        LIMIT 5
    """):
        print(row)

print("\nBILAN : DIAGNOSTIC TERMINE")
