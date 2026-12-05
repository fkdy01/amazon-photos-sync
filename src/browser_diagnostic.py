import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

os.umask(0o077)

PROFILE = (
    Path.home()
    / ".config/amazon-photos-sync/browser-profile"
)

seen = set()


def inspect_request(request):

    url = urlsplit(request.url)

    if not url.hostname:
        return

    if url.hostname != "www.amazon.fr":
        return

    if "/drive/" not in url.path:
        return

    headers = sorted(request.all_headers().keys())

    key = (
        request.method,
        url.path,
        tuple(headers)
    )

    if key in seen:
        return

    seen.add(key)

    print("\n--- Requete Amazon ---", flush=True)
    print("Methode :", request.method)
    print("Chemin :", url.path)
    print("En-tetes :", ", ".join(headers))

    print(
        "x-amzn-sessionid present :",
        "x-amzn-sessionid" in headers,
        flush=True
    )



def inspect_response(response):

    url = urlsplit(response.url)

    if url.hostname != "www.amazon.fr":
        return

    if url.path not in (
        "/drive/v1/search",
        "/drive/v1/nodes",
        "/drive/v1/account/usage",
    ):
        return

    print(
        "REPONSE :",
        response.request.method,
        url.path,
        "| HTTP :", response.status,
        flush=True
    )


with sync_playwright() as p:

    context = p.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE),
        channel="chrome",
        headless=False,
        accept_downloads=False,
    )

    try:
        context.on("request", inspect_request)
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

        print("\nObservation pendant 30 secondes.")
        print("Navigue normalement dans tes photos.")

        page.wait_for_timeout(30000)

    finally:
        context.close()

print("\nRequetes distinctes observees :", len(seen))
print("BILAN : DIAGNOSTIC TERMINE")
