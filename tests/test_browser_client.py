import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.browser_client import (
    BrowserAmazonClient,
    retry_after_seconds,
)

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


def test_189_retry_after_numeric(client):

    client._page = FakePage({
        "status": 429,
        "retry_after": "30",
    })

    with pytest.raises(TransientError) as caught:

        client.authenticate()

    assert caught.value.retry_after_seconds == 30
    assert str(caught.value) == "Temporary error: HTTP 429"
    assert "30" not in str(caught.value)


def test_190_retry_after_service_unavailable(client):

    client._page = FakePage({
        "status": 503,
        "retry_after": "120",
    })

    with pytest.raises(TransientError) as caught:

        client.authenticate()

    assert caught.value.retry_after_seconds == 120
    assert str(caught.value) == "Temporary error: HTTP 503"


def test_191_retry_after_missing(client):

    for status in (429, 503):

        client._page = FakePage({"status": status})

        with pytest.raises(TransientError) as caught:

            client.authenticate()

        assert caught.value.retry_after_seconds is None


def test_192_retry_after_non_target_status(client):

    client._page = FakePage({
        "status": 500,
        "retry_after": "30",
    })

    with pytest.raises(TransientError) as caught:

        client.authenticate()

    assert caught.value.retry_after_seconds is None


RETRY_AFTER_NOW = datetime(
    2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc
)

RETRY_AFTER_CASES = [
    ("zero", "0", None, 0),
    ("seconds", "120", None, 120),
    ("padded", " 45 ", None, 45),
    ("fractional", "3.5", None, None),
    ("negative", "-5", None, None),
    ("signed", "+30", None, None),
    ("invalid", "abc", None, None),
    ("empty", "", None, None),
    ("none_value", None, None, None),
    ("boolean", True, None, None),
    ("huge_digits", "9" * 5000, None, None),
    (
        "future_date",
        "Wed, 16 Dec 2026 12:30:01 GMT",
        RETRY_AFTER_NOW,
        1801,
    ),
    (
        "future_date_round_up",
        "Wed, 16 Dec 2026 12:00:30 GMT",
        datetime(
            2026, 12, 16, 12, 0, 0, 400000,
            tzinfo=timezone.utc,
        ),
        30,
    ),
    (
        "future_date_exact",
        "Wed, 16 Dec 2026 12:00:00 GMT",
        RETRY_AFTER_NOW,
        0,
    ),
    (
        "past_date",
        "Wed, 16 Dec 2026 11:00:00 GMT",
        RETRY_AFTER_NOW,
        0,
    ),
    (
        "naive_date",
        "Wed, 16 Dec 2026 13:00:00",
        RETRY_AFTER_NOW,
        None,
    ),
    (
        "year_out_of_range",
        "Tue, 01 Jan 99999 00:00:00 GMT",
        RETRY_AFTER_NOW,
        None,
    ),
]


@pytest.mark.parametrize(
    "identifier, value, now, expected",
    RETRY_AFTER_CASES,
    ids=[case[0] for case in RETRY_AFTER_CASES],
)
def test_193_retry_after_conversion(
    identifier, value, now, expected,
):

    assert retry_after_seconds(value, now) == expected


def test_194_transient_error_compat():

    exc = TransientError("Temporary error: HTTP 500")

    assert str(exc) == "Temporary error: HTTP 500"
    assert exc.args == ("Temporary error: HTTP 500",)
    assert exc.retry_after_seconds is None

    carried = TransientError(
        "Browser request failed",
        retry_after_seconds=7,
    )

    assert str(carried) == "Browser request failed"
    assert carried.args == ("Browser request failed",)
    assert carried.retry_after_seconds == 7


def test_195_retry_after_present_valid(client):

    client._page = FakePage({
        "status": 429,
        "retry_after": "30",
    })

    with pytest.raises(TransientError) as caught:

        client.authenticate()

    assert caught.value.retry_after_present is True
    assert caught.value.retry_after_seconds == 30


def test_196_retry_after_present_invalid(client):

    for value in ("abc", "", "   "):

        client._page = FakePage({
            "status": 429,
            "retry_after": value,
        })

        with pytest.raises(TransientError) as caught:

            client.authenticate()

        assert caught.value.retry_after_present is True
        assert caught.value.retry_after_seconds is None


def test_197_retry_after_absent(client):

    for status in (429, 503):

        client._page = FakePage({
            "status": status,
            "retry_after": None,
        })

        with pytest.raises(TransientError) as caught:

            client.authenticate()

        assert caught.value.retry_after_present is False
        assert caught.value.retry_after_seconds is None


def test_198_retry_after_presence_indeterminate(client):

    client._page = FakePage({"status": 429})

    with pytest.raises(TransientError) as caught:

        client.authenticate()

    assert caught.value.retry_after_present is None

    client._page = FakePage({
        "status": 500,
        "retry_after": "30",
    })

    with pytest.raises(TransientError) as caught:

        client.authenticate()

    assert caught.value.retry_after_present is None
    assert caught.value.retry_after_seconds is None


def test_199_retry_after_max_bound():

    assert retry_after_seconds("2147483647") == 2147483647
    assert retry_after_seconds("2147483648") is None
    assert retry_after_seconds("99999999999") is None

    now = datetime(
        2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc,
    )

    at_bound = format_datetime(
        now + timedelta(seconds=2147483647),
        usegmt=True,
    )
    beyond_bound = format_datetime(
        now + timedelta(seconds=2147483648),
        usegmt=True,
    )

    assert retry_after_seconds(at_bound, now) == 2147483647
    assert retry_after_seconds(beyond_bound, now) is None


def test_200_transient_error_present_default():

    exc = TransientError("Temporary error: HTTP 500")

    assert exc.retry_after_seconds is None
    assert exc.retry_after_present is None

    carried = TransientError(
        "Browser request failed",
        retry_after_present=True,
    )

    assert carried.retry_after_seconds is None
    assert carried.retry_after_present is True
