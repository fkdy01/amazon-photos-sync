"""M01 - Progression reelle des operations moteur.

Tests ciblés : cadence du gate, evenements "progress" des trois
traitements (collecte distante, qualification distante, scan
local), compatibilite des appelants historiques, bornage cumule
et reservation des evenements de fin de phase, isolation des
exceptions des callbacks de progression (B1). Donnees
synthetiques uniquement ; aucun appel Amazon reel.
"""

import io
import json
import os
import sys
from contextlib import closing, redirect_stdout
from pathlib import Path

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src")
)

import refresh_local_inventory_console as local_console
import refresh_remote_inventory as engine
import refresh_remote_inventory_console as remote_console

from amazon_sync.full_inventory import FullInventoryManager
from amazon_sync.exceptions import ProtocolError
from amazon_sync.inventory_qualification import qualify
from amazon_sync.local_inventory import LocalInventoryManager
from amazon_sync.progress import (
    PROGRESS_INTERVAL_SECONDS,
    PROGRESS_RESERVE_BYTES,
    ProgressGate,
    notify_progress,
)
from test_full_inventory import FakeAmazon
from test_refresh_local_inventory_console import build_env
from test_refresh_remote_inventory_console import (
    ConsoleClient,
    build_reference,
    write_anchor,
)


class FakeClock:

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class SteppingClock:

    """Horloge qui avance a chaque appel : fenetre toujours franchie."""

    def __init__(self, step=10.0):
        self.step = step
        self.now = 0.0

    def __call__(self):
        self.now += self.step
        return self.now


def remote_progress(stream, clock):
    return remote_console._Progress(
        stream=stream,
        gate=ProgressGate(interval=5.0, clock=clock),
    )


# --- M01-03 : cadence du gate ---

def test_m01_gate_default_interval_is_five_seconds():
    assert PROGRESS_INTERVAL_SECONDS == 5.0
    assert ProgressGate().interval == 5.0
    assert PROGRESS_RESERVE_BYTES > 0


def test_m01_gate_anchors_then_throttles():
    clock = FakeClock()
    gate = ProgressGate(interval=5.0, clock=clock)

    # Premiere progression effective : ancre, sans emission.
    assert gate.allow() is False
    assert gate.allow() is False

    clock.advance(4.9)
    assert gate.allow() is False

    clock.advance(0.1)
    assert gate.allow() is True

    # La fenetre repart de la derniere emission.
    assert gate.allow() is False
    clock.advance(5.0)
    assert gate.allow() is True


# --- M01-01/M01-03 : canal stderr REMOTE_REFRESH ---

def test_m01_remote_progress_event_schema_and_cadence():
    clock = FakeClock()
    stream = io.StringIO()
    progress = remote_progress(stream, clock)

    progress.emit({"phase": "collection", "status": "started"})
    progress.emit({
        "phase": "collection", "status": "progress",
        "processed": 4, "total": 10,
    })

    events = [
        json.loads(line) for line in stream.getvalue().splitlines()
    ]
    assert events == [
        {"phase": "collection", "status": "started"}
    ]

    clock.advance(5.0)
    progress.emit({
        "phase": "collection", "status": "progress",
        "processed": 8, "total": 10,
    })
    progress.emit({"phase": "collection", "status": "ok", "observed": 10})
    progress.emit({"phase": "qualification", "status": "started"})

    events = [
        json.loads(line) for line in stream.getvalue().splitlines()
    ]
    assert [(e["phase"], e["status"]) for e in events] == [
        ("collection", "started"),
        ("collection", "progress"),
        ("collection", "ok"),
        ("qualification", "started"),
    ]
    assert events[1] == {
        "phase": "collection", "status": "progress",
        "processed": 8, "total": 10,
    }


def test_m01_remote_budget_reserves_phase_end_events():
    stream = io.StringIO()
    progress = remote_progress(stream, SteppingClock())

    progress.emit({"phase": "collection", "status": "started"})
    for index in range(2000):
        progress.emit({
            "phase": "collection", "status": "progress",
            "processed": index, "total": None,
        })

    # Limite cumulee de 64 Kio toujours garantie.
    assert progress.written <= 65536

    # Les evenements de fin de phase trouvent la reserve.
    progress.emit({"phase": "collection", "status": "ok", "observed": 1})
    progress.emit({"phase": "publication", "status": "started"})

    events = [
        json.loads(line) for line in stream.getvalue().splitlines()
    ]
    tail = [(e["phase"], e["status"]) for e in events[-2:]]
    assert tail == [
        ("collection", "ok"),
        ("publication", "started"),
    ]
    assert any(e["status"] == "progress" for e in events)


