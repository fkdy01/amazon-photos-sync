"""L8-04-M01 — Qualification synthetique de la console DELETION_SYNC.

Fixtures 100 % temporaires et synthetiques, corbeille distante
fake, aucun navigateur, aucune connexion reelle, aucune
suppression reelle hors fixtures ; preview -> execute, refus de
confirmation, plan perime et resultat partiel.
"""

import io
import json
import os
import sys
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

import deletion_sync_console as dsc

from amazon_sync.inventory_qualification import fingerprint
from deletion_plan import build_deletion_plan
from test_deletion_execution import FakeTrash, make_trash
from test_deletion_plan import COPIES, content_id, make_env
from test_plan_sync_console import insert_proof, publish_remote


def write_anchor(env):
    """Ancre d'identite synthetique, permissions 0600."""
    anchor = env["data"] / "account-identity.json"
    anchor.write_text(json.dumps({
        "version": 1,
        "account_fingerprint": fingerprint(("root-id", "owner-1")),
        "owner_fingerprint": fingerprint("owner-1"),
    }))
    anchor.chmod(0o600)
    return anchor


class FakeTrashClient:
    """Remplace BrowserTrashClient : aucun navigateur, aucun reseau."""

    def __init__(self, trash):
        self.trash = trash

    def __enter__(self):
        return self.trash

    def __exit__(self, *exc):
        return False


def install(monkeypatch, env, trash=None):
    """Console sur fixtures ; factory enregistre les ouvertures."""
    trash = trash if trash is not None else FakeTrash(identities={})
    opened = []

    def factory(anchor_path, headless=True):
        opened.append((str(anchor_path), headless))
        return FakeTrashClient(trash)

    monkeypatch.setattr(dsc, "BrowserTrashClient", factory)
    monkeypatch.setattr(dsc, "DATA", env["data"])
    monkeypatch.setattr(dsc, "CONFIG", env["config"])
    return opened


def run(monkeypatch, request, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    code = dsc.main([])
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line]
    assert len(lines) == 1
    return code, json.loads(lines[0]), captured


def preview_request(selection):
    return {"mode": "preview", "content_ids": selection}


def execute_request(plan, confirm=True, digest=None, scope="BOTH"):
    return {
        "mode": "execute",
        "plan": plan,
        "plan_digest": digest if digest is not None
        else plan["plan_digest"],
        "scope": scope,
        "confirm": confirm,
    }


# ------------------------------------------------------------------
# 1. Preview : plan qualifie, immuable, sans chemin absolu.
# ------------------------------------------------------------------

def test_preview_qualified_immutable_plan(tmp_path, monkeypatch, capsys):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    install(monkeypatch, env)
    selection = [content_id(env, "a.jpg"), content_id(env, "b.jpg")]
    code, report, captured = run(monkeypatch, preview_request(selection), capsys)
    assert code == 0
    assert report["status"] == "OK"
    assert report["version"] == 1
    assert report["operation"] == "DELETION_SYNC"
    assert report["mode"] == "preview"
    assert report["selected_count"] == 2
    assert report["results"] is None
    assert report["trashed_count"] is None
    assert report["error_code"] is None
    plan = report["plan"]
    assert plan["operation"] == "DELETION_PLAN"
    assert plan["scope"] == "BOTH"
    assert report["plan_digest"] == plan["plan_digest"]
    assert report["plan_id"] == plan["plan_id"]
    # Preview en lecture seule : aucune ouverture de session.
    # Un deuxieme preview sur sources inchangees : plan identique.
    code2, report2, _ = run(monkeypatch, preview_request(selection), capsys)
    assert code2 == 0
    assert report2["plan"] == plan
    # Aucun chemin absolu ni secret dans le rapport.
    assert str(env["root"]) not in captured.out
    assert str(env["photos"]) not in captured.out
    for entry in plan["entries"]:
        for copy in entry["local_copies"]:
            assert not Path(copy).is_absolute()


@pytest.mark.parametrize("selection", [
    [],
    [0],
    [-1],
    [True],
    ["1"],
    [1, 1],
    list(range(1, 102)),
    5,
    "1",
])
def test_preview_selection_refused(tmp_path, monkeypatch, capsys, selection):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    opened = install(monkeypatch, env)
    code, report, _ = run(monkeypatch, preview_request(selection), capsys)
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "DELETION_PLAN_SELECTION_INVALID"
    assert opened == []


