import json
import os
import sys
from pathlib import Path

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

import check_amazon_session
from check_amazon_session import main, session_check

from amazon_sync.exceptions import (
    AuthenticationError,
    TransientError,
)
from amazon_sync.inventory_qualification import fingerprint


ROOT_ID = "secret-root-id"
OWNER = "secret-owner-id"
OTHER_ID = "secret-other-root"
OTHER_OWNER = "secret-other-owner"


class FakeBrowserClient:

    def __init__(
        self,
        identity=(ROOT_ID, OWNER),
        items=None,
        enter_error=None,
        search_error=None,
        auth_error=None,
        close_error=None,
        change_identity_after_search=False,
    ):
        self.identity = identity
        self.items = items if items is not None else [
            {"id": f"photo-{i}", "ownerId": identity[1]}
            for i in range(5)
        ]
        self.enter_error = enter_error
        self.search_error = search_error
        self.auth_error = auth_error
        self.close_error = close_error
        self.change_identity_after_search = (
            change_identity_after_search
        )
        self.entered = False
        self.closed = False
        self.search_calls = []

    def __enter__(self):
        if self.enter_error is not None:
            raise self.enter_error
        self.entered = True
        return self

    def _switched(self):
        return (
            self.change_identity_after_search
            and bool(self.search_calls)
        )

    def authenticate(self):
        if self.auth_error is not None:
            raise self.auth_error
        if self._switched():
            return OTHER_ID
        return self.identity[0]

    def _get(self, endpoint, params):
        assert endpoint == "/nodes"
        if self._switched():
            return {
                "data": [
                    {"id": OTHER_ID, "ownerId": OTHER_OWNER}
                ]
            }
        return {
            "data": [
                {
                    "id": self.identity[0],
                    "ownerId": self.identity[1],
                }
            ]
        }

    def search(self, offset=0, limit=200):
        self.search_calls.append((offset, limit))
        if self.search_error is not None:
            raise self.search_error
        return {
            "count": len(self.items),
            "data": self.items[:limit],
        }

    def close(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


def write_anchor(tmp_path, identity=(ROOT_ID, OWNER)):

    path = tmp_path / "account-identity.json"

    anchor = {
        "version": 1,
        "account_fingerprint": fingerprint(identity),
        "owner_fingerprint": fingerprint(identity[1]),
    }

    path.write_text(json.dumps(anchor))
    os.chmod(path, 0o600)

    return path


def run(tmp_path, fake):

    return session_check(
        write_anchor(tmp_path),
        client_factory=lambda: fake,
    )


def test_success(tmp_path):

    fake = FakeBrowserClient()
    result = run(tmp_path, fake)

    assert result == {
        "version": 1,
        "operation": "AMAZON_SESSION_CHECK",
        "status": "OK",
        "checks": {
            "profile_available": True,
            "authenticated": True,
            "identity_verified": True,
            "inventory_readable": True,
        },
        "error_code": None,
        "retry_after_seconds": None,
    }
    assert fake.closed


def test_read_bound(tmp_path):

    fake = FakeBrowserClient()
    run(tmp_path, fake)

    assert fake.search_calls == [(0, 5)]


def test_authentication_unavailable(tmp_path):

    fake = FakeBrowserClient(
        enter_error=AuthenticationError(
            "Browser session unavailable"
        )
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert result["checks"]["profile_available"] is True
    assert result["checks"]["authenticated"] is None


def test_auth_denied(tmp_path):

    fake = FakeBrowserClient(
        auth_error=AuthenticationError(
            "Access denied: HTTP 401"
        )
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "AUTH_REQUIRED"
    assert result["checks"]["profile_available"] is True
    assert result["checks"]["authenticated"] is False


def test_profile_missing(tmp_path):

    fake = FakeBrowserClient(
        enter_error=AuthenticationError(
            "Browser profile missing"
        )
    )
    result = run(tmp_path, fake)

    assert result["error_code"] == "AUTH_REQUIRED"
    assert result["checks"]["profile_available"] is False


def test_account_mismatch(tmp_path):

    fake = FakeBrowserClient(identity=("other-root", OWNER))
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ACCOUNT_MISMATCH"
    assert result["checks"]["authenticated"] is True
    assert result["checks"]["identity_verified"] is False
    assert fake.search_calls == []
    assert fake.closed


def test_identity_change_during_read(tmp_path):

    fake = FakeBrowserClient(
        change_identity_after_search=True
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ACCOUNT_MISMATCH"
    assert result["checks"]["identity_verified"] is False
    assert result["checks"]["inventory_readable"] is True
    assert fake.search_calls == [(0, 5)]
    assert fake.closed


def test_invalid_anchor(tmp_path):

    path = tmp_path / "account-identity.json"
    path.write_text('{"version": 2}')
    os.chmod(path, 0o600)

    fake = FakeBrowserClient()
    result = session_check(
        path,
        client_factory=lambda: fake,
    )

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ENGINE_PRECONDITION_FAILED"
    assert all(
        value is None
        for value in result["checks"].values()
    )
    assert fake.entered is False


def test_item_owner_mismatch(tmp_path):

    fake = FakeBrowserClient(
        items=[{"id": "photo-0", "ownerId": "intruder"}]
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ACCOUNT_MISMATCH"
    assert result["checks"]["identity_verified"] is False
    assert fake.closed


def test_rate_limited(tmp_path):

    fake = FakeBrowserClient(
        search_error=TransientError(
            "Temporary error: HTTP 429"
        )
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "REMOTE_RATE_LIMITED"
    assert result["retry_after_seconds"] is None


def test_transient_server_errors(tmp_path):

    for status in (502, 503):
        fake = FakeBrowserClient(
            search_error=TransientError(
                f"Temporary error: HTTP {status}"
            )
        )
        result = run(tmp_path, fake)

        assert result["status"] == "FAIL"
        assert result["error_code"] == "REMOTE_TRANSIENT"
        assert result["retry_after_seconds"] is None


def test_transient_unidentified(tmp_path):

    fake = FakeBrowserClient(
        search_error=TransientError(
            "Browser request failed"
        )
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert result["retry_after_seconds"] is None


def test_unknown_incident(tmp_path):

    fake = FakeBrowserClient(
        search_error=RuntimeError("boom")
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ENGINE_RESULT_UNKNOWN"


def test_browser_close_failure(tmp_path):

    fake = FakeBrowserClient(close_error=RuntimeError("stuck"))
    result = run(tmp_path, fake)

    assert fake.closed
    assert result["status"] == "FAIL"
    assert result["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert all(
        value is True for value in result["checks"].values()
    )


def test_close_failure_masks_auth_error(tmp_path):

    fake = FakeBrowserClient(
        auth_error=AuthenticationError(
            "Access denied: HTTP 401"
        ),
        close_error=RuntimeError("stuck"),
    )
    result = run(tmp_path, fake)

    assert fake.closed
    assert result["status"] == "FAIL"
    assert result["error_code"] == "ENGINE_RESULT_UNKNOWN"


def test_client_creation_failure(tmp_path):

    def factory():
        raise RuntimeError("cannot start browser")

    result = session_check(
        write_anchor(tmp_path),
        client_factory=factory,
    )

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert all(
        value is None
        for value in result["checks"].values()
    )


def test_engine_busy(tmp_path):

    fake = FakeBrowserClient(
        enter_error=RuntimeError(
            "Un autre gestionnaire est actif"
        )
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ENGINE_BUSY"
    assert fake.entered is False
    assert fake.closed


def test_engine_busy_requires_lock_conflict(tmp_path):

    fake = FakeBrowserClient(
        enter_error=RuntimeError("Browser already opened")
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "ENGINE_RESULT_UNKNOWN"


def test_exit_codes_and_privacy(tmp_path, capsys):

    write_anchor(tmp_path)

    ok = main(
        data_dir=tmp_path,
        client_factory=lambda: FakeBrowserClient(),
    )
    line = capsys.readouterr().out.strip()

    assert ok == 0
    assert json.loads(line)["status"] == "OK"

    failed = main(
        data_dir=tmp_path,
        client_factory=lambda: FakeBrowserClient(
            auth_error=AuthenticationError(
                "Access denied: HTTP 401"
            )
        ),
    )
    line = capsys.readouterr().out.strip()

    assert failed == 1
    assert json.loads(line)["error_code"] == "AUTH_REQUIRED"

    ok = main(
        data_dir=tmp_path,
        client_factory=lambda: FakeBrowserClient(),
    )
    line = capsys.readouterr().out.strip()
    assert ok == 0

    forbidden = [
        ROOT_ID,
        OWNER,
        OTHER_ID,
        OTHER_OWNER,
        fingerprint((ROOT_ID, OWNER)),
        fingerprint(OWNER),
        "photo-0",
        "secret",
    ]

    assert len(line.encode()) <= 4096
    for secret in forbidden:
        assert secret not in line


def test_rate_limited_with_retry_after(tmp_path):

    fake = FakeBrowserClient(
        search_error=TransientError(
            "Temporary error: HTTP 429",
            retry_after_seconds=30,
        )
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "REMOTE_RATE_LIMITED"
    assert result["retry_after_seconds"] == 30


def test_transient_with_retry_after(tmp_path):

    fake = FakeBrowserClient(
        search_error=TransientError(
            "Temporary error: HTTP 503",
            retry_after_seconds=120,
        )
    )
    result = run(tmp_path, fake)

    assert result["status"] == "FAIL"
    assert result["error_code"] == "REMOTE_TRANSIENT"
    assert result["retry_after_seconds"] == 120


def test_retry_after_strict_validation(tmp_path):

    for value in (True, False, -1, 1.5, "30", None):

        fake = FakeBrowserClient(
            search_error=TransientError(
                "Temporary error: HTTP 429",
                retry_after_seconds=value,
            )
        )
        result = run(tmp_path, fake)

        assert result["error_code"] == "REMOTE_RATE_LIMITED"
        assert result["retry_after_seconds"] is None


def test_retry_after_unknown_result(tmp_path):

    fake = FakeBrowserClient(
        search_error=TransientError(
            "Browser request failed",
            retry_after_seconds=30,
        )
    )
    result = run(tmp_path, fake)

    assert result["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert result["retry_after_seconds"] is None


def test_retry_after_max_bound(tmp_path):

    for value, expected in (
        (2147483647, 2147483647),
        (2147483648, None),
        (99999999999, None),
    ):

        fake = FakeBrowserClient(
            search_error=TransientError(
                "Temporary error: HTTP 429",
                retry_after_seconds=value,
            )
        )
        result = run(tmp_path, fake)

        assert result["error_code"] == "REMOTE_RATE_LIMITED"
        assert result["retry_after_seconds"] == expected
        assert "retry_after_present" not in result


def test_retry_after_not_leaked_on_close_failure(tmp_path):

    fake = FakeBrowserClient(
        search_error=TransientError(
            "Temporary error: HTTP 429",
            retry_after_seconds=30,
        ),
        close_error=RuntimeError("stuck"),
    )
    result = run(tmp_path, fake)

    assert result["error_code"] == "ENGINE_RESULT_UNKNOWN"
    assert result["retry_after_seconds"] is None