# --- M01-02/M01-03 : canal stderr LOCAL_REFRESH ---

def test_m01_local_progress_counters_and_open_phase():
    clock = FakeClock()
    stream = io.StringIO()
    progress = local_console._Progress(
        stream=stream,
        gate=ProgressGate(interval=5.0, clock=clock),
    )

    progress.emit("collection", "started")
    progress.emit(
        "collection", "progress",
        processed=1, total=None,
        cached=0, hashed=1, errors=0,
    )

    events = [
        json.loads(line) for line in stream.getvalue().splitlines()
    ]
    assert events == [
        {"phase": "collection", "status": "started"}
    ]

    clock.advance(5.0)
    progress.emit(
        "collection", "progress",
        processed=2, total=None,
        cached=1, hashed=1, errors=0,
    )
    # Un evenement intermediaire ne clot pas la phase ouverte.
    assert progress.open_phase == "collection"
    progress.fail_open_phase()

    events = [
        json.loads(line) for line in stream.getvalue().splitlines()
    ]
    assert [(e["phase"], e["status"]) for e in events] == [
        ("collection", "started"),
        ("collection", "progress"),
        ("collection", "failed"),
    ]
    assert events[1] == {
        "phase": "collection", "status": "progress",
        "processed": 2, "total": None,
        "cached": 1, "hashed": 1, "errors": 0,
    }


# --- M01-01 : compteurs de collecte distants ---

