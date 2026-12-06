import re
import httpx

from .browser_client import BrowserAmazonClient
from .client import AmazonClient
from .exceptions import ProtocolError, TransientError
from playwright.sync_api import Error as PlaywrightError


class BrowserDownloadClient(BrowserAmazonClient):

    verify_file = staticmethod(AmazonClient.verify_file)
    _check_status = staticmethod(AmazonClient._check_status)

    def request(self, endpoint, params):

        try:
            return self._page.context.request.get(
                self.ORIGIN + "/drive/v1" + endpoint,
                params=params,
                headers=self._headers,
                max_redirects=0,
                timeout=self.timeout,
            )

        except PlaywrightError:
            raise TransientError(
                "Browser download request failed"
            ) from None

    def get_node(self, amazon_id):

        if not re.fullmatch(r"[A-Za-z0-9_-]+", amazon_id):
            raise ProtocolError("Invalid asset ID")

        response = self.request(
            f"/nodes/{amazon_id}",
            AmazonClient.DEFAULT_PARAMS,
        )

        try:
            self._check_status(httpx.Response(response.status))

            item = response.json()

            if not isinstance(item, dict):
                raise ProtocolError("Invalid metadata")

            return item

        finally:
            response.dispose()

    def _get(self, endpoint, params, allow_redirect=False):

        if not allow_redirect:
            return super()._get(endpoint, params)

        if not re.fullmatch(
            r"/nodes/[A-Za-z0-9_-]+/contentRedirection",
            endpoint,
        ):
            raise ProtocolError("Invalid download endpoint")

        response = self.request(endpoint, params)

        try:
            result = httpx.Response(
                response.status,
                headers={
                    "location": response.headers.get(
                        "location", ""
                    )
                },
            )

            if not result.is_redirect:
                self._check_status(result)

            return result

        finally:
            response.dispose()

    def download(self, amazon_id, destination, metadata=None):

        item = metadata or self.get_node(amazon_id)

        mime = (
            item.get("contentProperties") or {}
        ).get("contentType", "")

        if not mime.startswith("image/"):
            raise ProtocolError("Only photos allowed")

        with httpx.Client(
            timeout=120,
            follow_redirects=True,
            max_redirects=5,
            event_hooks={
                "request": [AmazonClient._require_https]
            },
            trust_env=False,
        ) as downloader:

            self.downloader = downloader

            return AmazonClient.download(
                self,
                amazon_id,
                destination,
                metadata=item,
            )
