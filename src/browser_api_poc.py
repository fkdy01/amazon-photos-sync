import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

os.umask(0o077)

PROFILE = (
    Path.home()
    / ".config/amazon-photos-sync/browser-profile"
)

ORIGIN = "https://www.amazon.fr"
BASE = ORIGIN + "/drive/v1"

PARAMS = {
    "asset": "ALL",
    "tempLink": "false",
    "resourceVersion": "V2",
    "ContentType": "JSON",
}

ALLOWED_HEADERS = (
    "x-amzn-sessionid",
    "x-amz-clouddrive-appid",
    "x-requested-with",
)


def native_search(response):

    url = urlsplit(response.url)

    return (
        url.scheme == "https"
        and url.netloc == "www.amazon.fr"
        and url.path == "/drive/v1/search"
        and response.request.method == "GET"
        and response.status == 200
    )


def api_get(page, endpoint, params, headers):

    if endpoint not in ("/nodes", "/search"):
        raise RuntimeError("Endpoint interdit")

    result = page.evaluate("""
        async ({url, params, headers}) => {

            const target = new URL(url);

            if (target.origin !== location.origin ||
                target.origin !== "https://www.amazon.fr") {
                throw new Error("Origin mismatch");
            }

            for (const [key, value] of Object.entries(params)) {
                target.searchParams.set(key, String(value));
            }

            const response = await fetch(target, {
                method: "GET",
                headers,
                credentials: "same-origin",
                redirect: "error",
                cache: "no-store",
                signal: AbortSignal.timeout(60000)
            });

            if (!response.ok) {
                return {status: response.status};
            }

            return {
                status: response.status,
                data: await response.json()
            };
        }
    """, {
        "url": BASE + endpoint,
        "params": PARAMS | params,
        "headers": headers,
    })

    print(
        endpoint,
        "| HTTP", result["status"],
        flush=True
    )

    if result["status"] != 200:
        raise RuntimeError(
            f"API refusee : HTTP {result['status']}"
        )

    return result["data"]


with sync_playwright() as p:

    context = p.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE),
        channel="chrome",
        headless=True,
        accept_downloads=False,
    )

    try:

        page = (
            context.pages[0]
            if context.pages
            else context.new_page()
        )

        print("=== TEST 1 : SESSION NATIVE ===")

        with page.expect_response(
            native_search,
            timeout=60000,
        ) as captured:

            page.goto(
                ORIGIN + "/photos",
                wait_until="domcontentloaded",
                timeout=60000,
            )

        native_headers = (
            captured.value.request.all_headers()
        )

        headers = {
            key: native_headers[key]
            for key in ALLOWED_HEADERS
            if key in native_headers
        }

        headers["Accept"] = "application/json"

        print("Session native : OK")
        print(
            "En-tetes applicatifs presents :",
            sorted(headers)
        )

        print("\n=== TEST 2 : RACINE AMAZON ===")

        root = api_get(
            page,
            "/nodes",
            {"filters": "isRoot:true"},
            headers,
        )

        nodes = root.get("data") or []

        if not nodes or not nodes[0].get("id"):
            raise RuntimeError("Racine introuvable")

        print("Racine : OK")

        print("\n=== TEST 3 : PAGINATION ===")

        seen = set()
        expected = None

        for offset in (0, 5):

            result = api_get(
                page,
                "/search",
                {
                    "filters": "type:(PHOTOS OR VIDEOS)",
                    "sort": "['createdDate DESC']",
                    "searchContext": "customer",
                    "limit": 5,
                    "offset": offset,
                },
                headers,
            )

            total = int(result["count"])
            items = result["data"]

            if expected is None:
                expected = total

            if total != expected:
                raise RuntimeError("Count changed")

            if len(items) != 5:
                raise RuntimeError("Invalid page size")

            for item in items:

                aid = item.get("id")
                cp = item.get("contentProperties") or {}

                if not aid or aid in seen:
                    raise RuntimeError("Invalid asset ID")

                if (
                    not isinstance(cp.get("md5"), str)
                    or len(cp["md5"]) != 32
                    or type(cp.get("size")) is not int
                    or cp["size"] < 0
                ):
                    raise RuntimeError("Invalid metadata")

                seen.add(aid)

            print(
                f"Offset={offset} "
                f"Elements={len(items)} "
                f"Total={total}"
            )

        print("\n=== BILAN ===")
        print("Total Amazon :", expected)
        print("Contenus distincts :", len(seen))
        print("BROWSER_API_POC_OK")

    finally:
        context.close()
