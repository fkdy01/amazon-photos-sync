import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.exceptions import (
    AuthenticationError,
    ProtocolError,
)


def asset(n):

    content = f"photo-{n}".encode()

    return {
        "id": f"id-{n}",
        "name": f"photo-{n}.jpg",
        "createdDate": "2026-12-05T10:00:00Z",
        "modifiedDate": "2026-12-05T10:00:00Z",
        "contentProperties": {
            "md5": hashlib.md5(content).hexdigest(),
            "size": len(content),
            "contentType": "image/jpeg",
        }
    }


class FakeAmazon:

    def __init__(self, total=10):

        self.items = [
            asset(n)
            for n in range(total, 0, -1)
        ]

        self.calls = 0
        self.mode = "normal"
        self.fail_after = None

    def authenticate(self):
        return "root-test"

    def search(self, offset=0, limit=200):

        self.calls += 1

        if (
            self.fail_after is not None
            and self.calls > self.fail_after
        ):
            raise AuthenticationError(
                "Session expired"
            )

        total = len(self.items)

        if self.mode == "count_change" and offset:
            total += 1

        if self.mode == "duplicate_page":
            offset = 0

        data = self.items[offset:offset + limit]

        if self.mode == "empty_page":
            data = []

        return {
            "count": total,
            "data": data,
        }


@pytest.fixture
def env(tmp_path):

    path = tmp_path / "staging.db"
    client = FakeAmazon()

    with FullInventoryManager(
        client,
        path,
        page_size=2,
        delay=0,
    ) as manager:

        yield client, manager, path


def count(manager):

    return manager.db.execute(
        "SELECT COUNT(*) FROM assets"
    ).fetchone()[0]


def test_53_initial_state(env):

    client, manager, path = env

    assert manager.state()["next_offset"] == 0
    assert manager.state()["completed"] == 0
    assert count(manager) == 0


def test_54_partial_scan(env):

    client, manager, path = env

    state = manager.run(max_pages=2)

    assert state["next_offset"] == 4
    assert state["completed"] == 0
    assert count(manager) == 4


def test_55_resume(env):

    client, manager, path = env

    manager.run(max_pages=2)

    state = manager.run(max_pages=2)

    assert state["next_offset"] == 8
    assert count(manager) == 8


def test_56_complete_scan(env):

    client, manager, path = env

    state = manager.run()

    assert state["completed"] == 1
    assert state["next_offset"] == 10
    assert count(manager) == 10


def test_57_completed_idempotence(env):

    client, manager, path = env

    manager.run()

    calls = client.calls

    manager.run()

    assert client.calls == calls
    assert count(manager) == 10


def test_58_auth_interruption(env):

    client, manager, path = env

    client.fail_after = 2

    with pytest.raises(AuthenticationError):

        manager.run()

    assert manager.state()["next_offset"] == 4
    assert count(manager) == 4


def test_59_resume_after_auth(env):

    client, manager, path = env

    client.fail_after = 2

    with pytest.raises(AuthenticationError):

        manager.run()

    client.fail_after = None

    state = manager.run()

    assert state["completed"] == 1
    assert count(manager) == 10


def test_60_remote_count_change(env):

    client, manager, path = env

    client.mode = "count_change"

    with pytest.raises(ProtocolError):

        manager.run()

    assert count(manager) == 2


def test_61_duplicate_page(env):

    client, manager, path = env

    client.mode = "duplicate_page"

    with pytest.raises(ProtocolError):

        manager.run()

    assert count(manager) == 2
    assert manager.state()["next_offset"] == 2


def test_62_resume_changed_metadata(env):

    client, manager, path = env

    manager.run(max_pages=2)

    client.items[0]["name"] = "modified.jpg"

    with pytest.raises(ProtocolError):

        manager.run()

    assert count(manager) == 4
    assert manager.state()["next_offset"] == 4


def test_63_unexpected_empty_page(env):

    client, manager, path = env

    client.mode = "empty_page"

    with pytest.raises(ProtocolError):

        manager.run()

    assert count(manager) == 0


def test_64_persistent_checkpoint(tmp_path):

    path = tmp_path / "persistent.db"

    client = FakeAmazon()

    with FullInventoryManager(
        client,
        path,
        page_size=2,
        delay=0,
    ) as manager:

        manager.run(max_pages=2)

    with FullInventoryManager(
        client,
        path,
        page_size=2,
        delay=0,
    ) as manager:

        assert manager.state()["next_offset"] == 4

        state = manager.run()

        assert state["completed"] == 1
        assert count(manager) == 10


