"""Vérification bornée de la session Amazon (AMAZON_SESSION_CHECK).

Lecture seule : aucun transfert, aucune suppression, aucune écriture
métier, aucune modification de l'ancre, aucun login automatique.
Résultat : un document JSON terminal unique sur stdout (≤ 4 Kio).
Code retour 0 uniquement pour un résultat OK complet avec fermeture
normale du navigateur ; 1 pour tout statut FAIL.

Limites : le timeout global de 180 s (grâce 10 s) relève de
l'adaptateur console, pas de ce CLI ; en cas d'erreur de fermeture,
la terminaison effective des descendants Chrome/Playwright reste
à vérifier par la console.
"""

import json
import sys
from pathlib import Path

from amazon_sync.account_identity import load_anchor
from amazon_sync.browser_client import BrowserAmazonClient
from amazon_sync.exceptions import (
    AuthenticationError,
    ProtocolError,
    TransientError,
)
from amazon_sync.inventory_qualification import (
    IdentityBoundClient,
    fingerprint,
    read_identity,
)


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

SEARCH_LIMIT = 5
RETRY_AFTER_MAX_SECONDS = 2147483647

PROFILE_MISSING = "Browser profile missing"
LOCK_BUSY_MESSAGE = "Un autre gestionnaire est actif"
PROVEN_AUTH_MESSAGES = (
    "Missing session header",
    "Access denied: HTTP 401",
    "Access denied: HTTP 403",
)
RATE_LIMITED_MESSAGE = "Temporary error: HTTP 429"
TRANSIENT_MESSAGES = (
    "Temporary error: HTTP 502",
    "Temporary error: HTTP 503",
)
OWNER_PROTOCOL_MESSAGES = (
    "Remote owner mismatch",
    "Amazon identity changed",
)


class _OwnerMismatch(Exception):
    """Empreintes de compte ou de propriétaire différentes."""


def _retry_after_value(exc):

    """Delai strictement valide transporte par TransientError."""

    value = getattr(exc, "retry_after_seconds", None)

    if type(value) is int and 0 <= value <= RETRY_AFTER_MAX_SECONDS:
        return value

    return None


def _report(checks, status, error_code, retry_after=None):

    return {
        "version": 1,
        "operation": "AMAZON_SESSION_CHECK",
        "status": status,
        "checks": checks,
        "error_code": error_code,
        "retry_after_seconds": retry_after,
    }


def session_check(
    anchor_path,
    client_factory=BrowserAmazonClient,
):

    checks = {
        "profile_available": None,
        "authenticated": None,
        "identity_verified": None,
        "inventory_readable": None,
    }

    try:
        anchor = load_anchor(anchor_path)
    except Exception:
        return _report(
            checks, "FAIL", "ENGINE_PRECONDITION_FAILED"
        )

    try:
        client = client_factory()
    except Exception:
        return _report(
            checks, "FAIL", "ENGINE_RESULT_UNKNOWN"
        )

    status = "OK"
    error_code = None
    retry_after = None

    try:
        try:
            client.__enter__()
            checks["profile_available"] = True

            identity = read_identity(client)
            checks["authenticated"] = True

            if (
                fingerprint(identity)
                != anchor["account_fingerprint"]
                or fingerprint(identity[1])
                != anchor["owner_fingerprint"]
            ):
                raise _OwnerMismatch()

            checks["identity_verified"] = True

            bound = IdentityBoundClient(client, identity)
            bound.search(offset=0, limit=SEARCH_LIMIT)
            checks["inventory_readable"] = True
            bound.authenticate()

        except AuthenticationError as exc:
            message = str(exc)
            checks["profile_available"] = (
                message != PROFILE_MISSING
            )
            proven = (
                message == PROFILE_MISSING
                or message in PROVEN_AUTH_MESSAGES
            )
            if proven and message != PROFILE_MISSING:
                checks["authenticated"] = False
            status, error_code = (
                ("FAIL", "AUTH_REQUIRED")
                if proven
                else ("FAIL", "ENGINE_RESULT_UNKNOWN")
            )

        except TransientError as exc:
            message = str(exc)
            if message == RATE_LIMITED_MESSAGE:
                status, error_code = "FAIL", "REMOTE_RATE_LIMITED"
                retry_after = _retry_after_value(exc)
            elif message in TRANSIENT_MESSAGES:
                status, error_code = "FAIL", "REMOTE_TRANSIENT"
                retry_after = _retry_after_value(exc)
            else:
                status, error_code = "FAIL", "ENGINE_RESULT_UNKNOWN"

        except RuntimeError as exc:
            if str(exc) == LOCK_BUSY_MESSAGE:
                status, error_code = "FAIL", "ENGINE_BUSY"
            else:
                status, error_code = "FAIL", "ENGINE_RESULT_UNKNOWN"

        except (_OwnerMismatch, ProtocolError) as exc:
            if isinstance(exc, _OwnerMismatch) or str(
                exc
            ) in OWNER_PROTOCOL_MESSAGES:
                checks["identity_verified"] = False
                status, error_code = "FAIL", "ACCOUNT_MISMATCH"
            else:
                status, error_code = "FAIL", "ENGINE_RESULT_UNKNOWN"

        except Exception:
            status, error_code = "FAIL", "ENGINE_RESULT_UNKNOWN"

    finally:
        try:
            client.close()
        except Exception:
            status, error_code = "FAIL", "ENGINE_RESULT_UNKNOWN"

    return _report(
        checks,
        status,
        error_code,
        retry_after=(
            retry_after
            if error_code
            in ("REMOTE_RATE_LIMITED", "REMOTE_TRANSIENT")
            else None
        ),
    )


def main(data_dir=DATA, client_factory=None):

    if client_factory is None:
        client_factory = lambda: BrowserAmazonClient(headless=False)


    result = session_check(
        data_dir / "account-identity.json",
        client_factory=client_factory,
    )

    print(
        json.dumps(
            result,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
    )

    return 0 if result["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
