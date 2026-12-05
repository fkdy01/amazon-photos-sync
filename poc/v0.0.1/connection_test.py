import json
import sys
from pathlib import Path

import httpx

BASE_URL = "https://www.amazon.fr/drive/v1"

COOKIE_FILE = (
    Path.home()
    / ".config/amazon-photos-sync/cookies.json"
)

try:
    cookies = json.loads(COOKIE_FILE.read_text())
except (OSError, ValueError):
    sys.exit("Impossible de lire le fichier cookies.json")

required = ["session-id", "ubid-acbfr", "at-acbfr"]

for name in required:
    if not cookies.get(name):
        sys.exit(f"Cookie manquant : {name}")

print("Cookies : OK")

jar = httpx.Cookies()

for name in required:
    jar.set(
        name,
        cookies[name],
        domain="www.amazon.fr",
        path="/"
    )

headers = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36",
    "x-amzn-sessionid": cookies["session-id"],
    "Accept": "application/json",
}

base_params = {
    "asset": "ALL",
    "tempLink": "false",
    "resourceVersion": "V2",
    "ContentType": "JSON",
}

def get_json(client, endpoint, params):
    response = client.get(
        BASE_URL + endpoint,
        params=base_params | params
    )

    print(f"GET {endpoint} : HTTP {response.status_code}")

    if response.is_redirect:
        sys.exit("Redirection détectée. Authentification à vérifier.")

    if response.status_code in (401, 403):
        sys.exit("Authentification refusée.")

    if response.status_code != 200:
        sys.exit("Erreur HTTP.")

    try:
        return response.json()
    except ValueError:
        sys.exit("Réponse non JSON.")

try:
    with httpx.Client(
        cookies=jar,
        headers=headers,
        timeout=30,
        follow_redirects=False,
        trust_env=False
    ) as client:

        print("\n--- TEST 1 : Authentification ---")

        root = get_json(
            client,
            "/nodes",
            {"filters": "isRoot:true"}
        )

        if not root.get("data"):
            sys.exit("Racine Amazon introuvable.")

        print("Authentification : OK")

        print("\n--- TEST 2 : Inventaire ---")

        result = get_json(
            client,
            "/search",
            {
                "filters": "type:(PHOTOS OR VIDEOS)",
                "sort": "['createdDate DESC']",
                "searchContext": "customer",
                "limit": 5,
                "offset": 0,
            }
        )

        print("Total annoncé :", result.get("count"))

        items = result.get("data") or []

        print("Éléments récupérés :", len(items))

        for i, item in enumerate(items, 1):
            cp = item.get("contentProperties") or {}
            image = cp.get("image") or {}

            print(f"\n--- Élément {i} ---")
            print("Nom       :", item.get("name"))
            print("Taille    :", cp.get("size"))
            print("MD5       :", cp.get("md5"))
            print("Type MIME :", cp.get("contentType"))
            print("Date EXIF :", image.get("dateTimeOriginal"))
            print("Date ajout:", item.get("createdDate"))

        print("\nTest terminé.")

except httpx.RequestError as exc:
    sys.exit(f"Erreur réseau : {type(exc).__name__}")
