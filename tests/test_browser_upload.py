"""Qualification hors-ligne du client d'upload navigateur.

Aucun reseau, aucune session, aucune photo reelle : seul le
parcours de qualification locale (formats, signatures, tailles,
noms distants) est examine via dry_run.
"""

import hashlib
from types import SimpleNamespace
import os
import sys
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

from amazon_sync import browser_upload
from amazon_sync.browser_upload import BrowserUploadClient
from amazon_sync.client import AmazonClient
from amazon_sync.exceptions import (
    IntegrityError,
    ProtocolError,
)


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
GIF_SIGNATURE = b"GIF89a"
HEIC_CONTENT = b"\x00\x00\x00\x00ftypheic" + b"contenu"


def make_client():
    """Instance sans initialisation reseau : seul upload() dry_run
    est utilise."""
    return BrowserUploadClient.__new__(BrowserUploadClient)


def write(tmp_path, name, payload):
    path = tmp_path / name
    path.write_bytes(payload)
    return path


@pytest.mark.parametrize("name,payload", [
    ("photo.jpg", b"contenu jpeg synthetique"),
    ("photo.jpeg", b"contenu jpeg synthetique"),
    ("photo.png", PNG_SIGNATURE + b"contenu"),
    ("photo.gif", GIF_SIGNATURE + b"contenu"),
    ("photo.heic", HEIC_CONTENT),
])
def test_upload_formats_supportes(tmp_path, name, payload):
    client = make_client()
    result = client.upload(
        write(tmp_path, name, payload), execute=False
    )
    assert result["status"] == "dry_run"
    assert result["size"] == len(payload)
    assert result["md5"] == hashlib.md5(payload).hexdigest()


@pytest.mark.parametrize("name,payload", [
    ("photo.webp", b"RIFFxxxxWEBP"),
    ("photo.cr2", b"II*\x00CR2 synthetique"),
    ("photo.mp4", b"video synthetique"),
    ("photo.txt", b"texte"),
])
def test_upload_formats_refuses(tmp_path, name, payload):
    client = make_client()
    with pytest.raises(ProtocolError):
        client.upload(write(tmp_path, name, payload), execute=False)


def test_upload_signatures_invalides(tmp_path):
    client = make_client()
    with pytest.raises(ProtocolError):
        client.upload(
            write(tmp_path, "photo.png", b"pas un png"),
            execute=False,
        )
    with pytest.raises(ProtocolError):
        client.upload(
            write(tmp_path, "photo.gif", b"pas un gif"),
            execute=False,
        )
    with pytest.raises(ProtocolError):
        client.upload(
            write(tmp_path, "photo.heic", b"pas un heic"),
            execute=False,
        )


def test_upload_vide_refuse(tmp_path):
    client = make_client()
    with pytest.raises(ProtocolError):
        client.upload(write(tmp_path, "photo.jpg", b""), execute=False)


def test_upload_plafond_refuse(tmp_path, monkeypatch):
    client = make_client()
    monkeypatch.setattr(browser_upload, "MAX_UPLOAD_BYTES", 4)
    with pytest.raises(ProtocolError):
        client.upload(
            write(tmp_path, "photo.jpg", b"trop volumineux"),
            execute=False,
        )


def test_upload_nom_distant_invalide(tmp_path):
    client = make_client()
    path = write(tmp_path, "photo.jpg", b"contenu")
    with pytest.raises(ProtocolError):
        client.upload(
            path, execute=False, remote_name="sous/photo.jpg"
        )
    with pytest.raises(ProtocolError):
        client.upload(
            path, execute=False, remote_name="photo.png"
        )


def test_perimetre_qualifie_declaratif():
    """Le perimetre D56=B est unique et partage ; aucune video."""
    assert browser_upload.SUPPORTED_UPLOAD_EXTENSIONS == frozenset({
        ".jpg", ".jpeg", ".png", ".gif", ".heic",
    })
    assert browser_upload.MAX_UPLOAD_BYTES == 25_000_000


