import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

from amazon_sync.upload_store import UploadStore
from amazon_sync.upload_manager import UploadManager

from amazon_sync.exceptions import (
    AuthenticationError,
    IntegrityError,
    TransientError,
    UploadUncertainError,
)


CONTENT = b"Simulated upload content"
MD5 = hashlib.md5(CONTENT).hexdigest()


class FakeAmazon:

    def __init__(self):

        self.remote = {}
        self.posts = 0
        self.mode = "normal"
        self.lookup_error = None

    def authenticate(self):
        return "root-test"

    def lookup(self, md5, size):

        if self.lookup_error:
            raise self.lookup_error

        return self.remote.get(md5)

    def upload(self, path, execute=False, remote_name=None,
               expected_md5=None, expected_size=None):

        assert execute

        data = Path(path).read_bytes()
        md5 = hashlib.md5(data).hexdigest()

        # F01 : meme contrat que le vrai client — les octets
        # reellement lus sont compares a l'identite confirmee
        # avant tout POST.
        if expected_md5 is not None and md5 != expected_md5.lower():
            raise IntegrityError("Contenu divergent avant envoi")
        if expected_size is not None and len(data) != expected_size:
            raise IntegrityError("Contenu divergent avant envoi")

        self.posts += 1
        self.last_remote_name = remote_name

        if self.mode == "timeout_before":

            raise UploadUncertainError(
                "Timeout avant creation"
            )

        item = {
            "id": "remote-photo",
            "contentProperties": {
                "md5": md5,
                "size": len(data),
            },
        }

        self.remote[md5] = item

        if self.mode == "timeout_after":

            raise UploadUncertainError(
                "Timeout apres creation"
            )

        return {
            "status": "uploaded",
            "amazon_id": item["id"],
        }

    def get_node(self, aid):

        if self.mode == "verify_timeout":

            raise TransientError(
                "Verification indisponible"
            )

        return next(
            i for i in self.remote.values()
            if i["id"] == aid
        )


@pytest.fixture
def env(tmp_path):

    photo = tmp_path / "photo.jpg"
    photo.write_bytes(CONTENT)

    with UploadStore(
        tmp_path / "uploads.db"
    ) as store:

        client = FakeAmazon()

        manager = UploadManager(
            client,
            store,
            client.lookup,
            tmp_path / "upload.lock",
        )

        yield store, client, manager, photo


def task(store):

    return store.db.execute(
        "SELECT * FROM uploads ORDER BY id LIMIT 1"
    ).fetchone()


def test_31_enqueue(env):

    store, client, manager, photo = env

    assert store.enqueue(photo)
    assert task(store)["status"] == "PENDING"
    assert task(store)["md5"] == MD5


def test_32_duplicate_local(env):

    store, client, manager, photo = env

    duplicate = photo.with_name("copy.jpg")
    duplicate.write_bytes(CONTENT)

    assert store.enqueue(photo)
    assert not store.enqueue(duplicate)


