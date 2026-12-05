import os
from pathlib import Path

from playwright.sync_api import sync_playwright

os.umask(0o077)

PROFILE = (
    Path.home()
    / ".config/amazon-photos-sync/browser-profile"
)

PROFILE.mkdir(
    parents=True,
    exist_ok=True,
    mode=0o700
)

PROFILE.chmod(0o700)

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

        print("Navigateur dedie ouvert.")
        print("Connecte-toi manuellement si necessaire.")
        print("Verifie que tes photos sont visibles.")

        input(
            "\nAppuie sur Entree ici "
            "quand Amazon Photos est accessible..."
        )

        print("Fermeture propre du navigateur.")

    finally:
        context.close()

print("Profil persistant conserve.")
