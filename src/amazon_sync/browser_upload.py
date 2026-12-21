import hashlib
import httpx
import os
import stat

from pathlib import Path

from .browser_download import BrowserDownloadClient
from .client import AmazonClient
from .exceptions import (
    IntegrityError,
    ProtocolError,
    UploadUncertainError,
)


# Perimetre photographique d'upload qualifie (D56=B) : formats et
# plafond uniques partages par le moteur et la console UPLOAD_SYNC.
# CR2, WebP et autres formats photographiques restent hors de ce
# perimetre jusqu'a qualification separee ; aucune video.
SUPPORTED_UPLOAD_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".heic",
})
MAX_UPLOAD_BYTES = 25_000_000


def _open_source(path):
    """Ouvre la source sans suivre aucun lien symbolique : chaque
    composant est ouvert par openat depuis le descripteur du
    precedent (O_DIRECTORY pour les repertoires parents,
    O_NOFOLLOW partout). Chaque descripteur de repertoire est
    ferme des que le suivant est ouvert, et le dernier via
    finally, en cas de succes comme d'erreur ; seul le
    descripteur du fichier final revient a l'appelant. Toute
    divergence (lien, disparition, droit refuse) est un refus,
    jamais une lecture."""

    path = Path(path)

    if not path.is_absolute() or len(path.parts) < 2:
        raise IntegrityError("Chemin source invalide")

    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)

    try:

        for component in path.parts[1:-1]:

            next_fd = os.open(
                component,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=fd,
            )
            os.close(fd)
            fd = next_fd

        file_fd = os.open(
            path.parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW,
            dir_fd=fd,
        )

    except OSError:
        raise IntegrityError(
            "Source upload hors perimetre"
        ) from None
    finally:
        os.close(fd)

    return file_fd


class BrowserUploadClient(BrowserDownloadClient):

    def upload(self, path, *, execute=False, remote_name=None,
               expected_md5=None, expected_size=None):
        """Attendus facultatifs (identite confirmee en amont) : les
        octets reellement lus doivent correspondre avant tout POST."""

        path = Path(path)
        remote_name = remote_name or path.name

        if (Path(remote_name).name != remote_name
                or Path(remote_name).suffix.lower() != path.suffix.lower()):
            raise ProtocolError("Invalid remote filename")

        extension = path.suffix.lower()

        if extension not in SUPPORTED_UPLOAD_EXTENSIONS:
            raise ProtocolError("Unsupported photo format")

        # FIX03 : ouverture sure, au plus pres de la lecture
        # effective et avant tout POST. O_NOFOLLOW sur le seul
        # composant final ne protegeait pas du remplacement d'un
        # repertoire parent : chaque composant est desormais
        # ouvert par descripteur (openat), O_DIRECTORY pour les
        # repertoires et O_NOFOLLOW partout, sans suivre aucun
        # lien symbolique. Lecture bornee au plafond autorise (le
        # controle de taille existant rejette tout depassement).
        fd = _open_source(path)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                raise IntegrityError(
                    "Source upload non reguliere"
                )
            with os.fdopen(fd, "rb") as handle:
                content = handle.read(MAX_UPLOAD_BYTES + 1)
        except IntegrityError:
            raise
        except OSError:
            raise IntegrityError(
                "Source upload illisible"
            ) from None

        if extension == ".png" and not content.startswith(
            b"\x89PNG\r\n\x1a\n"
        ):
            raise ProtocolError("Invalid PNG signature")

        if extension == ".gif" and not content.startswith(
            (b"GIF87a", b"GIF89a")
        ):
            raise ProtocolError("Invalid GIF signature")

        if extension == ".heic" and content[4:8] != b"ftyp":
            raise ProtocolError("Invalid HEIC signature")

        size = len(content)
        md5 = hashlib.md5(content).hexdigest()

        if not 0 < size <= MAX_UPLOAD_BYTES:
            raise ProtocolError("Invalid photo file size")

        # F01 : comparaison de l'identite attendue aux octets
        # reels qui seraient transmis, avant tout POST. Une
        # lecture divergente est refusee, jamais envoyee.
        if (
            expected_md5 is not None
            and md5 != str(expected_md5).lower()
        ):
            raise IntegrityError("Contenu divergent avant envoi")
        if expected_size is not None and size != expected_size:
            raise IntegrityError("Contenu divergent avant envoi")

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
                        "name": remote_name,
                        "kind": "FILE",
                        "parentNodeId": self.root_id,
                    },
                    content=content,
                )

        except httpx.RequestError:
            raise UploadUncertainError(
                "Upload result uncertain"
            ) from None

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