def test_159_initial_checkpoint(env):

    from amazon_sync.staging_validator import (
        validate_checkpoint,
    )

    client, manager, path = env

    result = validate_checkpoint(manager.db)

    assert result["status"] == "INITIAL"
    assert result["assets"] == 0
    assert not result["qualified_for_absence"]


def test_160_partial_checkpoint(env):

    from amazon_sync.staging_validator import (
        validate_checkpoint,
    )

    client, manager, path = env
    manager.run(max_pages=2)

    result = validate_checkpoint(manager.db)

    assert result["structure_valid"]
    assert result["status"] == "PARTIAL"
    assert result["assets"] == 4
    assert result["pages"] == 2
    assert result["remaining"] == 6


def test_161_complete_checkpoint(env):

    from amazon_sync.staging_validator import (
        validate_checkpoint,
    )

    client, manager, path = env
    manager.run()

    result = validate_checkpoint(manager.db)

    assert result["status"] == "COMPLETE"
    assert result["assets"] == 10
    assert result["pages"] == 5
    assert result["remaining"] == 0
    assert not result["remote_revalidated"]
    assert not result["qualified_for_absence"]


def test_162_missing_page(env):

    from amazon_sync.staging_validator import (
        validate_checkpoint,
    )

    client, manager, path = env
    manager.run()

    with manager.db:
        manager.db.execute(
            "DELETE FROM pages WHERE offset=2"
        )

    with pytest.raises(
        ProtocolError,
        match="Page discontinuity"
    ):
        validate_checkpoint(manager.db)


def test_163_invalid_page_signature(env):

    from amazon_sync.staging_validator import (
        validate_checkpoint,
    )

    client, manager, path = env
    manager.run()

    with manager.db:
        manager.db.execute("""
            UPDATE pages
            SET ids='invalid'
            WHERE offset=0
        """)

    with pytest.raises(
        ProtocolError,
        match="Invalid page signature"
    ):
        validate_checkpoint(manager.db)


def test_164_asset_count_mismatch(env):

    from amazon_sync.staging_validator import (
        validate_checkpoint,
    )

    client, manager, path = env
    manager.run()

    with manager.db:
        manager.db.execute("""
            DELETE FROM assets
            WHERE amazon_id='id-1'
        """)

    with pytest.raises(
        ProtocolError,
        match="Asset count mismatch"
    ):
        validate_checkpoint(manager.db)


def test_165_invalid_metadata(env):

    from amazon_sync.staging_validator import (
        validate_checkpoint,
    )

    client, manager, path = env
    manager.run()

    with manager.db:
        manager.db.execute("""
            UPDATE assets
            SET md5='invalid'
        """)

    with pytest.raises(
        ProtocolError,
        match="Invalid asset metadata"
    ):
        validate_checkpoint(manager.db)


def test_166_inconsistent_completion(env):

    from amazon_sync.staging_validator import (
        validate_checkpoint,
    )

    client, manager, path = env
    manager.run(max_pages=2)

    with manager.db:
        manager.db.execute("""
            UPDATE scan SET completed=1
        """)

    with pytest.raises(
        ProtocolError,
        match="Inconsistent completion flag"
    ):
        validate_checkpoint(manager.db)


def test_167_empty_remote_inventory(env):

    from amazon_sync.staging_validator import (
        validate_checkpoint,
    )

    client, manager, path = env
    client.items.clear()

    manager.run()

    result = validate_checkpoint(manager.db)

    assert result["status"] == "EMPTY"
    assert result["assets"] == 0
    assert not result["qualified_for_absence"]


def revalidate(client, manager):

    from amazon_sync.remote_revalidator import (
        RemoteRevalidator,
    )

    return RemoteRevalidator(
        client, manager.db, delay=0
    ).validate()


def test_168_partial_remote_revalidation(env):

    client, manager, path = env

    manager.run(max_pages=2)

    result = revalidate(client, manager)

    assert result["validated_pages"] == 2
    assert result["validated_assets"] == 4
    assert result["remote_revalidated"]
    assert not result["full_remote_revalidated"]
    assert not result["qualified_for_absence"]


