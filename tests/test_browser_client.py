import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.browser_client import BrowserAmazonClient

from amazon_sync.exceptions import (
    AuthenticationError,
    ProtocolError,
    TransientError,
)

from playwright.sync_api import Error as PlaywrightError


class FakePage:

    def __init__(self, response):

        self.response = response
        self.calls = []

    def evaluate(self, script, args):

        self.calls.append(args)

        if isinstance(self.response, Exception):
            raise self.response

        return self.response


@pytest.fixture
def client():

    return BrowserAmazonClient()


def test_177_authentication(client):

    client._page = FakePage({
        "status": 200,
        "data": {
            "data": [{"id": "test-root"}]
        },
    })

    assert client.authenticate() == "test-root"
    assert client.root_id == "test-root"


def test_178_search(client):

    client._page = FakePage({
        "status": 200,
        "data": {
            "count": 10,
            "data": [
                {"id": str(i)}
                for i in range(5)
            ],
        },
    })

    result = client.search(offset=5, limit=5)

    assert result["count"] == 10
    assert len(result["data"]) == 5

    call = client._page.calls[0]

    assert call["params"]["offset"] == 5
    assert call["params"]["limit"] == 5


def test_179_invalid_pagination(client):

    for offset, limit in [
        (-1, 200),
        (0, 0),
        (0, 201),
    ]:

        with pytest.raises(ValueError):

            client.search(
                offset=offset,
                limit=limit,
            )


@pytest.mark.parametrize("status", [401, 403])
def test_180_authentication_failure(client, status):

    client._page = FakePage({
        "status": status
    })

    with pytest.raises(AuthenticationError):

        client.authenticate()


@pytest.mark.parametrize("status", [429, 503])
def test_181_transient_failure(client, status):

    client._page = FakePage({
        "status": status
    })

    with pytest.raises(TransientError):

        client.authenticate()


def test_182_invalid_endpoint(client):

    with pytest.raises(ProtocolError):

        client._get("/trash", {})


def test_183_invalid_json(client):

    client._page = FakePage({
        "status": 200,
        "data": "invalid",
    })

    with pytest.raises(ProtocolError):

        client.authenticate()


def test_184_invalid_page(client):

    client._page = FakePage({
        "status": 200,
        "data": {
            "count": 10,
            "data": [],
        },
    })

    with pytest.raises(ProtocolError):

        client.search(limit=5)


def test_185_browser_failure(client):

    client._page = FakePage(
        PlaywrightError("Simulated failure")
    )

    with pytest.raises(TransientError):

        client.authenticate()


def test_186_missing_root(client):

    client._page = FakePage({
        "status": 200,
        "data": {"data": []},
    })

    with pytest.raises(ProtocolError):

        client.authenticate()


def test_187_missing_profile(tmp_path):

    client = BrowserAmazonClient(
        profile=tmp_path / "missing"
    )

    with pytest.raises(AuthenticationError):

        with client:
            pass


def test_188_close(client):

    client._page = FakePage({})
    client._headers = {
        "x-amzn-sessionid": "fake-secret"
    }

    client.close()

    assert client._page is None
    assert client._headers == {}

    # Fermeture idempotente.
    client.close()
