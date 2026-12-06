import json
import os
import re
import stat
import tempfile

from pathlib import Path

from .exceptions import ProtocolError
from .inventory_qualification import (
    require,
    fingerprint,
    inspect_snapshot,
    read_identity,
    now,
)


def valid_digest(value):

    return (
        isinstance(value, str)
        and re.fullmatch(r"[a-f0-9]{64}", value)
        is not None
    )


def load_anchor(path):

    path = Path(path)

    try:

        fd = os.open(
            path,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
        )

        with os.fdopen(fd, "r") as f:

            info = os.fstat(f.fileno())

            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600,
                "Invalid identity file permissions"
            )

            require(
                info.st_size <= 4096,
                "Invalid identity file size"
            )

            anchor = json.load(f)

    except (OSError, ValueError):

        raise ProtocolError(
            "Identity anchor unavailable or invalid"
        ) from None

    require(
        isinstance(anchor, dict)
        and type(anchor.get("version")) is int
        and anchor["version"] == 1
        and valid_digest(
            anchor.get("account_fingerprint")
        )
        and valid_digest(
            anchor.get("owner_fingerprint")
        ),
        "Invalid identity anchor"
    )

    return anchor


def enroll_anchor(
    path,
    client,
    reference_db,
    expected_account,
):

    path = Path(path)

    require(
        valid_digest(expected_account),
        "Invalid expected account fingerprint"
    )

    if os.path.lexists(path):

        raise ProtocolError(
            "Identity anchor already exists"
        )

    reference = inspect_snapshot(reference_db)

    identity = read_identity(client)

    require(
        identity[1] == reference["owner"],
        "Account owner differs from reference"
    )

    account = fingerprint(identity)

    require(
        account == expected_account,
        "Account fingerprint mismatch"
    )

    anchor = {
        "version": 1,
        "created_at": now(),
        "account_fingerprint": account,
        "owner_fingerprint": fingerprint(identity[1]),
    }

    temporary = None

    try:

        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=path.parent,
            prefix=".identity-",
            delete=False,
        ) as f:

            temporary = Path(f.name)

            os.fchmod(f.fileno(), 0o600)

            json.dump(anchor, f, indent=2)
            f.write("\n")
            f.flush()

            os.fsync(f.fileno())

        # Creation atomique, sans remplacement.
        os.link(temporary, path)

        fd = os.open(
            path.parent,
            os.O_RDONLY | os.O_DIRECTORY,
        )

        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    finally:

        if temporary is not None:
            temporary.unlink(missing_ok=True)

    return anchor