def test_169_complete_remote_revalidation(env):

    client, manager, path = env

    manager.run()

    result = revalidate(client, manager)

    assert result["validated_pages"] == 5
    assert result["validated_assets"] == 10
    assert result["full_remote_revalidated"]
    assert not result["qualified_for_absence"]


def test_170_remote_count_changed(env):

    client, manager, path = env

    manager.run()

    client.items.insert(0, asset(11))

    with pytest.raises(
        ProtocolError,
        match="Remote count changed"
    ):
        revalidate(client, manager)


def test_171_remote_metadata_changed(env):

    client, manager, path = env

    manager.run()

    client.items[0]["name"] = "renamed.jpg"

    with pytest.raises(
        ProtocolError,
        match="Page signature changed"
    ):
        revalidate(client, manager)


def test_172_balanced_add_remove(env):

    client, manager, path = env

    manager.run()

    client.items.pop()
    client.items.insert(0, asset(11))

    assert len(client.items) == 10

    with pytest.raises(
        ProtocolError,
        match="Page signature changed"
    ):
        revalidate(client, manager)


def test_173_staging_metadata_changed(env):

    client, manager, path = env

    manager.run()

    with manager.db:

        manager.db.execute("""
            UPDATE assets
            SET filename='corrupted.jpg'
            WHERE amazon_id='id-10'
        """)

    with pytest.raises(
        ProtocolError,
        match="Staging metadata mismatch"
    ):
        revalidate(client, manager)


def test_174_revalidation_auth_failure(env):

    client, manager, path = env

    manager.run()

    client.fail_after = client.calls + 1

    with pytest.raises(AuthenticationError):
        revalidate(client, manager)

    assert count(manager) == 10
    assert manager.state()["completed"] == 1


def test_175_empty_staging_refused(env):

    client, manager, path = env

    with pytest.raises(
        ProtocolError,
        match="No non-empty staging"
    ):
        revalidate(client, manager)


def test_176_revalidation_read_only(env):

    client, manager, path = env

    manager.run()

    before = manager.db.total_changes

    manager.db.execute("PRAGMA query_only=ON")

    try:

        result = revalidate(client, manager)

        assert result["remote_revalidated"]

        assert manager.db.total_changes == before

    finally:

        manager.db.execute(
            "PRAGMA query_only=OFF"
        )


def revalidate_global(client, manager):

    from amazon_sync.remote_revalidator import (
        RemoteRevalidator,
    )

    return RemoteRevalidator(
        client, manager.db, delay=0
    ).validate(order_independent=True)


def test_191_global_reorder_within_page(env):

    client, manager, path = env
    manager.run()

    client.items[0], client.items[1] = (
        client.items[1], client.items[0]
    )

    result = revalidate_global(client, manager)

    assert result["full_remote_revalidated"]
    assert result["validated_assets"] == 10
    assert result["signature_mismatches"] == 1
    assert result["validation_mode"] == "GLOBAL"
    assert not result["qualified_for_absence"]


def test_192_global_reorder_across_pages(env):

    client, manager, path = env
    manager.run()

    client.items[1], client.items[2] = (
        client.items[2], client.items[1]
    )

    result = revalidate_global(client, manager)

    assert result["full_remote_revalidated"]
    assert result["validated_assets"] == 10
    assert result["signature_mismatches"] == 2


def test_193_global_duplicate_refused(env):

    client, manager, path = env
    manager.run()

    client.mode = "duplicate_page"

    with pytest.raises(
        ProtocolError,
        match="Duplicate remote asset"
    ):
        revalidate_global(client, manager)


def test_194_global_replaced_asset_refused(env):

    client, manager, path = env
    manager.run()

    client.items[0] = asset(11)

    with pytest.raises(
        ProtocolError,
        match="Staging metadata mismatch"
    ):
        revalidate_global(client, manager)


def test_195_global_modified_md5_refused(env):

    client, manager, path = env
    manager.run()

    client.items[0]["contentProperties"]["md5"] = (
        "a" * 32
    )

    with pytest.raises(
        ProtocolError,
        match="Staging metadata mismatch"
    ):
        revalidate_global(client, manager)


def test_196_global_metadata_change_refused(env):

    client, manager, path = env
    manager.run()

    client.items[0]["contentProperties"][
        "contentType"
    ] = "image/png"

    with pytest.raises(
        ProtocolError,
        match="Staging metadata mismatch"
    ):
        revalidate_global(client, manager)


