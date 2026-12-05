import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.client import AmazonClient
from amazon_sync.exceptions import (
    AuthenticationError,
    NotFoundError,
    TransientError,
    ProtocolError,
    IntegrityError,
)


@pytest.fixture
def make_client(tmp_path):

    cookie_file = tmp_path / "cookies.json"

    cookie_file.write_text(json.dumps({
        "session-id": "fake-session",
        "ubid-acbfr": "fake-ubid",
        "at-acbfr": "fake-auth",
    }))

    cookie_file.chmod(0o600)

    clients = []

    def factory(handler, retries=2):

        client = AmazonClient(
            cookie_file=cookie_file,
            retries=retries,
        )

        client.api.close()

        client.api = httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
        )

        # Interdire aussi les connexions reelles du CDN.
        client.downloader.close()

        def reject_network(request):
            raise AssertionError(
                "Telechargement non simule"
            )

        client.downloader = httpx.Client(
            transport=httpx.MockTransport(reject_network),
            event_hooks={
                "request": [client._require_https]
            },
            follow_redirects=True,
        )

        clients.append(client)

        return client

    yield factory

    for client in clients:
        client.close()


def root_response():

    return httpx.Response(
        200,
        json={"data": [{"id": "root-test"}]},
    )


def test_01_success(make_client):

    client = make_client(
        lambda request: root_response()
    )

    assert client.authenticate() == "root-test"


@pytest.mark.parametrize("code", [401, 403])
def test_02_03_authentication(make_client, code):

    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(code)

    client = make_client(handler)

    with pytest.raises(AuthenticationError):
        client.authenticate()

    assert len(calls) == 1


def test_04_not_found(make_client):

    client = make_client(
        lambda request: httpx.Response(404)
    )

    with pytest.raises(NotFoundError):
        client.get_node("missing")


@pytest.mark.parametrize("code", [429, 503])
def test_05_06_retry_success(make_client, code):

    calls = []

    def handler(request):

        calls.append(request)

        if len(calls) == 1:
            return httpx.Response(code)

        return root_response()

    client = make_client(handler)

    with patch("amazon_sync.client.time.sleep"):

        assert client.authenticate() == "root-test"

    assert len(calls) == 2


def test_07_retry_exhausted(make_client):

    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503)

    client = make_client(handler, retries=2)

    with patch("amazon_sync.client.time.sleep"):

        with pytest.raises(TransientError):
            client.authenticate()

    assert len(calls) == 3


def test_08_timeout_then_success(make_client):

    calls = []

    def handler(request):

        calls.append(request)

        if len(calls) == 1:

            raise httpx.ReadTimeout(
                "Timeout simule",
                request=request,
            )

        return root_response()

    client = make_client(handler)

    with patch("amazon_sync.client.time.sleep"):

        assert client.authenticate() == "root-test"

    assert len(calls) == 2


def test_09_timeout_exhausted(make_client):

    calls = []

    def handler(request):

        calls.append(request)

        raise httpx.ReadTimeout(
            "Timeout simule",
            request=request,
        )

    client = make_client(handler, retries=2)

    with patch("amazon_sync.client.time.sleep"):

        with pytest.raises(TransientError):
            client.authenticate()

    assert len(calls) == 3


def test_10_retry_after(make_client):

    calls = []

    def handler(request):

        calls.append(request)

        if len(calls) == 1:

            return httpx.Response(
                429,
                headers={"Retry-After": "15"},
            )

        return root_response()

    client = make_client(handler)

    with patch(
        "amazon_sync.client.time.sleep"
    ) as sleep:

        client.authenticate()

        sleep.assert_called_once_with(15)


def test_11_invalid_json(make_client):

    client = make_client(
        lambda request: httpx.Response(
            200,
            text="<html>Invalid response</html>",
        )
    )

    with pytest.raises(ProtocolError):
        client.authenticate()


def test_12_unexpected_redirect(make_client):

    client = make_client(
        lambda request: httpx.Response(
            302,
            headers={
                "Location": "https://example.test/login"
            },
        )
    )

    with pytest.raises(ProtocolError):
        client.authenticate()


# ---------------------------------
# Tests du telechargement
# ---------------------------------


CONTENT = b"Simulated photo binary content"


def metadata():

    return {
        "id": "photo-test",
        "ownerId": "owner-test",
        "name": "photo.jpg",
        "contentProperties": {
            "size": len(CONTENT),
            "md5": hashlib.md5(CONTENT).hexdigest(),
        },
    }


def download_client(
    make_client,
    content=CONTENT,
    target="https://cdn.example.test/photo",
):

    def api_handler(request):

        return httpx.Response(
            302,
            headers={"Location": target},
        )

    client = make_client(api_handler)

    client.downloader.close()

    def cdn_handler(request):

        assert "cookie" not in request.headers
        assert "x-amzn-sessionid" not in request.headers

        return httpx.Response(
            200,
            content=content,
        )

    client.downloader = httpx.Client(
        transport=httpx.MockTransport(cdn_handler),
        follow_redirects=True,
        event_hooks={
            "request": [client._require_https]
        },
    )

    return client


def test_13_download_success(make_client, tmp_path):

    client = download_client(make_client)

    dest = tmp_path / "photo.jpg"

    result = client.download(
        "photo-test",
        dest,
        metadata=metadata(),
    )

    assert result["status"] == "downloaded"
    assert dest.read_bytes() == CONTENT


def test_14_invalid_md5(make_client, tmp_path):

    client = download_client(
        make_client,
        content=b"x" * len(CONTENT),
    )

    dest = tmp_path / "photo.jpg"

    with pytest.raises(IntegrityError):

        client.download(
            "photo-test",
            dest,
            metadata=metadata(),
        )

    assert not dest.exists()
    assert not list(tmp_path.glob("*.part"))


def test_15_already_present(make_client, tmp_path):

    def handler(request):

        pytest.fail(
            "Aucune requete HTTP attendue"
        )

    client = make_client(handler)

    dest = tmp_path / "photo.jpg"
    dest.write_bytes(CONTENT)

    result = client.download(
        "photo-test",
        dest,
        metadata=metadata(),
    )

    assert result["status"] == "already_present"


def test_16_no_overwrite(make_client, tmp_path):

    def handler(request):

        pytest.fail(
            "Aucune requete HTTP attendue"
        )

    client = make_client(handler)

    dest = tmp_path / "photo.jpg"

    original = b"Existing local photo"

    dest.write_bytes(original)

    with pytest.raises(IntegrityError):

        client.download(
            "photo-test",
            dest,
            metadata=metadata(),
        )

    assert dest.read_bytes() == original


def test_17_insecure_redirect(make_client, tmp_path):

    client = download_client(
        make_client,
        target="http://cdn.example.test/photo",
    )

    dest = tmp_path / "photo.jpg"

    with pytest.raises(ProtocolError):

        client.download(
            "photo-test",
            dest,
            metadata=metadata(),
        )

    assert not dest.exists()