# ------------------------------------------------------------------
# F01 : identite attendue comparee aux octets reellement transmis,
# avant tout POST. Le veritable BrowserUploadClient est teste ici
# avec un HTTP simule (aucun reseau).
# ------------------------------------------------------------------

def make_http_client(monkeypatch, posts, response_item=None):
    """Vrai client sans session ni reseau : HTTP simule capture les
    POST et repond avec l'actif synthetique donne."""

    class FakeContext:

        @staticmethod
        def cookies(origin):
            return [
                {"name": name, "value": f"valeur-{name}"}
                for name in AmazonClient.COOKIE_NAMES
            ]

    class FakeResponse:

        status_code = 201

        def json(self):
            return response_item or {}

    class FakeUploader:

        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def post(self, url, params=None, content=None):
            posts.append({"url": url, "params": params,
                          "content": content})
            return FakeResponse()

    monkeypatch.setattr(browser_upload.httpx, "Client", FakeUploader)

    client = make_client()
    client._headers = {"User-Agent": "test"}
    client.root_id = "root-test"
    client._page = SimpleNamespace(context=FakeContext())
    return client


def test_upload_identite_attendue_divergente_zero_post(
    tmp_path, monkeypatch
):
    """Divergence md5 ou taille : refus avant tout POST ; le HTTP
    simule n'est jamais sollicite."""
    posts = []
    client = make_http_client(monkeypatch, posts)
    path = write(tmp_path, "photo.jpg", b"AAAA")

    with pytest.raises(IntegrityError):
        client.upload(
            path, execute=True,
            expected_md5=hashlib.md5(b"BBBB").hexdigest(),
            expected_size=4,
        )
    with pytest.raises(IntegrityError):
        client.upload(
            path, execute=True,
            expected_md5=hashlib.md5(b"AAAA").hexdigest(),
            expected_size=5,
        )
    # Simulation de dry_run : la divergence est signalee aussi.
    with pytest.raises(IntegrityError):
        client.upload(
            path, execute=False,
            expected_md5=hashlib.md5(b"BBBB").hexdigest(),
        )
    assert posts == []


def test_upload_identite_attendue_conforme_poste(tmp_path, monkeypatch):
    """Identite conforme : le POST emporte exactement les octets
    verifies et l'actif distant est confirme."""
    payload = b"contenu jpeg synchrone"
    md5 = hashlib.md5(payload).hexdigest()
    posts = []
    client = make_http_client(
        monkeypatch, posts,
        response_item={
            "id": "remote-1",
            "contentProperties": {"md5": md5, "size": len(payload)},
        },
    )
    path = write(tmp_path, "photo.jpg", payload)

    result = client.upload(
        path, execute=True,
        expected_md5=md5, expected_size=len(payload),
    )

    assert result == {
        "status": "uploaded",
        "amazon_id": "remote-1",
        "size": len(payload),
        "md5": md5,
    }
    assert len(posts) == 1
    assert posts[0]["content"] == payload
    assert posts[0]["params"]["name"] == "photo.jpg"


def test_upload_symlink_refuse_zero_post(tmp_path, monkeypatch):
    """F02 (reproduction independante) : fichier qualifie remplace
    pendant le parcours par un lien symbolique pointant hors du
    perimetre, avec exactement memes MD5 et taille. Le veritable
    BrowserUploadClient, avec HTTP simule, refuse la source :
    ZERO POST."""
    posts = []
    client = make_http_client(monkeypatch, posts)
    payload = b"AAAA"
    path = write(tmp_path, "photo.jpg", payload)
    hors = tmp_path / "hors-perimetre.jpg"
    hors.write_bytes(payload)
    assert hashlib.md5(hors.read_bytes()).hexdigest() == \
        hashlib.md5(payload).hexdigest()
    path.unlink()
    path.symlink_to(hors)

    with pytest.raises(IntegrityError):
        client.upload(
            path, execute=True,
            expected_md5=hashlib.md5(payload).hexdigest(),
            expected_size=len(payload),
        )
    assert posts == []


