"""Qualification hors-ligne du connecteur corbeille native.

Aucun reseau, aucune session, aucune photo reelle : le protocole
observe (PATCH /drive/v1/trash -> HTTP 202 puis GET /nodes/{ID}
status TRASH) est rejoue avec des reponses synthetiques. Le 202
ne doit jamais produire de preuve ; seule la preuve TRASH vaut
False, toute autre issue est une erreur.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.browser_trash import BrowserTrashClient
from amazon_sync.exceptions import (
    AuthenticationError,
    NotFoundError,
    ProtocolError,
    TransientError,
)
from amazon_sync.inventory_qualification import fingerprint
from playwright.sync_api import Error as PlaywrightError


AMAZON_ID = "75648"
OTHER_ID = "99999"
MD5 = "9e27f20b3e122d07cf47a70e7ad0169a"
SIZE = 36228
ROOT_ID = "root-1"
OWNER = "owner-1"


class FakeResponse:

    def __init__(self, status, payload=None):
        self.status = status
        self._payload = payload
        self.disposed = False

    def json(self):

        if isinstance(self._payload, Exception):
            raise self._payload

        return self._payload

    def dispose(self):
        self.disposed = True


class FakeRequestContext:

    def __init__(self):
        self.gets = []
        self.fetches = []
        self.get_responses = []
        self.fetch_responses = []

    def _take(self, queue, default):

        if len(queue) > 1:
            return queue.pop(0)

        if queue:
            return queue[0]

        return default

    def get(self, url, params=None, headers=None,
            max_redirects=None, timeout=None):

        self.gets.append({
            "url": url,
            "params": params,
            "headers": headers,
            "max_redirects": max_redirects,
        })

        return self._take(
            self.get_responses, FakeResponse(200, node())
        )

    def fetch(self, url, method=None, data=None,
              headers=None, max_redirects=None, timeout=None):

        self.fetches.append({
            "url": url,
            "method": method,
            "data": data,
            "headers": headers,
            "max_redirects": max_redirects,
        })

        response = self._take(
            self.fetch_responses, FakeResponse(202)
        )

        if isinstance(response, Exception):
            raise response

        return response


class FakeContext:

    def __init__(self):
        self.request = FakeRequestContext()


class FakePage:

    def __init__(self, owner=OWNER):
        self.context = FakeContext()
        self.evaluates = []
        self._root = {
            "status": 200,
            "data": {
                "data": [{
                    "id": ROOT_ID,
                    "ownerId": owner,
                }],
            },
        }

    def evaluate(self, script, args):
        self.evaluates.append(args)

        if isinstance(self._root, Exception):
            raise self._root

        return self._root


def node(aid=AMAZON_ID, md5=MD5, size=SIZE,
         status="AVAILABLE", owner=OWNER, kind="FILE"):

    return {
        "id": aid,
        "ownerId": owner,
        "kind": kind,
        "status": status,
        "contentProperties": {
            "md5": md5,
            "size": size,
            "contentType": "image/jpeg",
        },
    }


def write_anchor(tmp_path):

    path = tmp_path / "identity-anchor.json"
    path.write_text(json.dumps({
        "version": 1,
        "created_at": "2026-12-22T00:00:00Z",
        "account_fingerprint": fingerprint((ROOT_ID, OWNER)),
        "owner_fingerprint": fingerprint(OWNER),
    }))
    path.chmod(0o600)
    return path


def make_client(tmp_path, page=None):

    client = BrowserTrashClient(write_anchor(tmp_path))
    client.TRASH_POLL_DELAY = 0
    client._page = page or FakePage()
    client._headers = {
        "Accept": "application/json",
        "x-amzn-sessionid": "session-factice",
        "x-amz-clouddrive-appid": "app-factice",
    }
    return client


def qualified(client):

    assert client.identity(AMAZON_ID) == (MD5, SIZE)


# --- identity ------------------------------------------------

def test_identity_available_retourne_tuple(tmp_path):

    client = make_client(tmp_path)
    assert client.identity(AMAZON_ID) == (MD5, SIZE)

    context = client._page.context
    assert context.request.gets[-1]["url"].endswith(
        f"/drive/v1/nodes/{AMAZON_ID}"
    )
    assert context.request.fetches == []


def test_identity_compte_divergent_erreur(tmp_path):

    client = make_client(
        tmp_path, page=FakePage(owner="autre-owner")
    )
    with pytest.raises(AuthenticationError):
        client.identity(AMAZON_ID)

    assert client._page.context.request.gets == []


def test_identity_owner_noed_refuse(tmp_path):

    client = make_client(tmp_path)
    client._page.context.request.get_responses = [
        FakeResponse(200, node(owner="autre-owner")),
    ]
    with pytest.raises(ProtocolError):
        client.identity(AMAZON_ID)


def test_identity_kind_non_fichier_refuse(tmp_path):

    client = make_client(tmp_path)
    client._page.context.request.get_responses = [
        FakeResponse(200, node(kind="FOLDER")),
    ]
    with pytest.raises(ProtocolError):
        client.identity(AMAZON_ID)


def test_identity_deja_a_corbeille_none(tmp_path):

    client = make_client(tmp_path)
    client._page.context.request.get_responses = [
        FakeResponse(200, node(status="TRASH")),
    ]
    assert client.identity(AMAZON_ID) is None
    assert client._qualified is None


def test_identity_statut_inattendu_erreur(tmp_path):

    client = make_client(tmp_path)
    client._page.context.request.get_responses = [
        FakeResponse(200, node(status="PURGED")),
    ]
    with pytest.raises(ProtocolError):
        client.identity(AMAZON_ID)


def test_identity_mime_non_image_refuse(tmp_path):

    client = make_client(tmp_path)
    item = node()
    item["contentProperties"]["contentType"] = "video/mp4"
    client._page.context.request.get_responses = [
        FakeResponse(200, item),
    ]
    with pytest.raises(ProtocolError):
        client.identity(AMAZON_ID)

    assert client._qualified is None


# --- move_to_trash ------------------------------------------

def test_move_sans_qualification_aucun_patch(tmp_path):

    client = make_client(tmp_path)
    with pytest.raises(ProtocolError):
        client.move_to_trash(AMAZON_ID)

    assert client._page.context.request.fetches == []


def test_move_id_non_qualifie_aucun_patch(tmp_path):

    client = make_client(tmp_path)
    qualified(client)
    with pytest.raises(ProtocolError):
        client.move_to_trash(OTHER_ID)

    assert client._page.context.request.fetches == []


def test_move_payload_exact_un_seul_id(tmp_path):

    client = make_client(tmp_path)
    qualified(client)
    client.move_to_trash(AMAZON_ID)

    context = client._page.context
    assert len(context.request.fetches) == 1
    call = context.request.fetches[0]
    assert call["url"] == "https://www.amazon.fr/drive/v1/trash"
    assert call["method"] == "PATCH"
    assert call["max_redirects"] == 0
    assert call["headers"] == client._headers

    assert isinstance(call["data"], dict)
    assert call["data"] == {
        "recurse": "true",
        "op": "add",
        "conflictResolution": "RENAME",
        "value": [AMAZON_ID],
        "resourceVersion": "V2",
        "ContentType": "JSON",
    }
    assert call["data"]["value"] == [AMAZON_ID]

def test_move_exception_consomme_la_tentative(tmp_path):

    client = make_client(tmp_path)
    qualified(client)
    client._page.context.request.fetch_responses = [
        PlaywrightError("reseau indisponible"),
    ]
    with pytest.raises(TransientError):
        client.move_to_trash(AMAZON_ID)
    with pytest.raises(ProtocolError):
        client.move_to_trash(AMAZON_ID)

    assert len(client._page.context.request.fetches) == 1


def test_move_erreur_code_consomme_la_tentative(tmp_path):

    client = make_client(tmp_path)
    qualified(client)
    client._page.context.request.fetch_responses = [
        FakeResponse(429),
    ]
    with pytest.raises(TransientError):
        client.move_to_trash(AMAZON_ID)
    with pytest.raises(ProtocolError):
        client.move_to_trash(AMAZON_ID)

    assert len(client._page.context.request.fetches) == 1


@pytest.mark.parametrize("status", [200, 202, 204])
def test_move_accepte_en_attente_de_preuve(tmp_path, status):

    client = make_client(tmp_path)
    client._page.context.request.fetch_responses = [
        FakeResponse(status),
    ]
    qualified(client)
    client.move_to_trash(AMAZON_ID)

    context = client._page.context
    assert len(context.request.fetches) == 1
    assert context.request.fetch_responses[0].disposed


def test_move_deuxieme_patch_refuse(tmp_path):

    client = make_client(tmp_path)
    qualified(client)
    client.move_to_trash(AMAZON_ID)
    with pytest.raises(ProtocolError):
        client.move_to_trash(AMAZON_ID)

    assert len(client._page.context.request.fetches) == 1


@pytest.mark.parametrize("status,error", [
    (401, AuthenticationError),
    (403, AuthenticationError),
    (404, NotFoundError),
    (429, TransientError),
    (500, TransientError),
    (503, TransientError),
    (302, ProtocolError),
    (400, ProtocolError),
])
def test_move_erreur_aucun_retry(tmp_path, status, error):

    client = make_client(tmp_path)
    client._page.context.request.fetch_responses = [
        FakeResponse(status),
    ]
    qualified(client)
    with pytest.raises(error):
        client.move_to_trash(AMAZON_ID)

    assert len(client._page.context.request.fetches) == 1


# --- in_gallery ---------------------------------------------

def test_in_gallery_202_puis_trash_false(tmp_path):

    client = make_client(tmp_path)
    client._page.context.request.get_responses = [
        FakeResponse(200, node()),
        FakeResponse(200, node(status="TRASH")),
    ]
    qualified(client)
    client.move_to_trash(AMAZON_ID)

    assert client.in_gallery(AMAZON_ID) is False

    context = client._page.context
    assert len(context.request.fetches) == 1
    assert context.request.gets[-1]["url"].endswith(
        f"/drive/v1/nodes/{AMAZON_ID}"
    )


def test_in_gallery_202_sans_trash_jamais_false(tmp_path):

    client = make_client(tmp_path)
    qualified(client)
    client.move_to_trash(AMAZON_ID)
    base = len(client._page.context.request.gets)

    with pytest.raises(ProtocolError):
        client.in_gallery(AMAZON_ID)

    context = client._page.context
    assert (
        len(context.request.gets) - base
        == BrowserTrashClient.TRASH_POLL_READS
    )


def test_in_gallery_identite_divergente_erreur(tmp_path):

    client = make_client(tmp_path)
    qualified(client)
    client.move_to_trash(AMAZON_ID)
    client._page.context.request.get_responses = [
        FakeResponse(200, node(md5="0" * 32)),
    ]
    with pytest.raises(ProtocolError):
        client.in_gallery(AMAZON_ID)


def test_in_gallery_owner_divergent_erreur(tmp_path):

    client = make_client(tmp_path)
    qualified(client)
    client.move_to_trash(AMAZON_ID)
    client._page.context.request.get_responses = [
        FakeResponse(200, node(owner="autre-owner")),
    ]
    with pytest.raises(ProtocolError):
        client.in_gallery(AMAZON_ID)


def test_in_gallery_404_erreur(tmp_path):

    client = make_client(tmp_path)
    qualified(client)
    client.move_to_trash(AMAZON_ID)
    client._page.context.request.get_responses = [
        FakeResponse(404),
    ]
    with pytest.raises(NotFoundError):
        client.in_gallery(AMAZON_ID)

    assert len(client._page.context.request.gets) == 2


def test_in_gallery_auth_429_erreur(tmp_path):

    for status, error in [(401, AuthenticationError),
                          (429, TransientError)]:

        client = make_client(tmp_path)
        qualified(client)
        client.move_to_trash(AMAZON_ID)
        client._page.context.request.get_responses = [
            FakeResponse(status),
        ]
        with pytest.raises(error):
            client.in_gallery(AMAZON_ID)


def test_in_gallery_sans_qualification_erreur(tmp_path):

    client = make_client(tmp_path)
    with pytest.raises(ProtocolError):
        client.in_gallery(AMAZON_ID)

    assert client._page.context.request.gets == []
