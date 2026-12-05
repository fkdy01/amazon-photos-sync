import os
from pathlib import Path
from urllib.parse import urlsplit
from collections import Counter
from datetime import datetime, timezone

from playwright.sync_api import sync_playwright

os.umask(0o077)

PROFILE = (
    Path.home()
    / ".config/amazon-photos-sync/browser-profile"
)

results = Counter()


def inspect_response(response):

    url = urlsplit(response.url)

    if url.hostname != "www.amazon.fr":
        return

    if url.path not in (
        "/drive/v1/search",
        "/drive/v1/account/usage",
    ):
        return

    results[(url.path, response.status)] += 1

    print(
        datetime.now(timezone.utc).isoformat(),
        url.path,
        "| HTTP", response.status,
        flush=True
    )


with sync_playwright() as p:

    context = p.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE),
        channel="chrome",
        headless=True,
        accept_downloads=False,
    )

    try:
        context.on("response", inspect_response)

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

        page.wait_for_timeout(15000)

        print("\n--- BILAN ---")

        for (endpoint, status), count in results.items():
            print(endpoint, status, count)

        if results.get(("/drive/v1/search", 200), 0):
            print("SESSION_HEADLESS_OK")
        else:
            print("SESSION_HEADLESS_NON_VALIDEE")
            raise SystemExit(2)

    finally:
        context.close()