def test_upload_source_non_reguliere_refusee_zero_post(
    tmp_path, monkeypatch
):
    """F02 : un fichier non regulier (ici un dossier) est refuse
    sans lecture ni POST."""
    posts = []
    client = make_http_client(monkeypatch, posts)
    dossier = tmp_path / "photo.jpg"
    dossier.mkdir()

    with pytest.raises(IntegrityError):
        client.upload(dossier, execute=True)
    assert posts == []


def test_upload_parent_symlink_refuse_zero_post(tmp_path, monkeypatch):
    """FIX03 (reproduction independante) : repertoire parent remplace
    par un lien symbolique vers un repertoire externe ; la cible
    photo.jpg a exactement memes MD5 et taille. O_NOFOLLOW sur le
    seul composant final ne suffisait pas ; l'ouverture par
    descripteurs refuse le parent : ZERO POST."""
    posts = []
    client = make_http_client(monkeypatch, posts)
    payload = b"AAAA"
    scope = tmp_path / "scope"
    parent = scope / "parent"
    parent.mkdir(parents=True)
    photo = parent / "photo.jpg"
    photo.write_bytes(payload)
    externe = tmp_path / "externe"
    externe.mkdir()
    (externe / "photo.jpg").write_bytes(payload)
    assert (externe / "photo.jpg").read_bytes() == payload
    photo.unlink()
    parent.rmdir()
    (scope / "parent").symlink_to(externe)

    with pytest.raises(IntegrityError):
        client.upload(
            photo, execute=True,
            expected_md5=hashlib.md5(payload).hexdigest(),
            expected_size=len(payload),
        )
    assert posts == []


def test_upload_chemin_nominal_preserve(tmp_path, monkeypatch):
    """FIX03 : le cas nominal (chemin absolu regulier, sans lien)
    reste accepted : POST exact avec les octets verifies."""
    payload = b"\x89PNG\r\n\x1a\ncontenu nominal"
    md5 = hashlib.md5(payload).hexdigest()
    posts = []
    client = make_http_client(
        monkeypatch, posts,
        response_item={
            "id": "remote-1",
            "contentProperties": {"md5": md5, "size": len(payload)},
        },
    )
    sous = tmp_path / "scope" / "parent"
    sous.mkdir(parents=True)
    photo = sous / "photo.png"
    photo.write_bytes(payload)

    result = client.upload(
        photo, execute=True, expected_md5=md5,
        expected_size=len(payload),
    )

    assert result["status"] == "uploaded"
    assert len(posts) == 1
    assert posts[0]["content"] == payload


def test_open_source_sans_fuite_descripteurs(tmp_path):
    """Correction de fuite (reproduction independante) : 100
    ouvertures/fermetures de sources ne laissent aucun
    descripteur superflu ; comptage via /proc/self/fd."""
    from amazon_sync.browser_upload import _open_source

    scope = tmp_path / "scope" / "parent"
    scope.mkdir(parents=True)
    photo = scope / "photo.jpg"
    photo.write_bytes(b"AAAA")

    before = len(os.listdir("/proc/self/fd"))

    for _ in range(100):
        fd = _open_source(photo)
        os.close(fd)

    after = len(os.listdir("/proc/self/fd"))

    assert after == before


def test_open_source_sans_fuite_descripteurs_en_erreur(tmp_path):
    """La fuite ne doit pas survenir non plus sur le chemin
    d'erreur (parent devenu lien symbolique)."""
    from amazon_sync.browser_upload import _open_source

    scope = tmp_path / "scope" / "parent"
    scope.mkdir(parents=True)
    photo = scope / "photo.jpg"
    photo.write_bytes(b"AAAA")
    externe = tmp_path / "externe"
    externe.mkdir()
    (externe / "photo.jpg").write_bytes(b"AAAA")
    photo.unlink()
    scope.rmdir()
    scope.symlink_to(externe)

    before = len(os.listdir("/proc/self/fd"))

    for _ in range(100):
        with pytest.raises(IntegrityError):
            _open_source(photo)

    after = len(os.listdir("/proc/self/fd"))

    assert after == before