def test_33_dry_run(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    result = manager.run()

    assert result["status"] == "dry_run"
    assert client.posts == 0
    assert task(store)["status"] == "PENDING"


def test_34_upload_success(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"
    assert task(store)["amazon_id"] == "remote-photo"


def test_35_already_remote(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    client.upload(photo, execute=True)
    client.posts = 0

    manager.run(execute=True)

    assert client.posts == 0
    assert task(store)["status"] == "ALREADY_PRESENT"


def test_36_changed_local(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    photo.write_bytes(b"Modified content")

    manager.run(execute=True)

    assert client.posts == 0
    assert task(store)["status"] == "FAILED"


def test_37_auth_before_upload(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    client.lookup_error = AuthenticationError(
        "Session expiree"
    )

    with pytest.raises(AuthenticationError):

        manager.run(execute=True)

    assert client.posts == 0
    assert task(store)["status"] == "PAUSED_AUTH"

    client.lookup_error = None

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"


def test_38_timeout_after_creation(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    client.mode = "timeout_after"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "UNCERTAIN"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"


def test_39_timeout_before_creation(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    client.mode = "timeout_before"

    manager.run(execute=True)

    assert task(store)["status"] == "UNCERTAIN"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "REVIEW_REQUIRED"

    manager.run(execute=True)

    assert client.posts == 1


def test_40_crash_recovery(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    store.start_upload(task(store)["id"])

    assert task(store)["status"] == "UPLOADING"

    manager.run(execute=True)

    assert client.posts == 0
    assert task(store)["status"] == "REVIEW_REQUIRED"


def test_41_verify_timeout(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    client.mode = "verify_timeout"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "UNCERTAIN"

    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"


def test_42_idempotence(env):

    store, client, manager, photo = env

    store.enqueue(photo)

    manager.run(execute=True)
    manager.run(execute=True)
    manager.run(execute=True)

    assert client.posts == 1
    assert task(store)["status"] == "DONE"


# ------------------------------------------------------------------
# L6-07-M01 : migration additive remote_name et nom distant explicite.
# ------------------------------------------------------------------

LEGACY_DDL = """
    CREATE TABLE IF NOT EXISTS uploads (
        id INTEGER PRIMARY KEY,
        path TEXT NOT NULL,
        filename TEXT NOT NULL,
        md5 TEXT NOT NULL,
        size INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        amazon_id TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(md5, size)
    );
"""


def test_43_remote_name_migration(tmp_path):
    """Base legacy sans remote_name : migration additive, donnees
    preservees, colonne disponible pour finish()."""

    import sqlite3

    db_path = tmp_path / "legacy-uploads.db"
    with sqlite3.connect(db_path) as db:
        db.executescript(LEGACY_DDL)
        db.execute(
            "INSERT INTO uploads (path, filename, md5, size, "
            "status, amazon_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'DONE', 'ancien-id', 'a', 'b')",
            ("/photo/a.jpg", "a.jpg", "0" * 32, 7),
        )
        db.commit()

    with UploadStore(db_path) as store:
        columns = {
            row[1]
            for row in store.db.execute(
                "PRAGMA table_info(uploads)"
            )
        }
        assert "remote_name" in columns
        row = store.db.execute(
            "SELECT * FROM uploads"
        ).fetchone()
        assert row["amazon_id"] == "ancien-id"
        assert row["status"] == "DONE"
        assert row["remote_name"] is None

        with store.db:
            store.db.execute("""
            UPDATE uploads SET remote_name = 'a_0.jpg' WHERE id = 1
            """)

    # Reouverture : migration idempotente, donnees conservees.
    with UploadStore(db_path) as store:
        assert store.db.execute(
            "SELECT remote_name FROM uploads"
        ).fetchone()[0] == "a_0.jpg"


def test_44_finish_remote_name(env):

    store, client, manager, photo = env

    store.enqueue(photo)
    manager.process(
        task(store), remote_name="renommage.jpg"
    )

    row = task(store)
    assert row["status"] == "DONE"
    assert row["remote_name"] == "renommage.jpg"
    assert client.last_remote_name == "renommage.jpg"


def test_45_process_transmits_remote_name(env):
    """remote_name et identite attendue (F01) transmis
    explicitement au client."""

    store, client, manager, photo = env

    received = []

    class RecordingClient:

        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def upload(self, path, *, execute=False, **kwargs):
            received.append(kwargs)
            return self.inner.upload(path, execute=execute)

    manager.client = RecordingClient(client)

    store.enqueue(photo)
    manager.process(task(store), remote_name="distinct.jpg")
    assert received == [{
        "remote_name": "distinct.jpg",
        "expected_md5": MD5,
        "expected_size": len(CONTENT),
    }]

    other = photo.with_name("autre.jpg")
    other.write_bytes(b"autre contenu")
    store.enqueue(other)
    manager.process(
        store.db.execute("""
            SELECT * FROM uploads WHERE filename='autre.jpg'
        """).fetchone()
    )
    assert received[-1] == {
        "expected_md5": hashlib.md5(
            b"autre contenu"
        ).hexdigest(),
        "expected_size": len(b"autre contenu"),
    }


# ------------------------------------------------------------------
# L6-07-M01-FIX01 : corrections de revue independante.
# ------------------------------------------------------------------

def test_46_validate_match_proprietaire():
    """F03 : proprietaire du noeud distant verifie avant toute
    conclusion ; owner absent = compatibilite historique."""
    item = {
        "id": "remote-1",
        "ownerId": "autre",
        "contentProperties": {"md5": MD5, "size": len(CONTENT)},
    }
    task = {"md5": MD5, "size": len(CONTENT)}

    with pytest.raises(IntegrityError):
        UploadManager.validate_match(task, item, owner="moi")
    assert (
        UploadManager.validate_match(task, item, owner="autre")
        == "remote-1"
    )
    assert UploadManager.validate_match(task, item) == "remote-1"


def test_47_uncertain_conserve_nom_distant(env):
    """F03 : preuves conservees en cas d'incertitude, notamment le
    nom distant prevu."""
    store, client, manager, photo = env
    client.mode = "timeout_after"

    store.enqueue(photo)
    manager.process(task(store), remote_name="distinct.jpg")

    row = task(store)
    assert row["status"] == "UNCERTAIN"
    assert row["remote_name"] == "distinct.jpg"


def test_48_enqueue_identite_divergente_refusee(tmp_path):
    """F01 : enqueue avec identite attendue divergente : aucune
    insertion, erreur dediee ; enqueue conforme invariant."""
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(CONTENT)

    with UploadStore(tmp_path / "uploads.db") as store:

        with pytest.raises(IntegrityError):
            store.enqueue(photo, expected_md5="0" * 32)
        with pytest.raises(IntegrityError):
            store.enqueue(
                photo, expected_size=len(CONTENT) + 1
            )
        assert len(store.ready()) == 0

        assert store.enqueue(
            photo,
            expected_md5=MD5,
            expected_size=len(CONTENT),
        ) is True
        assert store.enqueue(
            photo,
            expected_md5=MD5,
            expected_size=len(CONTENT),
        ) is False
        assert len(store.ready()) == 1


def test_49_modification_pendant_lookup_zero_post(
    tmp_path, monkeypatch, env
):
    """F01 (reproduction independante) : fichier AAAA dont le MD5
    est verifie par UploadManager, modification en BBBB pendant le
    lookup distant. Le veritable BrowserUploadClient, avec HTTP
    simule, refuse les octets divergents : ZERO POST."""
    from amazon_sync import browser_upload
    from amazon_sync.browser_upload import BrowserUploadClient
    from amazon_sync.client import AmazonClient

    store, client, manager, photo = env

    posts = []

    class FakeContext:

        @staticmethod
        def cookies(origin):
            return [
                {"name": name, "value": f"valeur-{name}"}
                for name in AmazonClient.COOKIE_NAMES
            ]

    class FakeResponse:

        status_code = 201

        def json(self):
            return {"id": "remote-1", "contentProperties": {}}

    class FakeUploader:

        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def post(self, url, params=None, content=None):
            posts.append(content)
            return FakeResponse()

    monkeypatch.setattr(
        browser_upload.httpx, "Client", FakeUploader
    )

    real = BrowserUploadClient.__new__(BrowserUploadClient)
    real._headers = {"User-Agent": "test"}
    real.root_id = "root-test"
    real._page = SimpleNamespace(context=FakeContext())
    manager.client = real

    def lookup_then_modify(md5, size):
        found = client.lookup(md5, size)
        # Modification sitree entre la verification locale de
        # UploadManager et le lookup distant.
        photo.write_bytes(b"BBBB")
        return found

    manager.lookup = lookup_then_modify

    store.enqueue(photo)
    manager.process(task(store))

    assert posts == []
    row = task(store)
    assert row["status"] == "FAILED"
    assert row["amazon_id"] is None
    assert row["remote_name"] is None


def test_50_symlink_pendant_lookup_zero_post(env):
    """F02 (reproduction independante) : fichier qualifie et enfile
    dans uploads.db ; remplace pendant le lookup distant par un lien
    symbolique hors du perimetre qualifie, avec exactement memes MD5
    et taille. La revalidation avant checkpoint refuse la source :
    ZERO POST."""
    store, client, manager, photo = env

    hors = photo.parent / "hors.jpg"
    hors.write_bytes(CONTENT)

    def lookup_then_swap(md5, size):
        found = client.lookup(md5, size)
        # Remplacement sitree entre la verification locale et le
        # lookup distant : meme contenu, mais via lien symbolique.
        photo.unlink()
        photo.symlink_to(hors)
        return found

    manager.lookup = lookup_then_swap

    store.enqueue(photo)
    manager.process(task(store))

    assert client.posts == 0
    row = task(store)
    assert row["status"] == "FAILED"
    assert row["amazon_id"] is None


def test_51_nom_distant_persiste_avant_post(env):
    """F02 : le nom distant prevu est persiste au checkpoint durable
    avant tout POST ; il survit a un crash (recover -> UNCERTAIN)."""
    store, client, manager, photo = env

    def crash_upload(path, **kwargs):
        raise KeyboardInterrupt("Crash simule avant POST")

    client.upload = crash_upload

    store.enqueue(photo)
    with pytest.raises(KeyboardInterrupt):
        manager.process(task(store), remote_name="trace.jpg")

    row = task(store)
    assert row["status"] == "UPLOADING"
    assert row["remote_name"] == "trace.jpg"

    store.recover()
    row = task(store)
    assert row["status"] == "UNCERTAIN"
    assert row["remote_name"] == "trace.jpg"


def test_52_parent_symlink_pendant_lookup_zero_post(
    tmp_path, monkeypatch, env
):
    """FIX03 (reproduction independante) : fichier qualifie dans
    scope/parent/photo.jpg ; pendant le lookup distant, parent est
    remplace par un lien symbolique vers un repertoire externe dont
    la cible a memes MD5 et taille. Le veritable
    BrowserUploadClient, avec HTTP simule, refuse l'ouverture :
    ZERO POST."""
    from amazon_sync import browser_upload
    from amazon_sync.browser_upload import BrowserUploadClient
    from amazon_sync.client import AmazonClient

    store, client, manager, photo = env

    scope = tmp_path / "scope"
    parent = scope / "parent"
    parent.mkdir(parents=True)
    photo = parent / "photo.jpg"
    photo.write_bytes(CONTENT)
    externe = tmp_path / "externe"
    externe.mkdir()
    (externe / "photo.jpg").write_bytes(CONTENT)

    posts = []

    class FakeContext:

        @staticmethod
        def cookies(origin):
            return [
                {"name": name, "value": f"valeur-{name}"}
                for name in AmazonClient.COOKIE_NAMES
            ]

    class FakeResponse:

        status_code = 201

        def json(self):
            return {"id": "remote-1", "contentProperties": {}}

    class FakeUploader:

        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def post(self, url, params=None, content=None):
            posts.append(content)
            return FakeResponse()

    monkeypatch.setattr(
        browser_upload.httpx, "Client", FakeUploader
    )

    real = BrowserUploadClient.__new__(BrowserUploadClient)
    real._headers = {"User-Agent": "test"}
    real.root_id = "root-test"
    real._page = SimpleNamespace(context=FakeContext())
    manager.client = real

    def lookup_then_swap_parent(md5, size):
        found = client.lookup(md5, size)
        # Remplacement sitree entre la verification locale et le
        # lookup distant : meme contenu, mais via un repertoire
        # parent devenu lien symbolique.
        photo.unlink()
        parent.rmdir()
        parent.symlink_to(externe)
        return found

    manager.lookup = lookup_then_swap_parent

    store.enqueue(photo)
    manager.process(task(store))

    assert posts == []
    row = task(store)
    assert row["status"] == "FAILED"
    assert row["amazon_id"] is None
