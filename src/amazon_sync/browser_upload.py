import hashlib
import httpx

from pathlib import Path

from .browser_download import BrowserDownloadClient
from .client import AmazonClient
from .exceptions import (
    ProtocolError,
    UploadUncertainError,
)


class BrowserUploadClient(BrowserDownloadClient):

    def upload(self, path, *, execute=False):

        path = Path(path)

        if path.suffix.lower() not in (".jpg", ".jpeg"):
            raise ProtocolError("Only JPEG for this pilot")

        content = path.read_bytes()
        size = len(content)
        md5 = hashlib.md5(content).hexdigest()

        if not 0 < size <= 5_000_000:
            raise ProtocolError("Invalid pilot file size")

        if not execute:
            return {
                "status": "dry_run",
                "size": size,
                "md5": md5,
            }

        cookies = {
            c["name"]: c["value"]
            for c in self._page.context.cookies(self.ORIGIN)
            if c["name"] in AmazonClient.COOKIE_NAMES
        }

        jar = httpx.Cookies()

        for name in AmazonClient.COOKIE_NAMES:

            if not cookies.get(name):
                raise ProtocolError("Session cookie missing")

            jar.set(
                name,
                cookies[name],
                domain="content-eu.drive.amazonaws.com",
                path="/",
            )

        try:

            with httpx.Client(
                cookies=jar,
                headers=self._headers,
                timeout=120,
                follow_redirects=False,
                trust_env=False,
            ) as uploader:

                response = uploader.post(
                    AmazonClient.UPLOAD_URL,
                    params={
                        "name": path.name,
                        "kind": "FILE",
                        "parentNodeId": self.root_id,
                    },
                    content=content,
                )

        except httpx.RequestError:
            raise UploadUncertainError(
                "Upload result uncertain"
            ) from None

        print("HTTP upload :", response.status_code)

        if response.status_code not in (200, 201):
            raise UploadUncertainError(
                f"Upload HTTP {response.status_code}"
            )

        item = AmazonClient._json(response)
        cp = item.get("contentProperties") or {}

        if (
            not item.get("id")
            or cp.get("size") != size
            or str(cp.get("md5", "")).lower() != md5
        ):
            raise UploadUncertainError(
                "Remote integrity not confirmed"
            )

        return {
            "status": "uploaded",
            "amazon_id": item["id"],
            "size": size,
            "md5": md5,
        }
