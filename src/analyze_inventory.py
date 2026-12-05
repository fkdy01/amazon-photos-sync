import sqlite3
from pathlib import Path

DB = Path("data/amazon.db")

queries = {
    "Nombre de groupes de doublons": """
        SELECT COUNT(*)
        FROM (
            SELECT md5
            FROM assets
            GROUP BY md5
            HAVING COUNT(*) > 1
        )
    """,

    "Volume unique en Go": """
        SELECT ROUND(SUM(size)/1e9, 3)
        FROM (
            SELECT md5, MAX(size) AS size
            FROM assets
            GROUP BY md5
        )
    """,

    "Volume des doublons en Go": """
        SELECT ROUND(
            (SUM(size) -
                (SELECT SUM(size)
                 FROM (
                    SELECT MAX(size) AS size
                    FROM assets
                    GROUP BY md5
                 ))
            ) / 1e9, 3)
        FROM assets
    """,

    "MD5 identiques avec tailles différentes": """
        SELECT COUNT(*)
        FROM (
            SELECT md5
            FROM assets
            GROUP BY md5
            HAVING COUNT(DISTINCT size) > 1
        )
    """,

    "Répartition par année EXIF": """
        SELECT SUBSTR(capture_date, 1, 4) AS year,
               COUNT(*),
               ROUND(SUM(size)/1e9, 3)
        FROM assets
        WHERE capture_date IS NOT NULL
        GROUP BY year
        ORDER BY year
    """,

    "Volume par type de fichier": """
        SELECT mime_type,
               COUNT(*),
               ROUND(SUM(size)/1e9, 3)
        FROM assets
        GROUP BY mime_type
        ORDER BY SUM(size) DESC
    """,

    "Distribution des doublons": """
        SELECT copies, COUNT(*) AS groups_count
        FROM (
            SELECT md5, COUNT(*) AS copies
            FROM assets
            GROUP BY md5
            HAVING COUNT(*) > 1
        )
        GROUP BY copies
        ORDER BY copies
    """,

    "Dates EXIF min et max": """
        SELECT MIN(capture_date),
               MAX(capture_date)
        FROM assets
    """,

    "Structure JSON principale": """
        SELECT DISTINCT j.key, j.type
        FROM assets a,
             json_each(a.raw_json) j
        ORDER BY j.key
    """,

    "Structure JSON contentProperties": """
        SELECT DISTINCT j.key, j.type
        FROM assets a,
             json_each(
                a.raw_json,
                '$.contentProperties'
             ) j
        ORDER BY j.key
    """,

    "Structure JSON image": """
        SELECT DISTINCT j.key, j.type
        FROM assets a,
             json_each(
                a.raw_json,
                '$.contentProperties.image'
             ) j
        ORDER BY j.key
    """
}

with sqlite3.connect(
    f"file:{DB}?mode=ro", uri=True
) as db:

    for title, sql in queries.items():
        print(f"\n--- {title} ---")
        for row in db.execute(sql):
            print(row)