def test_m01_collection_progress_counters(tmp_path):
    client = FakeAmazon(total=10)
    events = []

    with FullInventoryManager(
        client, tmp_path / "staging.db", page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            result = manager.run(
                on_progress=lambda processed, total:
                    events.append((processed, total))
            )

    assert result["completed"] == 1
    assert events == [(4, 10), (8, 10), (10, 10)]


def test_m01_resume_collection_progress(tmp_path):
    client = FakeAmazon(total=10)
    path = tmp_path / "staging.db"

    with FullInventoryManager(
        client, path, page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            manager.run(max_pages=2)

    events = []
    with FullInventoryManager(
        client, path, page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            manager.run(
                on_progress=lambda processed, total:
                    events.append((processed, total))
            )

    assert events == [(4, 10), (8, 10), (10, 10)]


def test_m01_collection_without_callback_preserved(tmp_path):
    client = FakeAmazon(total=10)

    with FullInventoryManager(
        client, tmp_path / "staging.db", page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            result = manager.run()

    assert result["completed"] == 1


# --- M01-01 : compteurs de qualification distants ---

def qualification_client(total=10):
    client = FakeAmazon(total=total)
    for item in client.items:
        item["ownerId"] = "owner-test"
    client._get = lambda endpoint, params: {
        "data": [{
            "id": "root-test",
            "ownerId": "owner-test",
        }]
    }
    return client


def test_m01_qualification_progress_counters(tmp_path):
    import sqlite3

    client = qualification_client()

    with FullInventoryManager(
        client, tmp_path / "staging.db", page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            manager.run()

        events = []

        with closing(sqlite3.connect(":memory:")) as reference:
            manager.db.backup(reference)
            reference.execute("BEGIN")
            manager.db.execute("BEGIN")
            try:
                evidence = qualify(
                    client,
                    reference,
                    manager.db,
                    delay=0,
                    on_progress=lambda processed, total:
                        events.append((processed, total)),
                )
            finally:
                manager.db.rollback()

    assert evidence["identity_verified"]
    assert evidence["staging_assets"] == 10
    assert events == [(4, 10), (8, 10), (10, 10)]


# --- M01-01 : routage moteur vers le canal d'evenements ---

def test_m01_engine_refresh_forwards_progress(
    tmp_path, monkeypatch
):
    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    monkeypatch.setattr(engine, "DATA", tmp_path)
    monkeypatch.setattr(
        engine, "BrowserAmazonClient",
        lambda headless=False: client,
    )

    events = []
    previous = os.umask(0o022)
    try:
        with redirect_stdout(io.StringIO()):
            engine.refresh(
                tmp_path
                / "amazon-refresh-20261220T000000000000Z.db",
                headed=False,
                execute=True,
                on_event=events.append,
            )
    finally:
        os.umask(previous)

    progress = [e for e in events if e["status"] == "progress"]
    assert {"phase": "collection", "status": "progress",
            "processed": 10, "total": 10} in progress
    assert {"phase": "qualification", "status": "progress",
            "processed": 10, "total": 10} in progress

    terminal = [
        (e["phase"], e["status"]) for e in events
        if e["status"] != "progress"
    ]
    assert terminal == [
        ("collection", "started"),
        ("collection", "ok"),
        ("qualification", "started"),
        ("qualification", "ok"),
        ("publication", "started"),
        ("publication", "ok"),
    ]


# --- M01-01/M01-03 : canal complet REMOTE_REFRESH ---

def test_m01_remote_console_progress_channel(
    tmp_path, monkeypatch, capsys
):
    client = ConsoleClient()
    write_anchor(tmp_path)
    build_reference(tmp_path, client, drop_last=True)

    monkeypatch.setattr(engine, "DATA", tmp_path)
    monkeypatch.setattr(
        engine, "BrowserAmazonClient",
        lambda headless=False: client,
    )
    real_remote_progress = remote_console._Progress
    monkeypatch.setattr(
        remote_console, "_Progress",
        lambda: real_remote_progress(
            gate=ProgressGate(clock=SteppingClock())
        ),
    )

    previous = os.umask(0o022)
    try:
        code = remote_console.main([])
    finally:
        os.umask(previous)

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    events = [
        json.loads(line) for line in captured.err.splitlines()
    ]

    assert code == 0
    assert report["status"] == "OK"

    assert [(e["phase"], e["status"]) for e in events] == [
        ("collection", "started"),
        ("collection", "ok"),
        ("qualification", "started"),
        ("qualification", "progress"),
        ("qualification", "ok"),
        ("publication", "started"),
        ("publication", "ok"),
    ]
    assert [e for e in events if e["status"] == "progress"] == [
        {"phase": "qualification", "status": "progress",
         "processed": 10, "total": 10},
    ]

    assert str(tmp_path) not in captured.err
    assert len(captured.err.encode("utf-8")) <= 65536


# --- M01-02 : compteurs du scan local ---

class LocalFakeAdapter:

    def __init__(self, assets):
        self.assets = assets

    def iter_assets(self):
        yield from self.assets


def local_asset(root, name, content):
    path = root / name
    path.write_bytes(content)
    return {
        "path": str(path),
        "relative_path": name,
        "filename": name,
        "kind": "PHOTO",
        "extension": Path(name).suffix.lower(),
        "capture_date": "2020-06-15",
        "indexed_size": len(content),
    }


def test_m01_local_scan_progress_counters(tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    assets = [
        local_asset(root, "a.jpg", b"photo a"),
        local_asset(root, "b.jpg", b"photo b"),
    ]
    # Repertoire non regular : compte en erreurs, jamais fatal.
    directory = root / "c.jpg"
    directory.mkdir()
    assets.append({
        "path": str(directory),
        "relative_path": "c.jpg",
        "filename": "c.jpg",
        "kind": "PHOTO",
        "extension": ".jpg",
        "capture_date": None,
        "indexed_size": 0,
    })

    def collect():
        events = []
        with LocalInventoryManager(
            LocalFakeAdapter(assets), tmp_path / "local.db"
        ) as manager:
            with redirect_stdout(io.StringIO()):
                result = manager.run(
                    on_progress=lambda processed, total, **counters:
                        events.append((processed, total, counters))
                )
        return result, events

    result, events = collect()
    assert result["processed"] == 3
    assert result["scan_status"] == "FAILED"
    assert events == [
        (1, None, {"cached": 0, "hashed": 1, "errors": 0}),
        (2, None, {"cached": 0, "hashed": 2, "errors": 0}),
        (3, None, {"cached": 0, "hashed": 2, "errors": 1}),
    ]

    # Second passage : MD5 reutilises, meme contrat de progression.
    result, events = collect()
    assert events[0] == (
        1, None, {"cached": 1, "hashed": 0, "errors": 0}
    )
    assert events[-1] == (
        3, None, {"cached": 2, "hashed": 0, "errors": 1}
    )


# --- M01-02/M01-03 : canal complet LOCAL_REFRESH ---

def test_m01_local_console_progress_channel(
    tmp_path, monkeypatch, capsys
):
    build_env(tmp_path, monkeypatch)

    real_local_progress = local_console._Progress
    monkeypatch.setattr(
        local_console, "_Progress",
        lambda: real_local_progress(
            gate=ProgressGate(clock=SteppingClock())
        ),
    )

    previous = os.umask(0o022)
    try:
        code = local_console.main([])
    finally:
        os.umask(previous)

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    events = [
        json.loads(line) for line in captured.err.splitlines()
    ]

    assert code == 0
    assert report["status"] == "OK"
    assert report["outcome"] == "NO_CHANGE"

    assert [(e["phase"], e["status"]) for e in events] == [
        ("collection", "started"),
        ("collection", "progress"),
        ("collection", "ok"),
        ("qualification", "started"),
        ("qualification", "ok"),
        ("publication", "started"),
        ("publication", "ok"),
    ]
    assert [e for e in events if e["status"] == "progress"] == [
        {"phase": "collection", "status": "progress",
         "processed": 2, "total": None,
         "cached": 2, "hashed": 0, "errors": 0},
    ]


# --- B1 : isolation des exceptions des callbacks de progression ---

class RaisingProgressCallback:

    """Callback de progression qui compte ses appels puis leve."""

    def __init__(self):
        self.calls = 0

    def __call__(self, processed, total, **counters):
        self.calls += 1
        raise RuntimeError("callback de progression defaillant")


def test_m01_b1_notify_progress_contract():
    seen = []

    # Callback absent : simple non-effet.
    notify_progress(None, 1, 2)

    notify_progress(
        lambda processed, total, **counters:
            seen.append((processed, total, counters)),
        3, None, cached=1,
    )
    assert seen == [(3, None, {"cached": 1})]

    # Exception du callback : capturee, jamais propagee.
    notify_progress(RaisingProgressCallback(), 4, 10)


def test_m01_b1_collection_survives_raising_callback(tmp_path):
    client = FakeAmazon(total=10)
    callback = RaisingProgressCallback()

    with FullInventoryManager(
        client, tmp_path / "staging.db", page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            result = manager.run(on_progress=callback)

    assert callback.calls == 3
    assert result["completed"] == 1


def test_m01_b1_resume_collection_survives_raising_callback(tmp_path):
    client = FakeAmazon(total=10)
    path = tmp_path / "staging.db"

    with FullInventoryManager(
        client, path, page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            manager.run(max_pages=2)

    callback = RaisingProgressCallback()
    with FullInventoryManager(
        client, path, page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            result = manager.run(on_progress=callback)

    # Validation de reprise (2 pages) puis collecte restante.
    assert callback.calls == 3
    assert result["completed"] == 1


def test_m01_b1_qualification_survives_raising_callback(tmp_path):
    import sqlite3

    client = qualification_client()
    callback = RaisingProgressCallback()

    with FullInventoryManager(
        client, tmp_path / "staging.db", page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            manager.run()

        with closing(sqlite3.connect(":memory:")) as reference:
            manager.db.backup(reference)
            reference.execute("BEGIN")
            manager.db.execute("BEGIN")
            try:
                evidence = qualify(
                    client,
                    reference,
                    manager.db,
                    delay=0,
                    on_progress=callback,
                )
            finally:
                manager.db.rollback()

    assert evidence["identity_verified"]
    assert evidence["staging_assets"] == 10
    assert callback.calls == 3


def test_m01_b1_local_collection_survives_raising_callback(tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    assets = [
        local_asset(root, "a.jpg", b"photo a"),
        local_asset(root, "b.jpg", b"photo b"),
    ]
    callback = RaisingProgressCallback()

    with LocalInventoryManager(
        LocalFakeAdapter(assets), tmp_path / "local.db"
    ) as manager:
        with redirect_stdout(io.StringIO()):
            result = manager.run(on_progress=callback)

    assert callback.calls == 2
    assert result["processed"] == 2
    assert result["scan_status"] == "COMPLETE"


def test_m01_b1_business_exception_still_propagates(tmp_path):
    client = FakeAmazon(total=10)
    client.mode = "count_change"

    with FullInventoryManager(
        client, tmp_path / "staging.db", page_size=4, delay=0
    ) as manager:
        with redirect_stdout(io.StringIO()):
            try:
                manager.run(on_progress=RaisingProgressCallback())
            except ProtocolError:
                propagated = True
            else:
                propagated = False

    # L'isolation ne masque jamais une exception metier.
    assert propagated
