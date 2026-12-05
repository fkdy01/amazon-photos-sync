import sqlite3

from pathlib import Path
from contextlib import closing

DB = (
    Path.home()
    / "diskoptim/analysis/database/files.db"
)

if not DB.is_file():
    raise SystemExit("Base diskoptim introuvable")

with closing(sqlite3.connect(
    DB.as_uri() + "?mode=ro",
    uri=True
)) as db:

    db.execute("PRAGMA query_only=ON")

    def show(title, sql):

        print("\n---", title, "---")

        for row in db.execute(sql):
            print(row)

    show("Tables", """
        SELECT name
        FROM sqlite_master
        WHERE type='table'
        ORDER BY name
    """)

    show("Schema files", """
        PRAGMA table_info(files)
    """)

    show("Index files", """
        PRAGMA index_list(files)
    """)

    show("Nombre total", """
        SELECT COUNT(*) FROM files
    """)

    show("Distribution des longueurs de hash", """
        SELECT LENGTH(hash), COUNT(*)
        FROM files
        GROUP BY LENGTH(hash)
        ORDER BY COUNT(*) DESC
    """)

    show("Statistiques des hash", """
        SELECT
            COUNT(*) AS total,
            COUNT(hash) AS with_hash,
            COUNT(DISTINCT hash) AS unique_hash,
            SUM(CASE
                WHEN hash IS NULL OR hash=''
                THEN 1 ELSE 0
            END) AS missing_hash
        FROM files
    """)

    show("Exemples de fichiers", """
        SELECT path, hash, exif_date
        FROM files
        WHERE hash IS NOT NULL
        LIMIT 5
    """)

    show("Groupes de doublons", """
        SELECT
            COUNT(*) AS duplicate_groups,
            SUM(n-1) AS additional_copies
        FROM (
            SELECT hash, COUNT(*) AS n
            FROM files
            WHERE hash IS NOT NULL AND hash!=''
            GROUP BY hash
            HAVING COUNT(*) > 1
        )
    """)

print("\nBILAN : DIAGNOSTIC TERMINE")
print("Base diskoptim non modifiee")