def test_197_global_partial_refused(env):

    client, manager, path = env
    manager.run(max_pages=2)

    with pytest.raises(
        ProtocolError,
        match="Global validation requires complete staging"
    ):
        revalidate_global(client, manager)


def test_198_global_count_change_refused(env):

    client, manager, path = env
    manager.run()

    client.items.append(asset(11))

    with pytest.raises(
        ProtocolError,
        match="Remote count changed"
    ):
        revalidate_global(client, manager)


def qualification_setup(env):

    client, manager, path = env

    for item in client.items:
        item["ownerId"] = "owner-test"

    client._get = lambda endpoint, params: {
        "data": [{
            "id": "root-test",
            "ownerId": "owner-test",
        }]
    }

    manager.run()

    return client, manager


def qualification_run(client, manager):

    import sqlite3
    from contextlib import closing

    from amazon_sync.inventory_qualification import qualify

    with closing(sqlite3.connect(":memory:")) as reference:

        manager.db.backup(reference)

        reference.execute("BEGIN")
        manager.db.execute("BEGIN")

        try:

            return qualify(
                client,
                reference,
                manager.db,
                delay=0,
            )

        finally:
            manager.db.rollback()


def test_199_qualification_success(env):

    client, manager = qualification_setup(env)

    result = qualification_run(client, manager)

    assert result["identity_verified"]
    assert result["staging_assets"] == 10
    assert len(result["staging_digest"]) == 64
    assert len(result["checkpoint_digest"]) == 64
    assert not result["qualified_for_absence"]
    assert not result["publication_authorized"]


def test_200_wrong_account(env):

    client, manager = qualification_setup(env)

    client._get = lambda endpoint, params: {
        "data": [{
            "id": "root-test",
            "ownerId": "another-owner",
        }]
    }

    with pytest.raises(
        ProtocolError,
        match="Connected account differs"
    ):
        qualification_run(client, manager)


def test_201_remote_owner_changed(env):

    client, manager = qualification_setup(env)

    client.items[0]["ownerId"] = "another-owner"

    with pytest.raises(
        ProtocolError,
        match="Remote owner mismatch"
    ):
        qualification_run(client, manager)


def test_202_missing_remote_owner(env):

    client, manager = qualification_setup(env)

    del client.items[0]["ownerId"]

    with pytest.raises(
        ProtocolError,
        match="Remote owner mismatch"
    ):
        qualification_run(client, manager)


def test_203_corrupted_raw_json(env):

    client, manager = qualification_setup(env)

    with manager.db:
        manager.db.execute("""
            UPDATE assets SET raw_json='invalid'
            WHERE amazon_id='id-10'
        """)

    with pytest.raises(
        ProtocolError,
        match="Invalid stored JSON"
    ):
        qualification_run(client, manager)


def test_204_inconsistent_stored_metadata(env):

    client, manager = qualification_setup(env)

    with manager.db:
        manager.db.execute("""
            UPDATE assets SET filename='corrupted.jpg'
            WHERE amazon_id='id-10'
        """)

    with pytest.raises(
        ProtocolError,
        match="Stored metadata mismatch"
    ):
        qualification_run(client, manager)


def test_205_identity_changes_at_end(env):

    client, manager = qualification_setup(env)

    calls = 0

    def root(endpoint, params):

        nonlocal calls
        calls += 1

        return {
            "data": [{
                "id": "root-test",
                "ownerId": (
                    "owner-test"
                    if calls <= 2
                    else "other-owner"
                ),
            }]
        }

    client._get = root

    with pytest.raises(
        ProtocolError,
        match="Amazon identity changed"
    ):
        qualification_run(client, manager)


def test_206_evidence_persistence(env, tmp_path):

    import json

    from amazon_sync.inventory_qualification import (
        save_evidence,
    )

    client, manager = qualification_setup(env)

    result = qualification_run(client, manager)

    path = save_evidence(tmp_path, result)

    assert path.is_file()
    assert json.loads(path.read_text()) == result
    assert path.stat().st_mode & 0o077 == 0


def test_207_evidence_no_overwrite(tmp_path):

    from amazon_sync.inventory_qualification import (
        save_evidence,
    )

    evidence = {"evidence_id": "test-evidence"}

    path = save_evidence(tmp_path, evidence)
    before = path.read_bytes()

    with pytest.raises(FileExistsError):

        save_evidence(
            tmp_path,
            evidence | {"modified": True},
        )

    assert path.read_bytes() == before
