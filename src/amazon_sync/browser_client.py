import math
from contextlib import ExitStack
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import (
    sync_playwright,
    Error as PlaywrightError,
)

from .client import AmazonClient
from .download_manager import execution_lock
from .exceptions import (
    AuthenticationError,
    ProtocolError,
    TransientError,
)


RETRY_AFTER_MAX_SECONDS = 2147483647


def retry_after_seconds(value, now=None):

    """Convertit Retry-After en secondes entieres non negatives.

    Formats acceptes : delai entier en secondes ou date HTTP.
    Une date future est arrondie a la seconde superieure, une
    date passee valide est ramenee a 0. Retourne None si
    l'en-tete est absent, invalide, non representable ou
    superieur a RETRY_AFTER_MAX_SECONDS.
    """

    if not isinstance(value, str):
        return None

    text = value.strip()

    if not text:
        return None

    if text.isascii() and text.isdigit():
        try:
            seconds = int(text)
        except ValueError:
            return None

        if seconds > RETRY_AFTER_MAX_SECONDS:
            return None

        return seconds

    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None

    if parsed.tzinfo is None:
        return None

    if now is None:
        now = datetime.now(timezone.utc)

    delta = (parsed - now).total_seconds()

    if delta <= 0:
        return 0

    seconds = math.ceil(delta)

    if seconds > RETRY_AFTER_MAX_SECONDS:
        return None

    return seconds


