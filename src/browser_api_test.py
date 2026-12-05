import os
from pathlib import Path

from playwright.sync_api import sync_playwright

os.umask(0o077)

PROFILE = (
    Path.home()
    / ".config/amazon-photos-sync/browser-profile"
)

BASE = "https://www.amazon.fr/drive/v1"

PARAMS = {
    "asset": "ALL",
    "tempLink": "false",
    "resourceVersion": "V2",
    "ContentType": "JSON",
}

with sync_playwright() as p:

    context = p.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE),
        channel="chrome",
        headless=False,
        accept_downloads=False,
    )

    try:
        page = (
            context.pages[0]
            if context.pages
            else context.new_page()
        )

        page.goto(
            "https://www.amazon.fr/photos",
            wait_until="domcontentloaded",
            timeout=60000,
        )

        print("--- TEST 1 : Navigation ---")

        input(
            "Verifie que les photos sont visibles "
            "puis appuie sur Entree..."
        )

        print("\n--- TEST 2 : Authentification API ---")

        response = context.request.get(
            f"{BASE}/nodes",
            params=PARAMS | {
                "filters": "isRoot:true"
            },
            headers={"Accept": "application/json"},
            max_redirects=0,
        )

        print("HTTP :", response.status)

        if response.status != 200:
            raise SystemExit(
                "Authentification API non validee"
            )

        result = response.json()

        if not result.get("data"):
            raise SystemExit("Racine introuvable")

        print("Authentification API : OK")

        print("\n--- TEST 3 : Inventaire ---")

        response = context.request.get(
            f"{BASE}/search",
            params=PARAMS | {
                "filters": "type:(PHOTOS OR VIDEOS)",
                "sort": "['createdDate DESC']",
                "searchContext": "customer",
                "limit": 5,
                "offset": 0,
            },
            headers={"Accept": "application/json"},
            max_redirects=0,
        )

        print("HTTP :", response.status)

        if response.status != 200:
            raise SystemExit("Inventaire non valide")

        result = response.json()

        print("Total Amazon :", result.get("count"))
        print("Elements :", len(result.get("data", [])))

        for item in result.get("data", []):

            cp = item.get("contentProperties") or {}

            print(
                item.get("name"),
                cp.get("size"),
                cp.get("md5"),
            )

        print("\nBILAN : API PLAYWRIGHT VALIDEE")

    finally:
        context.close()
