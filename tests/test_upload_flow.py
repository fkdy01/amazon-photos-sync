"""Reprise bornee des incidents transitoires de la collecte
distante (L6-07-M01-FIX06).

Fixtures 100 % synthetiques ; aucun appel Amazon, aucun
televersement, aucune requete de creation rejouee.
"""

import sys
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

from amazon_sync import upload_flow
from amazon_sync.exceptions import (
    AuthenticationError,
    ProtocolError,
    TransientError,
)

IDENTITY = ("root-id", "owner-1")


def remote_item(amazon_id="amazon-1", owner="owner-1"):
    return {
        "id": amazon_id,
        "ownerId": owner,
        "name": "b.jpg",
        "contentProperties": {
            "md5": "a" * 32,
            "size": 12,
            "contentType": "image/jpeg",
        },
    }


class ScriptedClient:
    """Client facture : searches scriptees, POST interdit."""

    def __init__(self, errors=(), items=None):
        self.errors = list(errors)
        self.items = (
            [remote_item()] if items is None else list(items)
        )
        self.calls = []
        self.posts = 0

    def authenticate(self):
        return "root-id"

    def _get(self, path, params=None):
        return {
            "data": [{"id": "root-id", "ownerId": "owner-1"}]
        }

    def search(self, offset=0, limit=200):
        self.calls.append((offset, limit))
        if self.errors:
            raise self.errors.pop(0)
        return {
            "data": self.items[offset:offset + limit],
            "count": len(self.items),
        }

    def upload(self, path, **kwargs):
        self.posts += 1
        raise AssertionError("POST interdit pendant la collecte")


def collect(client, tmp_path, sleeps):
    return upload_flow.collect_remote(
        client, IDENTITY, tmp_path / "remote.db",
        delay=0, sleep=sleeps.append,
    )


def test_transient_incident_recovered_at_same_offset(tmp_path):
    """Incident transitoire sans delai impose : reprise immediate,
    au meme offset, sans reprise de zero ; aucun POST."""
    client = ScriptedClient(errors=[
        TransientError("Temporary error: HTTP 503"),
    ])
    sleeps = []
    ids, remote, remote_names, by_id = collect(client, tmp_path, sleeps)

    assert ids == {"amazon-1"}
    assert remote[("a" * 32, 12)] == "amazon-1"
    assert remote_names == {"b.jpg"}
    assert by_id == {"amazon-1": ("a" * 32, 12)}
    assert client.calls == [(0, 200), (0, 200)]
    assert sleeps == []
    assert client.posts == 0


def test_transient_budget_exhausted_suspends(tmp_path):
    """Budget epuise : suspension propre avec la cause originale,
    le dernier offset et le nombre de tentatives."""
    client = ScriptedClient(errors=[
        TransientError("Temporary error: HTTP 503")
        for _ in range(upload_flow.COLLECTION_MAX_ATTEMPTS)
    ])
    with pytest.raises(TransientError) as caught:
        collect(client, tmp_path, [])

    assert client.calls == [
        (0, 200)
    ] * upload_flow.COLLECTION_MAX_ATTEMPTS
    assert caught.value.collection_offset == 0
    assert caught.value.collection_attempts == (
        upload_flow.COLLECTION_MAX_ATTEMPTS
    )
    assert client.posts == 0


def test_retry_after_respected_before_retry(tmp_path):
    """Retry-After exploitable : sleep exact avant la reprise."""
    client = ScriptedClient(errors=[
        TransientError(
            "Temporary error: HTTP 429",
            retry_after_seconds=7,
        ),
    ])
    sleeps = []
    collect(client, tmp_path, sleeps)

    assert sleeps == [7]
    assert client.calls == [(0, 200), (0, 200)]


def test_retry_after_beyond_limit_suspends(tmp_path):
    """Delai autorise depasse : suspension immediate, sans sleep."""
    client = ScriptedClient(errors=[
        TransientError(
            "Temporary error: HTTP 429",
            retry_after_seconds=(
                upload_flow.COLLECTION_RETRY_MAX_DELAY_SECONDS + 1
            ),
        ),
    ])
    sleeps = []
    with pytest.raises(TransientError) as caught:
        collect(client, tmp_path, sleeps)

    assert sleeps == []
    assert len(client.calls) == 1
    assert caught.value.collection_offset == 0
    assert caught.value.collection_attempts == 1


def test_imposed_but_unusable_retry_after_suspends(tmp_path):
    """Retry-After present mais non exploitable : suspension,
    jamais de reprise immediate devancant le delai impose."""
    client = ScriptedClient(errors=[
        TransientError(
            "Temporary error: HTTP 429",
            retry_after_seconds=None,
            retry_after_present=True,
        ),
    ])
    sleeps = []
    with pytest.raises(TransientError):
        collect(client, tmp_path, sleeps)

    assert sleeps == []
    assert len(client.calls) == 1


def test_authentication_error_never_replayed(tmp_path):
    client = ScriptedClient(errors=[
        AuthenticationError("Access denied: HTTP 401"),
    ])
    with pytest.raises(AuthenticationError):
        collect(client, tmp_path, [])

    assert len(client.calls) == 1
    assert client.posts == 0


def test_owner_mismatch_never_replayed(tmp_path):
    """Incoherence de coherentie distante : propagee tel quel,
    jamais rejouee."""
    client = ScriptedClient(items=[remote_item(owner="owner-2")])
    with pytest.raises(ProtocolError):
        collect(client, tmp_path, [])

    assert len(client.calls) == 1
    assert client.posts == 0
