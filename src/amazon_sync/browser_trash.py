"""Connecteur corbeille native Amazon (L8-03).

Protocole observe par l'interface Amazon puis verifie par
Desktop sur le seul temoin autorise 75648 : PATCH
https://www.amazon.fr/drive/v1/trash avec le corps exact
{"recurse":"true","op":"add","conflictResolution":"RENAME",
"value":[ID],"resourceVersion":"V2","ContentType":"JSON"} et
reponse HTTP 202 ; GET /nodes/{ID} renvoie ensuite le meme id,
MD5, taille, kind FILE et status TRASH. Le 202 est une attente
de preuve, jamais une preuve : seul le status TRASH confirme
la sortie de galerie. Aucune purge, aucune autre route, aucun
retry POST/PATCH, aucune deletion reelle dans ce module.
"""

import re
import time

from .account_identity import load_anchor
from .browser_download import BrowserDownloadClient
from .client import AmazonClient
from .exceptions import (
    AuthenticationError,
    NotFoundError,
    ProtocolError,
    TransientError,
)
from .inventory_qualification import (
    fingerprint,
    read_identity,
)
from playwright.sync_api import Error as PlaywrightError


ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
MD5_PATTERN = re.compile(r"[a-f0-9]{32}")


class BrowserTrashClient(BrowserDownloadClient):
    """Corbeille native sur la session browser existante.

    Contrat attendu par le moteur de suppression : identity(
    amazon_id) -> tuple(md5, taille) ou None, move_to_trash(
    amazon_id) -> PATCH unique, in_gallery(amazon_id) -> False
    uniquement sur preuve TRASH ; toute autre issue est une
    erreur (local conserve)."""

    TRASH_ENDPOINT = "/drive/v1/trash"
    TRASH_POLL_READS = 3
    TRASH_POLL_DELAY = 1.0

    def __init__(
        self,
        anchor_path,
        profile=None,
        headless=True,
        timeout=60000,
    ):

        super().__init__(
            profile=profile,
            headless=headless,
            timeout=timeout,
        )

        self.anchor_path = anchor_path
        self._qualified = None

    def _check_account(self):

        anchor = load_anchor(self.anchor_path)
        identity = read_identity(self)

        if (
            fingerprint(identity)
            != anchor["account_fingerprint"]
        ):
            raise AuthenticationError(
                "Amazon account mismatch"
            )

        if (
            fingerprint(identity[1])
            != anchor["owner_fingerprint"]
        ):
            raise AuthenticationError(
                "Amazon owner mismatch"
            )

        return identity

    @staticmethod
    def _require_node(item, amazon_id, owner):

        if (
            item.get("id") != amazon_id
            or item.get("ownerId") != owner
        ):
            raise ProtocolError(
                "Remote identity mismatch"
            )

        if item.get("kind") != "FILE":
            raise ProtocolError(
                "Remote node not a file"
            )

    @staticmethod
    def _node_identity(item):

        properties = item.get("contentProperties") or {}
        md5 = properties.get("md5")
        size = properties.get("size")

        if (
            not isinstance(md5, str)
            or MD5_PATTERN.fullmatch(md5) is None
        ):
            raise ProtocolError("Invalid remote MD5")

        if type(size) is not int or size < 0:
            raise ProtocolError("Invalid remote size")

        return md5, size

    def identity(self, amazon_id):

        if (
            not isinstance(amazon_id, str)
            or ID_PATTERN.fullmatch(amazon_id) is None
        ):
            raise ProtocolError("Invalid asset ID")

        identity = self._check_account()
        item = self.get_node(amazon_id)

        self._require_node(
            item, amazon_id, identity[1]
        )

        status = item.get("status")

        if status == "TRASH":
            return None

        if status != "AVAILABLE":
            raise ProtocolError(
                "Unexpected remote status"
            )

        # Le temoin qualifie etait un fichier photographique :
        # type MIME image attendu avant toute qualification.
        mime = (item.get("contentProperties") or {}).get(
            "contentType"
        )

        if not isinstance(mime, str) or not mime.startswith("image/"):
            raise ProtocolError(
                "Remote node not a photo"
            )

        md5, size = self._node_identity(item)

        self._qualified = {
            "id": amazon_id,
            "owner": identity[1],
            "md5": md5,
            "size": size,
        }

        return md5, size

    def move_to_trash(self, amazon_id):

        qualified = self._qualified

        if (
            qualified is None
            or amazon_id != qualified["id"]
            or qualified.get("patched")
        ):
            raise ProtocolError(
                "Asset not freshly qualified"
            )

        body = {
            "recurse": "true",
            "op": "add",
            "conflictResolution": "RENAME",
            "value": [amazon_id],
            "resourceVersion": "V2",
            "ContentType": "JSON",
        }

        # Tentative consommee avant tout envoi : exception ou
        # code non 2xx n'autorisent jamais un second PATCH sur
        # la meme qualification.
        qualified["patched"] = True

        try:

            response = self._page.context.request.fetch(
                self.ORIGIN + self.TRASH_ENDPOINT,
                method="PATCH",
                data=body,
                headers=self._headers,
                max_redirects=0,
                timeout=self.timeout,
            )

        except PlaywrightError:

            raise TransientError(
                "Trash request failed"
            ) from None

        try:

            status = response.status

            if status in (200, 202, 204):

                # 202 observe : attente de preuve, jamais
                # preuve en soi. Un seul PATCH, aucun retry.
                return

            if status in (401, 403):
                raise AuthenticationError(
                    f"Access denied: HTTP {status}"
                )

            if status == 404:
                raise NotFoundError(
                    "Object not found: HTTP 404"
                )

            if status in AmazonClient.TRANSIENT_CODES:
                raise TransientError(
                    f"Temporary error: HTTP {status}"
                )

            raise ProtocolError(
                f"Unexpected HTTP status: {status}"
            )

        finally:
            response.dispose()

    def in_gallery(self, amazon_id):

        qualified = self._qualified

        if qualified is None or amazon_id != qualified["id"]:
            raise ProtocolError(
                "Asset not freshly qualified"
            )

        for attempt in range(self.TRASH_POLL_READS):

            item = self.get_node(amazon_id)

            self._require_node(
                item, amazon_id, qualified["owner"]
            )

            if self._node_identity(item) != (
                qualified["md5"], qualified["size"]
            ):
                raise ProtocolError(
                    "Remote identity mismatch"
                )

            status = item.get("status")

            if status == "TRASH":
                return False

            if status != "AVAILABLE":
                raise ProtocolError(
                    "Unexpected remote status"
                )

            # AVAILABLE : lectures de confirmation bornees,
            # jamais un False sans preuve TRASH.
            if attempt + 1 < self.TRASH_POLL_READS:
                time.sleep(self.TRASH_POLL_DELAY)

        raise ProtocolError(
            "Trash removal not confirmed"
        )