def test_preview_refuses_unknown_content(tmp_path, monkeypatch, capsys):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    install(monkeypatch, env)
    selection = [content_id(env, "a.jpg"), 999999]
    code, report, _ = run(monkeypatch, preview_request(selection), capsys)
    assert code == 1
    assert report["error_code"] == "DELETION_PLAN_CONTENT_REFUSED"


# ------------------------------------------------------------------
# 2. Preview -> execute : parcours nominal hors ligne.
# ------------------------------------------------------------------

def test_execute_after_preview_done(tmp_path, monkeypatch, capsys):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    trash = make_trash(env)
    opened = install(monkeypatch, env, trash)
    write_anchor(env)
    selection = [content_id(env, "a.jpg"), content_id(env, "b.jpg")]
    _, preview, _ = run(monkeypatch, preview_request(selection), capsys)
    assert preview["status"] == "OK"
    code, report, captured = run(
        monkeypatch, execute_request(preview["plan"]), capsys,
    )
    assert code == 0
    assert report["status"] == "OK"
    assert report["mode"] == "execute"
    assert report["plan"] is None
    assert report["selected_count"] == 2
    assert report["trashed_count"] == 1
    assert report["removed_count"] == 3
    assert report["failed_count"] == 0
    assert report["plan_digest"] == preview["plan_digest"]
    assert report["error_code"] is None
    assert all(result["status"] == "DONE" for result in report["results"])
    assert trash.calls == ["amazon-1"]
    # Session corbeille : compte ancre, headless=False explicite.
    assert opened == [(str(env["data"] / "account-identity.json"), False)]
    for name in ("a.jpg", "a2.jpg", "b.jpg"):
        assert not os.path.lexists(env["photos"] / name)
    assert str(env["root"]) not in captured.out


# ------------------------------------------------------------------
# 3. Confirmation : aucune action si absente ou non conforme.
# ------------------------------------------------------------------

