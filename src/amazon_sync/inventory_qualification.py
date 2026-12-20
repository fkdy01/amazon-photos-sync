import hashlib
import json
import os
import tempfile
import uuid

from pathlib import Path

from .exceptions import ProtocolError
from .inventory_manager import InventoryManager, now
from .remote_revalidator import RemoteRevalidator


def require(condition, message):

    if not condition:
        raise ProtocolError(message)


def canonical(value):

    return json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def fingerprint(value):

    return hashlib.sha256(
        canonical(value)
    ).hexdigest()


def inspect_snapshot(db):

    require(
        db.in_transaction,
        "Read transaction required"
    )

    digest = hashlib.sha256()
    owners = set()
    count = 0

    rows = db.execute("""
        SELECT amazon_id, filename, md5, size,
               mime_type, created_date,
               modified_date, capture_date,
               raw_json, indexed_at
        FROM assets
        ORDER BY amazon_id
    """)

    for row in rows:

        row = tuple(row)

        try:
            item = json.loads(row[8])

        except (ValueError, TypeError):
            raise ProtocolError(
                "Invalid stored JSON"
            ) from None

        require(
            isinstance(item, dict),
            "Invalid stored metadata"
        )

        require(
            item.get("id") == row[0],
            "Stored asset ID mismatch"
        )

        owner = item.get("ownerId")

        require(
            isinstance(owner, str) and bool(owner),
            "Missing owner"
        )

        owners.add(owner)

        require(
            len(owners) == 1,
            "Multiple owners in inventory"
        )

        normalized = InventoryManager.normalize(item)

        require(
            tuple(normalized[:8]) == row[:8],
            "Stored metadata mismatch"
        )

        digest.update(canonical(row))
        digest.update(b"\n")

        count += 1

    require(count > 0, "Empty inventory")

    return {
        "assets": count,
        "digest": digest.hexdigest(),
        "owner": next(iter(owners)),
    }


def checkpoint_digest(db):

    state = db.execute("""
        SELECT id, next_offset, expected_count,
               completed, page_size,
               started_at, updated_at
        FROM scan
        ORDER BY id
    """).fetchall()

    pages = db.execute("""
        SELECT offset, ids, count
        FROM pages
        ORDER BY offset
    """).fetchall()

    return fingerprint({
        "scan": [tuple(r) for r in state],
        "pages": [tuple(r) for r in pages],
    })


def read_identity(client):

    root_id = client.authenticate()

    result = client._get(
        "/nodes",
        {"filters": "isRoot:true"},
    )

    nodes = result.get("data")

    require(
        isinstance(nodes, list)
        and len(nodes) == 1
        and isinstance(nodes[0], dict),
        "Invalid root response"
    )

    root = nodes[0]

    require(
        root.get("id") == root_id
        and isinstance(root_id, str)
        and bool(root_id),
        "Root identity mismatch"
    )

    owner = root.get("ownerId")

    require(
        isinstance(owner, str) and bool(owner),
        "Root owner unavailable"
    )

    return root_id, owner


class IdentityBoundClient:

    def __init__(self, client, identity):

        self.client = client
        self.identity = identity

    def authenticate(self):

        require(
            read_identity(self.client) == self.identity,
            "Amazon identity changed"
        )

        return self.identity[0]

    def search(self, offset=0, limit=200):

        result = self.client.search(
            offset=offset,
            limit=limit,
        )

        for item in result["data"]:

            require(
                isinstance(item, dict)
                and item.get("ownerId") == self.identity[1],
                "Remote owner mismatch"
            )

        return result


def qualify(
    client,
    reference_db,
    staging_db,
    delay=1,
    expected_account=None,
    *,
    on_progress=None,
):

    started_at = now()

    reference = inspect_snapshot(reference_db)
    staging = inspect_snapshot(staging_db)

    require(
        reference["owner"] == staging["owner"],
        "Inventory owners differ"
    )

    identity = read_identity(client)

    require(
        identity[1] == reference["owner"],
        "Connected account differs from reference"
    )

    if expected_account is not None:

        require(
            fingerprint(identity) == expected_account,
            "Pinned account fingerprint mismatch"
        )

    bound_client = IdentityBoundClient(
        client, identity
    )

    validation = RemoteRevalidator(
        bound_client,
        staging_db,
        delay=delay,
    ).validate(
        order_independent=True,
        on_progress=on_progress,
    )

    require(
        validation["full_remote_revalidated"]
        and validation["validated_assets"] == staging["assets"],
        "Incomplete remote validation"
    )

    require(
        read_identity(client) == identity,
        "Amazon identity changed"
    )

    return {
        "evidence_version": 1,
        "evidence_id": uuid.uuid4().hex,
        "started_at": started_at,
        "finished_at": now(),
        "account_fingerprint": fingerprint(identity),
        "owner_fingerprint": fingerprint(identity[1]),
        "scope": {
            "origin": "https://www.amazon.fr",
            "filters": "type:(PHOTOS OR VIDEOS)",
            "searchContext": "customer",
        },
        "reference_assets": reference["assets"],
        "reference_digest": reference["digest"],
        "staging_assets": staging["assets"],
        "staging_digest": staging["digest"],
        "checkpoint_digest": checkpoint_digest(staging_db),
        "identity_verified": True,
        "validation": validation,
        "publication_authorized": False,
        "qualified_for_absence": False,
    }


def save_evidence(directory, evidence):

    directory = Path(directory)
    directory.mkdir(
        mode=0o700,
        parents=True,
        exist_ok=True,
    )

    target = directory / (
        evidence["evidence_id"] + ".json"
    )

    temporary = None

    try:

        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=directory,
            prefix=".evidence-",
            delete=False,
        ) as f:

            temporary = Path(f.name)

            f.write(
                json.dumps(
                    evidence,
                    indent=2,
                    ensure_ascii=True,
                ).encode("utf-8") + b"\n"
            )

            f.flush()
            os.fsync(f.fileno())

        # Publication atomique sans ecrasement.
        os.link(temporary, target)

        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)

        try:
            os.fsync(fd)
        finally:
            os.close(fd)

        return target

    finally:

        if temporary is not None:
            temporary.unlink(missing_ok=True)
