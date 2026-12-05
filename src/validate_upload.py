import argparse
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data/amazon.db"

COOKIE_FILE = (
    Path.home()
    / ".config/amazon-photos-sync/cookies.json"
)

BASE = "https://www.amazon.fr/drive/v1"
UPLOAD = (
    "https://content-eu.drive.amazonaws.com"
    "/cdproxy/nodes"
)

parser = argparse.ArgumentParser()
parser.add_argument("file", type=Path)
parser.add_argument("--execute", action="store_true")
args = parser.parse_args()

file = args.file.resolve()

if not file.is_file():
    sys.exit("Fichier introuvable")

if file.parent != (ROOT / "data/upload-test").resolve():
    sys.exit("Repertoire de test obligatoire")

if not file.name.startswith("AMAZON_SYNC_TEST_"):
    sys.exit("Nom de fichier non autorise")

if file.suffix.lower() != ".jpg":
    sys.exit("Seuls les JPEG de test sont autorises")

if file.stat().st_size > 1000000:
    sys.exit("Fichier trop volumineux pour le test")

content = file.read_bytes()
md5 = hashlib.md5(content).hexdigest()
size = len(content)

print("Fichier :", file.name)
print("Taille  :", size)
print("MD5     :", md5)

with sqlite3.connect(
    f"file:{DB}?mode=ro", uri=True
) as db:
    count = db.execute(
        "SELECT COUNT(*) FROM assets WHERE md5 = ?",
        (md5,)
    ).fetchone()[0]

print("Occurrences dans SQLite :", count)

if count:
    sys.exit("Fichier deja connu dans l'inventaire")

cookies = json.loads(COOKIE_FILE.read_text())

cookies = {
    key: cookies[key]
    for key in ["session-id", "ubid-acbfr", "at-acbfr"]
}

headers = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "x-amzn-sessionid": cookies["session-id"],
    "Accept": "application/json",
}

params = {
    "asset": "ALL",
    "tempLink": "false",
    "resourceVersion": "V2",
    "ContentType": "JSON"
}


def find_recent(client):
    r = client.get(
        f"{BASE}/search",
        params=params | {
            "filters": "type:(PHOTOS OR VIDEOS)",
            "sort": "['createdDate DESC']",
            "searchContext": "customer",
            "limit": 200,
            "offset": 0
        }
    )

    r.raise_for_status()

    return [
        item for item in r.json().get("data", [])
        if item.get("name") == file.name
        or (item.get("contentProperties") or {})
            .get("md5") == md5
    ]


def show_result(item):
    cp = item.get("contentProperties") or {}

    print("Amazon ID  :", item.get("id"))
    print("Nom distant:", item.get("name"))
    print("MD5 distant:", cp.get("md5"))
    print("Taille     :", cp.get("size"))

    valid = (
        cp.get("md5") == md5
        and cp.get("size") == size
    )

    print("Integrite :", "OK" if valid else "KO")
    return valid


def main():
    jar = httpx.Cookies()

    for key, value in cookies.items():
        jar.set(
            key, value,
            domain="www.amazon.fr",
            path="/"
        )

    with httpx.Client(
        headers=headers,
        cookies=jar,
        timeout=60,
        follow_redirects=False,
        trust_env=False
    ) as client:

        print("\n--- Authentification ---")

        r = client.get(
            f"{BASE}/nodes",
            params=params | {"filters": "isRoot:true"}
        )

        print("HTTP :", r.status_code)
        r.raise_for_status()

        root = r.json()["data"][0]
        parent_id = root["id"]

        print("Racine Amazon : OK")

        print("\n--- Verification avant upload ---")

        existing = find_recent(client)

        if existing:
            print("Fichier deja present sur Amazon")
            valid = show_result(existing[0])
            return 0 if valid else 1

        print("Absent des 200 fichiers les plus recents")

        if not args.execute:
            print("\nDRY-RUN : aucun upload effectue")
            print("Preparation : OK")
            return 0

        print("\n--- Upload ---")

        upload_jar = httpx.Cookies()

        for key, value in cookies.items():
            upload_jar.set(
                key, value,
                domain="content-eu.drive.amazonaws.com",
                path="/"
            )

        with httpx.Client(
            headers=headers,
            cookies=upload_jar,
            timeout=120,
            follow_redirects=False,
            trust_env=False
        ) as uploader:

            response = uploader.post(
                UPLOAD,
                params={
                    "name": file.name,
                    "kind": "FILE",
                    "parentNodeId": parent_id
                },
                content=content
            )

        print("HTTP upload :", response.status_code)

        if response.status_code == 409:
            print("Conflit : fichier potentiellement existant")

        elif response.status_code not in (200, 201, 202):
            print("Upload non confirme")
            return 1

        else:
            print("Upload accepte par Amazon")

            try:
                result = response.json()
                print("Cles de la reponse :", list(result))
            except ValueError:
                print("Reponse non JSON")

        print("\n--- Verification apres upload ---")

        for attempt in range(12):

            found = find_recent(client)

            if found:
                print("Fichier retrouve dans Amazon Photos")
                valid = show_result(found[0])

                if valid:
                    print("\nBILAN : UPLOAD VALIDE")
                    return 0

                return 1

            print(
                f"Indexation en cours : "
                f"{attempt + 1}/12",
                flush=True
            )
            time.sleep(5)

        print("Fichier non retrouve dans l'inventaire recent")
        print("Ne pas relancer l'upload sans verification")
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except httpx.HTTPStatusError as exc:
        print("Erreur HTTP :", exc.response.status_code)
        sys.exit(1)
    except httpx.RequestError as exc:
        print("Erreur reseau :", type(exc).__name__)
        sys.exit(1)