@pytest.mark.parametrize("confirm", [False, "true", 1, None])
def test_execute_confirmation_not_true_refused(
    tmp_path, monkeypatch, capsys, confirm,
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    trash = make_trash(env)
    opened = install(monkeypatch, env, trash)
    write_anchor(env)
    plan = build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    code, report, _ = run(
        monkeypatch, execute_request(plan, confirm=confirm), capsys,
    )
    assert code == 1
    assert report["error_code"] == "DELETION_CONFIRMATION_REQUIRED"
    assert trash.calls == []
    assert opened == []
    assert os.path.lexists(env["photos"] / "a.jpg")


def test_execute_confirmation_missing_refused(tmp_path, monkeypatch, capsys):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    trash = make_trash(env)
    install(monkeypatch, env, trash)
    write_anchor(env)
    plan = build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    request = execute_request(plan)
    del request["confirm"]
    code, report, _ = run(monkeypatch, request, capsys)
    assert code == 1
    assert report["error_code"] == "DELETION_REQUEST_INVALID"
    assert trash.calls == []


def test_execute_scope_must_be_both(tmp_path, monkeypatch, capsys):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    trash = make_trash(env)
    install(monkeypatch, env, trash)
    write_anchor(env)
    plan = build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    code, report, _ = run(
        monkeypatch, execute_request(plan, scope="LOCAL"), capsys,
    )
    assert code == 1
    assert report["error_code"] == "DELETION_REQUEST_INVALID"
    assert trash.calls == []


def test_execute_digest_must_match_plan(tmp_path, monkeypatch, capsys):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    trash = make_trash(env)
    install(monkeypatch, env, trash)
    write_anchor(env)
    plan = build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    code, report, _ = run(
        monkeypatch,
        execute_request(plan, digest="0" * 64),
        capsys,
    )
    assert code == 1
    assert report["error_code"] == "DELETION_CONFIRMATION_INVALID"
    assert trash.calls == []
    assert os.path.lexists(env["photos"] / "a.jpg")


# ------------------------------------------------------------------
# 4. Stale : generation changee ou plan deja consomme.
# ------------------------------------------------------------------

def test_execute_stale_after_generation_change(
    tmp_path, monkeypatch, capsys,
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    trash = make_trash(env)
    install(monkeypatch, env, trash)
    write_anchor(env)
    selection = [content_id(env, "a.jpg")]
    _, preview, _ = run(monkeypatch, preview_request(selection), capsys)
    assert preview["status"] == "OK"
    publish_remote(env)
    insert_proof(env)
    code, report, _ = run(
        monkeypatch, execute_request(preview["plan"]), capsys,
    )
    assert code == 1
    assert report["error_code"] == "DELETION_PLAN_STALE"
    assert trash.calls == []
    assert os.path.lexists(env["photos"] / "a.jpg")


def test_execute_plan_already_consumed(tmp_path, monkeypatch, capsys):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    trash = make_trash(env)
    opened = install(monkeypatch, env, trash)
    write_anchor(env)
    plan = build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    code, report, _ = run(
        monkeypatch, execute_request(plan), capsys,
    )
    assert code == 0
    # Rejeu du meme digest : refuse, jamais rejoue, sans session.
    code, report, _ = run(
        monkeypatch, execute_request(plan), capsys,
    )
    assert code == 1
    assert report["error_code"] == "DELETION_PLAN_STALE"
    # Le refus consommé est decide par le moteur sous ses
    # verrous, apres ouverture de session : aucune mutation
    # distante supplementaire, jamais de rejeu.
    assert trash.calls == ["amazon-1"]
    assert len(opened) == 2


# ------------------------------------------------------------------
# 5. Resultat partiel : jamais un succes.
# ------------------------------------------------------------------

def test_execute_partial_failure_is_fail(tmp_path, monkeypatch, capsys):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    identities = {
        "amazon-1": (
            env["md5"]["a.jpg"].lower(), len(COPIES["a.jpg"]),
        ),
    }
    trash = FakeTrash(fail_ids={"amazon-1"}, identities=identities)
    install(monkeypatch, env, trash)
    write_anchor(env)
    plan = build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    code, report, _ = run(
        monkeypatch, execute_request(plan), capsys,
    )
    assert code == 1
    assert report["status"] == "FAIL"
    assert report["error_code"] == "DELETION_EXECUTION_FAILED"
    assert report["failed_count"] == 1
    assert report["results"][0]["status"] == "FAILED"
    # Phase Amazon en echec : aucune suppression locale.
    assert trash.calls == ["amazon-1"]
    assert os.path.lexists(env["photos"] / "a.jpg")
    assert os.path.lexists(env["photos"] / "a2.jpg")


# ------------------------------------------------------------------
# 6. Ancres, arguments et hygiene des requetes.
# ------------------------------------------------------------------

def test_execute_missing_anchor_refused(tmp_path, monkeypatch, capsys):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    trash = make_trash(env)
    opened = install(monkeypatch, env, trash)
    from deletion_plan import build_deletion_plan
    plan = build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    code, report, _ = run(
        monkeypatch, execute_request(plan), capsys,
    )
    assert code == 1
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"
    assert opened == []
    assert trash.calls == []
    assert os.path.lexists(env["photos"] / "a.jpg")


def test_unexpected_arguments(capsys):
    code = dsc.main(["--help"])
    captured = capsys.readouterr()
    assert code == 1
    report = json.loads(captured.out)
    assert report["status"] == "FAIL"
    assert report["error_code"] == "ENGINE_PRECONDITION_FAILED"


@pytest.mark.parametrize("raw", [
    "not json",
    "[1, 2]",
    json.dumps({"mode": "delete", "content_ids": [1]}),
    json.dumps({"mode": "preview", "content_ids": [1], "extra": 1}),
    json.dumps(
        '{"mode":"preview","mode":"preview","content_ids":[1]}'
    ),
])
def test_invalid_request_refused(tmp_path, monkeypatch, capsys, raw):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    install(monkeypatch, env)
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    code = dsc.main([])
    captured = capsys.readouterr()
    assert code == 1
    report = json.loads(captured.out)
    assert report["status"] == "FAIL"
    assert report["error_code"] == "DELETION_REQUEST_INVALID"


def test_interface_contracts_declares_deletion_sync():
    root = Path(__file__).resolve().parents[1]
    contracts = json.loads(
        (root / "interface_contracts.json").read_text()
    )
    assert contracts["DELETION_SYNC"] == 1