class BrowserAmazonClient:

    ORIGIN = "https://www.amazon.fr"

    PROFILE = (
        Path.home()
        / ".config/amazon-photos-sync/browser-profile"
    )

    REQUIRED_HEADERS = (
        "x-amzn-sessionid",
        "x-amz-clouddrive-appid",
    )

    def __init__(
        self,
        profile=None,
        headless=True,
        timeout=60000,
    ):

        self.profile = Path(
            profile or self.PROFILE
        )

        self.headless = headless
        self.timeout = timeout
        self.root_id = None

        self._stack = None
        self._page = None
        self._headers = {}

    @staticmethod
    def native_search(response):

        url = urlsplit(response.url)

        return (
            url.scheme == "https"
            and url.netloc == "www.amazon.fr"
            and url.path == "/drive/v1/search"
            and response.request.method == "GET"
            and response.status == 200
        )

    def __enter__(self):

        if self._stack is not None:
            raise RuntimeError(
                "Browser already opened"
            )

        if not self.profile.is_dir():
            raise AuthenticationError(
                "Browser profile missing"
            )

        try:

            with ExitStack() as stack:

                stack.enter_context(
                    execution_lock(
                        self.profile.parent
                        / "browser.lock"
                    )
                )

                p = stack.enter_context(
                    sync_playwright()
                )

                context = (
                    p.chromium.launch_persistent_context(
                        user_data_dir=str(self.profile),
                        channel="chrome",
                        headless=self.headless,
                        accept_downloads=False,
                    )
                )

                stack.callback(context.close)

                page = (
                    context.pages[0]
                    if context.pages
                    else context.new_page()
                )

                with page.expect_response(
                    self.native_search,
                    timeout=self.timeout,
                ) as captured:

                    page.goto(
                        self.ORIGIN + "/photos",
                        wait_until="domcontentloaded",
                        timeout=self.timeout,
                    )

                native = (
                    captured.value.request.all_headers()
                )

                headers = {
                    "Accept": "application/json",
                }

                for key in self.REQUIRED_HEADERS:

                    if not native.get(key):
                        raise AuthenticationError(
                            "Missing session header"
                        )

                    headers[key] = native[key]

                if native.get("x-requested-with"):

                    headers["x-requested-with"] = (
                        native["x-requested-with"]
                    )

                self._page = page
                self._headers = headers
                self._stack = stack.pop_all()

        except PlaywrightError:

            raise AuthenticationError(
                "Browser session unavailable"
            ) 

        return self

    def _get(self, endpoint, params):

        if endpoint not in ("/nodes", "/search"):
            raise ProtocolError(
                "Endpoint not allowed"
            )

        if self._page is None:
            raise RuntimeError(
                "Browser not opened"
            )

        try:

            result = self._page.evaluate("""
                async ({url, params, headers, timeout}) => {

                    const target = new URL(url);

                    if (
                        target.origin !== location.origin ||
                        target.origin !== "https://www.amazon.fr"
                    ) {
                        throw new Error("Origin mismatch");
                    }

                    for (const [k, v] of Object.entries(params)) {
                        target.searchParams.set(k, String(v));
                    }

                    const response = await fetch(target, {
                        method: "GET",
                        headers,
                        credentials: "same-origin",
                        redirect: "error",
                        cache: "no-store",
                        signal: AbortSignal.timeout(timeout)
                    });

                    if (!response.ok) {
                        if (
                            response.status === 429 ||
                            response.status === 503
                        ) {
                            return {
                                status: response.status,
                                retry_after:
                                    response.headers.get("Retry-After"),
                            };
                        }
                        return {status: response.status};
                    }

                    return {
                        status: response.status,
                        data: await response.json()
                    };
                }
            """, {
                "url": self.ORIGIN + "/drive/v1" + endpoint,
                "params": AmazonClient.DEFAULT_PARAMS | params,
                "headers": self._headers,
                "timeout": self.timeout,
            })

        except PlaywrightError:

            raise TransientError(
                "Browser request failed"
            ) from None

        if not isinstance(result, dict):
            raise ProtocolError("Invalid browser response")

        status = result.get("status")

        if status in (401, 403):
            raise AuthenticationError(
                f"Access denied: HTTP {status}"
            )

        if status in AmazonClient.TRANSIENT_CODES:

            present = None
            if status in (429, 503) and "retry_after" in result:
                present = result["retry_after"] is not None

            raise TransientError(
                f"Temporary error: HTTP {status}",
                retry_after_seconds=(
                    retry_after_seconds(result.get("retry_after"))
                    if status in (429, 503)
                    else None
                ),
                retry_after_present=present,
            )

        if status != 200:
            raise ProtocolError(
                f"Unexpected HTTP status: {status}"
            )

        data = result.get("data")

        if not isinstance(data, dict):
            raise ProtocolError(
                "Invalid JSON response"
            )

        return data

    def authenticate(self):

        result = self._get(
            "/nodes",
            {"filters": "isRoot:true"},
        )

        nodes = result.get("data")

        if (
            not isinstance(nodes, list)
            or len(nodes) != 1
            or not isinstance(nodes[0], dict)
            or not isinstance(nodes[0].get("id"), str)
            or not nodes[0]["id"]
        ):

            raise ProtocolError(
                "Amazon root not found"
            )

        self.root_id = nodes[0]["id"]

        return self.root_id

    def search(self, offset=0, limit=200):

        if (
            type(offset) is not int
            or offset < 0
            or type(limit) is not int
            or not 1 <= limit <= 200
        ):

            raise ValueError(
                "Invalid pagination"
            )

        result = self._get(
            "/search",
            {
                "filters": "type:(PHOTOS OR VIDEOS)",
                "sort": "['createdDate DESC']",
                "searchContext": "customer",
                "limit": limit,
                "offset": offset,
            },
        )

        total = result.get("count")
        items = result.get("data")

        if (
            isinstance(total, str)
            and total.isascii()
            and total.isdigit()
        ):
            total = int(total)

        if (
            type(total) is not int
            or total < 0
            or not isinstance(items, list)
            or len(items) != min(
                limit, max(0, total - offset)
            )
        ):

            raise ProtocolError(
                "Invalid inventory response"
            )

        return result | {"count": total}

    def close(self):

        stack = self._stack

        self._stack = None
        self._page = None
        self._headers = {}
        self.root_id = None

        if stack is not None:
            stack.close()

    def __exit__(self, exc_type, exc, tb):

        try:
            self.close()

        except PlaywrightError:

            if exc is not None:
                exc.add_note("Browser cleanup failed")
            else:
                raise ProtocolError(
                    "Browser cleanup failed"
                ) from None
