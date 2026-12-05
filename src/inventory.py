import argparse
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data/amazon.db"

COOKIE_FILE = (
    Path.home()
    / ".config/amazon-photos-sync/cookies.json"
)

URL = "https://www.amazon.fr/drive/v1/search"

PAGE_SIZE = 200

parser = argparse.ArgumentParser()
parser.add_argument("--max-pages", type=int, default=0)
parser.add_argument("--delay", type=float, default=1.0)
args = parser.parse_args()


def now():
    return datetime.now(timezone.utc).isoformat()


def init_db(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS assets (
            amazon_id TEXT PRIMARY KEY NOT NULL,
            filename TEXT,
            md5 TEXT,
            size INTEGER,
            mime_type TEXT,
            created_date TEXT,
            modified_date TEXT,
            capture_date TEXT,
            raw_json TEXT,
            indexed_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_assets_md5
        ON assets(md5);

        CREATE INDEX IF NOT EXISTS idx_assets_mime
        ON assets(mime_type);

        CREATE TABLE IF NOT EXISTS scan_state (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            next_offset INTEGER DEFAULT 0,
            expected_count INTEGER,
            started_at TEXT,
            updated_at TEXT,
            completed INTEGER DEFAULT 0
        );
    """)

    conn.execute("""
        INSERT OR IGNORE INTO scan_state
        (id, started_at)
        VALUES (1, ?)
    """, (now(),))

    conn.commit()


def fetch_page(client, offset):
    params = {
        "asset": "ALL",
        "tempLink": "false",
        "resourceVersion": "V2",
        "ContentType": "JSON",
        "filters": "type:(PHOTOS OR VIDEOS)",
        "sort": "['createdDate DESC']",
        "searchContext": "customer",
        "limit": PAGE_SIZE,
        "offset": offset
    }

    for attempt in range(5):
        try:
            response = client.get(URL, params=params)

            if response.status_code in (
                429, 500, 502, 503, 504
            ):
                delay = min(60, 2 ** (attempt + 1))
                print(
                    f"HTTP {response.status_code}, "
                    f"nouvel essai dans {delay}s",
                    flush=True
                )
                time.sleep(delay)
                continue

            response.raise_for_status()
            return response.json()

        except httpx.RequestError:
            if attempt == 4:
                raise
            time.sleep(2 ** (attempt + 1))

    raise RuntimeError("Nombre maximal de tentatives atteint")


def save_asset(conn, item):
    cp = item.get("contentProperties") or {}
    image = cp.get("image") or {}

    amazon_id = item.get("id")

    if not amazon_id:
        raise RuntimeError("Identifiant Amazon absent")

    conn.execute("""
        INSERT OR REPLACE INTO assets (
            amazon_id, filename, md5, size,
            mime_type, created_date, modified_date,
            capture_date, raw_json, indexed_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        amazon_id,
        item.get("name"),
        cp.get("md5"),
        cp.get("size"),
        cp.get("contentType"),
        item.get("createdDate"),
        item.get("modifiedDate"),
        image.get("dateTimeOriginal"),
        json.dumps(item, ensure_ascii=False),
        now()
    ))


def main():
    cookies = json.loads(COOKIE_FILE.read_text())

    jar = httpx.Cookies()

    for name in [
        "session-id",
        "ubid-acbfr",
        "at-acbfr"
    ]:
        jar.set(
            name,
            cookies[name],
            domain="www.amazon.fr",
            path="/"
        )

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "x-amzn-sessionid": cookies["session-id"],
        "Accept": "application/json"
    }

    DB.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(DB)

    try:
        conn.execute("PRAGMA journal_mode=WAL")
        init_db(conn)

        offset, expected, completed = conn.execute("""
            SELECT next_offset, expected_count, completed
            FROM scan_state WHERE id = 1
        """).fetchone()

        if completed:
            print("Inventaire déjà terminé.")
            return

        print(f"Base SQLite : {DB}")
        print(f"Offset de départ : {offset}")

        pages = 0

        with httpx.Client(
            cookies=jar,
            headers=headers,
            timeout=60,
            follow_redirects=False,
            trust_env=False
        ) as client:

            while True:
                result = fetch_page(client, offset)

                items = result.get("data") or []
                total = int(result["count"])

                if expected is None:
                    expected = total

                if total != expected:
                    raise RuntimeError(
                        f"Inventaire distant modifié : "
                        f"{expected} -> {total}"
                    )

                if not items:
                    if offset < expected:
                        raise RuntimeError(
                            "Page vide prématurée"
                        )
                    break

                next_offset = offset + len(items)

                # Les données et le checkpoint sont
                # enregistrés dans la même transaction.
                with conn:
                    for item in items:
                        save_asset(conn, item)

                    conn.execute("""
                        UPDATE scan_state
                        SET next_offset = ?,
                            expected_count = ?,
                            updated_at = ?
                        WHERE id = 1
                    """, (next_offset, expected, now()))

                offset = next_offset
                pages += 1

                indexed = conn.execute(
                    "SELECT COUNT(*) FROM assets"
                ).fetchone()[0]

                print(
                    f"Offset={offset}/{expected} "
                    f"| SQLite={indexed} "
                    f"| {100 * offset / max(expected, 1):.2f}%",
                    flush=True
                )

                if indexed != offset:
                    raise RuntimeError(
                        "Écart de pagination détecté : "
                        "identifiants répétés."
                    )

                if offset >= expected:
                    if indexed != expected:
                        raise RuntimeError(
                            "Inventaire incomplet"
                        )

                    with conn:
                        conn.execute("""
                            UPDATE scan_state
                            SET completed = 1,
                                updated_at = ?
                            WHERE id = 1
                        """, (now(),))

                    print("Inventaire terminé.")
                    break

                if args.max_pages and pages >= args.max_pages:
                    print("Limite de test atteinte.")
                    break

                time.sleep(args.delay)

    finally:
        conn.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nArrêt demandé. Checkpoint conservé.")
    except Exception as exc:
        print(f"Erreur : {type(exc).__name__}: {exc}")
        raise SystemExit(1)
