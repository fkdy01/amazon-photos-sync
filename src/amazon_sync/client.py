import hashlib
import json
import logging
import os
import tempfile
import time

from pathlib import Path
from urllib.parse import quote

import httpx

from .exceptions import (
    AmazonError,
    AuthenticationError,
    NotFoundError,
    TransientError,
    IntegrityError,
    ProtocolError,
    UploadUncertainError,
)


logger = logging.getLogger(__name__)


class AmazonClient:

    BASE_URL = "https://www.amazon.fr/drive/v1"

    UPLOAD_URL = (
        "https://content-eu.drive.amazonaws.com"
        "/cdproxy/nodes"
    )

    COOKIE_FILE = (
        Path.home()
        / ".config/amazon-photos-sync/cookies.json"
    )

    COOKIE_NAMES = (
        "session-id",
        "ubid-acbfr",
        "at-acbfr",
    )

    DEFAULT_PARAMS = {
        "asset": "ALL",
        "tempLink": "false",
        "resourceVersion": "V2",
        "ContentType": "JSON",
    }

    TRANSIENT_CODES = {
        429, 500, 502, 503, 504
    }

    def __init__(
        self,
        cookie_file=None,
        timeout=60,
        retries=3,
    ):
        self.cookie_file = Path(
            cookie_file or self.COOKIE_FILE
        )

        self.timeout = timeout
        self.retries = retries
        self.root_id = None

        self.cookies = self._load_cookies()

        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "x-amzn-sessionid":
                self.cookies["session-id"],
            "Accept": "application/json",
        }

        self.api = httpx.Client(
            headers=self.headers,
            cookies=self._cookie_jar("www.amazon.fr"),
            timeout=self.timeout,
            follow_redirects=False,
            trust_env=False,
        )

        self.downloader = httpx.Client(
            timeout=120,
            follow_redirects=True,
            max_redirects=5,
            event_hooks={
                "request": [self._require_https]
            },
            trust_env=False,
        )

    # -------------------------------
    # Authentification et securite
    # -------------------------------

    def _load_cookies(self):

        try:
            if self.cookie_file.stat().st_mode & 0o077:
                raise AuthenticationError(
                    "Permissions cookies trop ouvertes"
                )

            data = json.loads(
                self.cookie_file.read_text()
            )

        except (OSError, ValueError):
            raise AuthenticationError(
                "Impossible de lire les cookies"
            ) from None

        cookies = {}

        for name in self.COOKIE_NAMES:

            if not isinstance(data.get(name), str):
                raise AuthenticationError(
                    f"Cookie invalide : {name}"
                )

            if not data[name]:
                raise AuthenticationError(
                    f"Cookie vide : {name}"
                )

            cookies[name] = data[name]

        return cookies

    def _cookie_jar(self, domain):

        jar = httpx.Cookies()

        for key, value in self.cookies.items():
            jar.set(
                key,
                value,
                domain=domain,
                path="/",
            )

        return jar

    @staticmethod
    def _require_https(request):

        if request.url.scheme != "https":
            raise ProtocolError(
                "Connexion non HTTPS interdite"
            )

    # -------------------------------
    # Gestion HTTP
    # -------------------------------

    @staticmethod
    def _check_status(response):

        code = response.status_code

        if code in (401, 403):
            raise AuthenticationError(
                f"Acces refuse : HTTP {code}"
            )

        if code == 404:
            raise NotFoundError(
                "Objet introuvable : HTTP 404"
            )

        if code in AmazonClient.TRANSIENT_CODES:
            raise TransientError(
                f"Erreur temporaire : HTTP {code}"
            )

        if not 200 <= code < 300:
            raise ProtocolError(
                f"Reponse inattendue : HTTP {code}"
            )

    def _get(
        self,
        endpoint,
        params=None,
        allow_redirect=False,
    ):

        url = self.BASE_URL + endpoint

        for attempt in range(self.retries + 1):

            try:
                response = self.api.get(
                    url,
                    params=params,
                )

            except httpx.RequestError:

                if attempt >= self.retries:
                    raise TransientError(
                        "Erreur reseau Amazon"
                    ) from None

                time.sleep(2 ** attempt)
                continue

            if (
                response.status_code
                in self.TRANSIENT_CODES
            ):

                if attempt >= self.retries:
                    self._check_status(response)

                delay = min(60, 2 ** (attempt + 1))

                retry_after = response.headers.get(
                    "Retry-After", ""
                )

                if retry_after.isdigit():
                    delay = max(
                        delay,
                        int(retry_after),
                    )

                logger.warning(
                    "HTTP %s : retry dans %ss",
                    response.status_code,
                    delay,
                )

                time.sleep(delay)
                continue

            if allow_redirect and response.is_redirect:
                return response

            self._check_status(response)

            return response

        raise TransientError("Retries epuises")

    @staticmethod
    def _json(response):

        try:
            result = response.json()

        except ValueError:
            raise ProtocolError(
                "Reponse JSON invalide"
            ) from None

        if not isinstance(result, dict):
            raise ProtocolError(
                "Structure JSON inattendue"
            )

        return result

    # -------------------------------
    # Authentification
    # -------------------------------

    def authenticate(self):

        response = self._get(
            "/nodes",
            self.DEFAULT_PARAMS | {
                "filters": "isRoot:true",
            },
        )

        result = self._json(response)
        nodes = result.get("data") or []

        if not nodes or not nodes[0].get("id"):
            raise ProtocolError(
                "Racine Amazon introuvable"
            )

        self.root_id = nodes[0]["id"]

        return self.root_id

    # -------------------------------
    # Inventaire et metadonnees
    # -------------------------------

    def search(self, offset=0, limit=200):

        if offset < 0 or not 1 <= limit <= 200:
            raise ValueError(
                "Pagination invalide"
            )

        response = self._get(
            "/search",
            self.DEFAULT_PARAMS | {
                "filters": "type:(PHOTOS OR VIDEOS)",
                "sort": "['createdDate DESC']",
                "searchContext": "customer",
                "limit": limit,
                "offset": offset,
            },
        )

        result = self._json(response)

        if (
            "count" not in result
            or not isinstance(result.get("data"), list)
        ):
            raise ProtocolError(
                "Structure inventaire invalide"
            )

        return result

    def get_node(self, amazon_id):

        aid = quote(amazon_id, safe="")

        response = self._get(
            f"/nodes/{aid}",
            self.DEFAULT_PARAMS,
        )

        return self._json(response)

    # -------------------------------
    # Controle d'integrite
    # -------------------------------

    @staticmethod
    def verify_file(path, size, md5):

        path = Path(path)

        if not path.is_file():
            return False

        if path.stat().st_size != size:
            return False

        with path.open("rb") as f:
            actual = hashlib.file_digest(
                f, "md5"
            ).hexdigest()

        return actual.lower() == md5.lower()

    # -------------------------------
    # Telechargement
    # -------------------------------

    def download(
        self,
        amazon_id,
        destination,
        metadata=None,
    ):

        destination = Path(destination)

        item = (
            metadata
            if metadata is not None
            else self.get_node(amazon_id)
        )

        if item.get("id") != amazon_id:
            raise ProtocolError(
                "Identifiant incoherent"
            )

        cp = item.get("contentProperties") or {}

        size = cp.get("size")
        md5 = cp.get("md5")
        owner = item.get("ownerId")

        if (
            not isinstance(size, int)
            or size < 0
            or not isinstance(md5, str)
            or len(md5) != 32
            or not owner
        ):
            raise ProtocolError(
                "Metadonnees incompletes"
            )

        if destination.exists():

            if self.verify_file(
                destination, size, md5
            ):
                return {
                    "status": "already_present",
                    "size": size,
                    "md5": md5,
                }

            raise IntegrityError(
                "Destination existante non conforme"
            )

        destination.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        aid = quote(amazon_id, safe="")

        response = self._get(
            f"/nodes/{aid}/contentRedirection",
            {
                "querySuffix": "?download=true",
                "ownerId": owner,
            },
            allow_redirect=True,
        )

        if not response.is_redirect:
            raise ProtocolError(
                "Redirection attendue"
            )

        target = response.headers.get("location")

        if not target:
            raise ProtocolError(
                "URL de telechargement absente"
            )

        if httpx.URL(target).scheme != "https":
            raise ProtocolError(
                "URL non HTTPS interdite"
            )

        part = None
        received = 0
        digest = hashlib.md5()

        try:
            with self.downloader.stream(
                "GET", target
            ) as response:

                self._check_status(response)

                with tempfile.NamedTemporaryFile(
                    dir=destination.parent,
                    prefix=".amazon-sync-",
                    suffix=".part",
                    delete=False,
                ) as output:

                    part = Path(output.name)

                    for chunk in response.iter_bytes():

                        received += len(chunk)

                        if received > size:
                            raise IntegrityError(
                                "Taille maximale depassee"
                            )

                        output.write(chunk)
                        digest.update(chunk)

                    output.flush()
                    os.fsync(output.fileno())

            if (
                received != size
                or digest.hexdigest() != md5.lower()
            ):
                raise IntegrityError(
                    "Taille ou MD5 non conforme"
                )

            # Publication atomique sans ecrasement.
            os.link(part, destination)

            return {
                "status": "downloaded",
                "size": received,
                "md5": digest.hexdigest(),
            }

        except httpx.RequestError:

            raise TransientError(
                "Erreur reseau pendant download"
            ) from None

        finally:

            if part is not None:
                part.unlink(missing_ok=True)

    # -------------------------------
    # Upload
    # -------------------------------

    def upload(self, path, *, execute=False):

        path = Path(path)

        if not path.is_file():
            raise FileNotFoundError(path)

        size = path.stat().st_size

        with path.open("rb") as f:
            md5 = hashlib.file_digest(
                f, "md5"
            ).hexdigest()

        if not execute:
            return {
                "status": "dry_run",
                "filename": path.name,
                "size": size,
                "md5": md5,
            }

        parent_id = (
            self.root_id or self.authenticate()
        )

        try:
            with httpx.Client(
                headers=self.headers,
                cookies=self._cookie_jar(
                    "content-eu.drive.amazonaws.com"
                ),
                timeout=120,
                follow_redirects=False,
                trust_env=False,
            ) as uploader:

                with path.open("rb") as f:

                    response = uploader.post(
                        self.UPLOAD_URL,
                        params={
                            "name": path.name,
                            "kind": "FILE",
                            "parentNodeId": parent_id,
                        },
                        headers={
                            "Content-Length": str(size),
                        },
                        content=iter(
                            lambda: f.read(1024 * 1024),
                            b"",
                        ),
                    )

        except httpx.RequestError:

            raise UploadUncertainError(
                "Upload incertain : verifier Amazon "
                "avant toute nouvelle tentative"
            ) from None

        if response.status_code == 409:
            raise UploadUncertainError(
                "Conflit Amazon : verifier inventaire"
            )

        if response.status_code in (401, 403):
            self._check_status(response)

        if response.status_code not in (200, 201):
            raise UploadUncertainError(
                f"Upload non confirme : "
                f"HTTP {response.status_code}"
            )

        try:
            item = self._json(response)

        except ProtocolError:
            raise UploadUncertainError(
                "Upload accepte mais reponse invalide"
            ) from None

        cp = item.get("contentProperties") or {}

        if (
            not item.get("id")
            or cp.get("size") != size
            or str(cp.get("md5", "")).lower() != md5
        ):
            raise UploadUncertainError(
                "Upload accepte mais integrite "
                "distante non confirmee"
            )

        return {
            "status": "uploaded",
            "amazon_id": item["id"],
            "size": size,
            "md5": md5,
        }

    # -------------------------------
    # Cycle de vie du client
    # -------------------------------

    def close(self):

        self.api.close()
        self.downloader.close()

    def __enter__(self):

        return self

    def __exit__(self, exc_type, exc, tb):

        self.close()
