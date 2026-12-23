"""L8-02 — Qualification synthetique de l'execution BOTH.

Fixtures 100 % temporaires et synthetiques, corbeille distante
fake ; aucun fichier reel, aucun compte Amazon, aucune base
operationnelle, aucune invocation reelle.
"""

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)

import deletion_execution as de
import deletion_plan as dp

from refresh_heritage_console import ConsoleFailure
from test_deletion_plan import COPIES, content_id, make_env
from test_plan_sync_console import (
    db_hashes,
    insert_proof,
    publish_remote,
)


class FakeTrash:
    """Corbeille native fake : aucun appel reel.

    Contrat injecte : identity(amazon_id) retourne l'identite
    distante fraiche normalisee (md5 minuscule, taille) ou None ;
    move_to_trash(amazon_id) ; in_gallery(amazon_id)."""

    def __init__(self, fail_ids=(), gallery_stuck=False,
                 identities=None, identity_raises=()):
        self.identity_calls = []
        self.calls = []
        self.fail_ids = set(fail_ids)
        self.gallery_stuck = gallery_stuck
        self.identities = identities or {}
        self.identity_raises = set(identity_raises)

    def identity(self, amazon_id):
        self.identity_calls.append(amazon_id)
        if amazon_id in self.identity_raises:
            raise RuntimeError("remote identity failure")
        return self.identities.get(amazon_id)

    def move_to_trash(self, amazon_id):
        self.calls.append(amazon_id)
        if amazon_id in self.fail_ids:
            raise RuntimeError("remote trash failure")

    def in_gallery(self, amazon_id):
        return self.gallery_stuck


def make_trash(env, identities=None, **kwargs):
    """Corbeille fake dont l'identite distante fraiche de
    amazon-1 correspond exactement a la copie synthetique a.jpg,
    sauf identites explicites fournies par le test."""
    if identities is None:
        identities = {
            "amazon-1": (
                env["md5"]["a.jpg"].lower(),
                len(COPIES["a.jpg"]),
            ),
        }
    return FakeTrash(identities=identities, **kwargs)


def heritage_state(env):
    with closing(sqlite3.connect(env["heritage"])) as db:
        states = dict(
            db.execute(
                "SELECT content_id, desired_state FROM contents"
            )
        )
        statuses = [
            row[0]
            for row in db.execute(
                "SELECT status FROM deletion_requests"
            )
        ]
        events = [
            row[0]
            for row in db.execute(
                "SELECT event_type FROM events ORDER BY event_id"
            )
        ]
        contents = db.execute(
            "SELECT COUNT(*) FROM contents"
        ).fetchone()[0]
        locations = db.execute(
            "SELECT COUNT(*) FROM locations"
        ).fetchone()[0]
    return states, statuses, events, contents, locations


def test_execution_done_all_copies_verified(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    selection = [
        content_id(env, "a.jpg"), content_id(env, "b.jpg"),
    ]
    plan = dp.build_deletion_plan(env["data"], env["config"],
                                  selection)
    before = db_hashes(env)
    trash = make_trash(env)
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
    )
    assert report["status"] == "DONE"
    assert report["error_code"] is None
    assert trash.identity_calls == ["amazon-1"]
    assert trash.calls == ["amazon-1"]
    for name in ("a.jpg", "a2.jpg", "b.jpg"):
        assert not os.path.lexists(env["photos"] / name)
    entry_a = next(
        entry for entry in report["results"]
        if entry["content_id"] == content_id(env, "a.jpg")
    )
    assert entry_a["amazon_trashed"] == ["amazon-1"]
    assert entry_a["local_removed"] == [
        "Photos totales/a.jpg", "Photos totales/a2.jpg",
    ]
    entry_b = next(
        entry for entry in report["results"]
        if entry["content_id"] == content_id(env, "b.jpg")
    )
    assert entry_b["amazon_trashed"] == []
    assert entry_b["local_removed"] == ["Photos totales/b.jpg"]
    # Aucune base d'inventaire modifiee.
    after = db_hashes(env)
    assert {name: after[name] for name in ("local.db", "amazon.db")} \
        == {name: before[name] for name in ("local.db", "amazon.db")}
    # Historique contenu et evenements conserves ; anti-
    # restauration : intention DELETE + demande DONE.
    states, statuses, events, contents, locations = \
        heritage_state(env)
    assert states[content_id(env, "a.jpg")] == "DELETE"
    assert states[content_id(env, "b.jpg")] == "DELETE"
    assert statuses == ["DONE", "DONE"]
    for expected in ("DELETION_INTENT_RECORDED",
                     "DELETION_AMAZON_TRASHED",
                     "DELETION_LOCAL_REMOVED",
                     "DELETION_COMPLETED"):
        assert expected in events
    assert contents == 2 and locations > 0
    # Sauvegarde patrimoine verifiee avant mutation.
    backups = list((env["data"] / "backups").glob("*.db"))
    assert len(backups) == 1
    # Aucun chemin absolu ni racine operationnelle dans le rapport.
    rendered = json.dumps(report)
    assert str(env["root"]) not in rendered
    assert str(env["photos"]) not in rendered


# F2 — progression par contenu : callback optionnel, best-effort.
def test_sur_progres_appele_par_contenu_done(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    selection = [
        content_id(env, "a.jpg"), content_id(env, "b.jpg"),
    ]
    plan = dp.build_deletion_plan(env["data"], env["config"],
                                  selection)
    trash = make_trash(env)
    observations = []
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
        sur_progres=lambda results: observations.append(
            sum(1 for result in results if result["status"] == "DONE")),
    )
    assert report["status"] == "DONE"
    # Un appel par contenu passe a DONE, compteurs croissants.
    assert observations == [1, 2]


def test_sur_progres_exception_avalee_suppression_poursuivie(
        tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    selection = [
        content_id(env, "a.jpg"), content_id(env, "b.jpg"),
    ]
    plan = dp.build_deletion_plan(env["data"], env["config"],
                                  selection)
    trash = make_trash(env)

    def _panne(results):
        raise RuntimeError("observateur de progression HS")

    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
        sur_progres=_panne,
    )
    # La progression n'interrompt jamais la suppression qualifiee.
    assert report["status"] == "DONE"
    for name in ("a.jpg", "a2.jpg", "b.jpg"):
        assert not os.path.lexists(env["photos"] / name)


@pytest.mark.parametrize("confirmed,digest", [
    (False, None),
    ("oui", None),
    (1, None),
    (True, "autre"),
])
def test_wrong_confirmation_zero_calls(tmp_path, monkeypatch,
                                       confirmed, digest):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    states_before, statuses_before, events_before, _, _ = \
        heritage_state(env)
    confirmed_digest = (
        plan["plan_digest"] if digest is None else digest
    )
    trash = FakeTrash()
    with pytest.raises(ConsoleFailure) as excinfo:
        de.execute_deletion(
            env["data"], env["config"], plan, confirmed,
            confirmed_digest, trash,
        )
    assert excinfo.value.code == de.CONFIRMATION_INVALID
    assert trash.calls == []
    assert trash.identity_calls == []
    assert os.path.lexists(env["photos"] / "a.jpg")
    states, statuses, events, _, _ = heritage_state(env)
    # Aucune mutation : etat patrimonial, demandes et evenements
    # strictement inchangees par l'execution refusee.
    assert statuses == statuses_before and events == events_before
    assert states == states_before
    assert not (env["data"] / "backups").exists()


def test_stale_plan_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    publish_remote(env)
    insert_proof(env)
    trash = make_trash(env)
    with pytest.raises(ConsoleFailure) as excinfo:
        de.execute_deletion(
            env["data"], env["config"], plan, True,
            plan["plan_digest"], trash,
        )
    assert excinfo.value.code == dp.PLAN_STALE
    assert trash.calls == []
    assert os.path.lexists(env["photos"] / "a.jpg")


def test_consumed_plan_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    cid = content_id(env, "a.jpg")
    plan = dp.build_deletion_plan(env["data"], env["config"], [cid])
    first = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], make_trash(env),
    )
    assert first["status"] == "DONE"
    trash = make_trash(env)
    with pytest.raises(ConsoleFailure) as excinfo:
        de.execute_deletion(
            env["data"], env["config"], plan, True,
            plan["plan_digest"], trash,
        )
    assert excinfo.value.code == dp.PLAN_STALE
    assert trash.calls == []


def test_remote_failure_keeps_local(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    selection = [
        content_id(env, "a.jpg"), content_id(env, "b.jpg"),
    ]
    plan = dp.build_deletion_plan(env["data"], env["config"],
                                  selection)
    trash = make_trash(env, fail_ids={"amazon-1"})
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
    )
    assert report["status"] == "FAILED"
    assert report["error_code"] == de.EXECUTION_FAILED
    assert trash.calls == ["amazon-1"]
    # Le reste est suspendu : aucune copie locale supprimee.
    for name in ("a.jpg", "a2.jpg", "b.jpg"):
        assert os.path.lexists(env["photos"] / name)
    assert len(report["results"]) == 1
    assert report["results"][0]["status"] == "FAILED"
    states, statuses, events, _, _ = heritage_state(env)
    # Demande echouee et demande suspendue : toutes deux FAILED,
    # aucune EXECUTING orpheline, suspension tracee.
    assert statuses == ["FAILED", "FAILED"]
    assert "DELETION_FAILED" in events
    assert "DELETION_SUSPENDED" in events
    assert "DELETION_LOCAL_REMOVED" not in events
    with closing(sqlite3.connect(env["heritage"])) as db:
        failure = json.loads(db.execute(
            "SELECT details_json FROM events"
            " WHERE event_type = 'DELETION_FAILED'"
        ).fetchone()[0])
    assert failure["phase"] == "AMAZON"


def test_gallery_presence_not_confirmed(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    trash = make_trash(env, gallery_stuck=True)
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
    )
    assert report["status"] == "FAILED"
    assert trash.calls == ["amazon-1"]
    assert os.path.lexists(env["photos"] / "a.jpg")
    _, statuses, events, _, _ = heritage_state(env)
    assert statuses == ["FAILED"]
    with closing(sqlite3.connect(env["heritage"])) as db:
        failure = json.loads(db.execute(
            "SELECT details_json FROM events"
            " WHERE event_type = 'DELETION_FAILED'"
        ).fetchone()[0])
    assert failure["phase"] == "AMAZON"


def test_local_identity_changed_refuses_deletion(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    # Changement d'identite MD5 simule entre qualification et
    # suppression (fenetre TOCTOU) ; la qualification physique
    # couvrant mtime/ctime, la mutation doit avoir lieu apres.
    real_collect = dp.collect_sources

    def collect_then_change(stack, data, config_path):
        sources = real_collect(stack, data, config_path)
        (env["photos"] / "a.jpg").write_bytes(b"photo X")
        return sources

    monkeypatch.setattr(dp, "collect_sources", collect_then_change)
    trash = make_trash(env)
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
    )
    assert report["status"] == "FAILED"
    assert trash.calls == ["amazon-1"]
    # La copie locale a l'identite changee est conservee.
    assert (env["photos"] / "a.jpg").read_bytes() == b"photo X"
    _, statuses, events, _, _ = heritage_state(env)
    assert statuses == ["FAILED"]
    with closing(sqlite3.connect(env["heritage"])) as db:
        failure = json.loads(db.execute(
            "SELECT details_json FROM events"
            " WHERE event_type = 'DELETION_FAILED'"
        ).fetchone()[0])
    assert failure["phase"] == "LOCAL"


def test_partial_multi_copies_traceable(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    target = env["photos"] / "b.jpg"
    # Lien symbolique injecte apres qualification : la copie
    # locale doit etre refusee au moment de la suppression.
    real_collect = dp.collect_sources

    def collect_then_symlink(stack, data, config_path):
        sources = real_collect(stack, data, config_path)
        (env["photos"] / "a2.jpg").unlink()
        os.symlink(str(target), env["photos"] / "a2.jpg")
        return sources

    monkeypatch.setattr(dp, "collect_sources", collect_then_symlink)
    trash = make_trash(env)
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
    )
    assert report["status"] == "FAILED"
    # Premiere copie supprimee et tracee, deuxieme refusee (lien
    # symbolique), cible du lien intacte.
    assert report["results"][0]["local_removed"] == [
        "Photos totales/a.jpg",
    ]
    assert not os.path.lexists(env["photos"] / "a.jpg")
    assert os.path.islink(env["photos"] / "a2.jpg")
    assert os.path.lexists(target)
    _, statuses, events, _, _ = heritage_state(env)
    assert statuses == ["FAILED"]
    assert "DELETION_LOCAL_REMOVED" in events
    with closing(sqlite3.connect(env["heritage"])) as db:
        removals = db.execute(
            "SELECT details_json FROM events"
            " WHERE event_type = 'DELETION_LOCAL_REMOVED'"
        ).fetchall()
    assert [json.loads(row[0])["path"] for row in removals] == [
        "Photos totales/a.jpg",
    ]


@pytest.mark.parametrize("identities,raises", [
    ({"amazon-1": ("f" * 32, 7)}, ()),
    ({"amazon-1": (None, None)}, ()),
    ({}, ()),
    (None, ("amazon-1",)),
])
def test_fresh_remote_identity_divergence_zero_action(
    tmp_path, monkeypatch, identities, raises
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    trash = make_trash(
        env, identities=identities, identity_raises=raises,
    )
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
    )
    assert report["status"] == "FAILED"
    assert report["error_code"] == de.EXECUTION_FAILED
    # Identite fraiche verifiee, aucune corbeille, aucun local.
    assert trash.identity_calls == ["amazon-1"]
    assert trash.calls == []
    for name in ("a.jpg", "a2.jpg"):
        assert os.path.lexists(env["photos"] / name)
    assert report["results"][0]["amazon_trashed"] == []
    assert report["results"][0]["local_removed"] == []
    _, statuses, events, _, _ = heritage_state(env)
    assert statuses == ["FAILED"]
    with closing(sqlite3.connect(env["heritage"])) as db:
        failure = json.loads(db.execute(
            "SELECT details_json FROM events"
            " WHERE event_type = 'DELETION_FAILED'"
        ).fetchone()[0])
    assert failure["phase"] == "AMAZON"


def test_parent_symlink_same_content_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    trash = make_trash(env)
    decoy = env["root"] / "decoy.bin"
    # Le parent du fichier devient un lien symbolique vers une
    # cible synthetique de MEME CONTENU, injectee apres
    # qualification : aucun composant ne doit etre suivi et la
    # cible est protegee.
    real_collect = dp.collect_sources

    def collect_then_symlink(stack, data, config_path):
        sources = real_collect(stack, data, config_path)
        decoy.write_bytes(b"photo a")
        env["photos"].rename(env["root"] / "photos_real")
        env["photos"].symlink_to(decoy)
        return sources

    monkeypatch.setattr(
        dp, "collect_sources", collect_then_symlink,
    )
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
    )
    assert report["status"] == "FAILED"
    assert report["error_code"] == de.EXECUTION_FAILED
    assert trash.calls == ["amazon-1"]
    assert decoy.read_bytes() == b"photo a"
    assert (env["root"] / "photos_real" / "a.jpg").read_bytes() == \
        b"photo a"
    assert env["photos"].is_symlink()
    assert report["results"][0]["local_removed"] == []
    _, statuses, events, _, _ = heritage_state(env)
    assert statuses == ["FAILED"]
    assert "DELETION_LOCAL_REMOVED" not in events


def test_file_replaced_near_unlink_refused(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    plan = dp.build_deletion_plan(
        env["data"], env["config"], [content_id(env, "a.jpg")],
    )
    # Substitution du fichier apres hash mais avant l'unlink :
    # la comparaison dev/inode/taille/mtime pres de l'unlink doit
    # refuser ; le fichier remplace (cible) est conserve.
    real_digest = de._fd_digest

    def digest_then_swap(fd):
        digest = real_digest(fd)
        swap = env["photos"] / "swap.bin"
        swap.write_bytes(b"photo X")
        os.replace(swap, env["photos"] / "a.jpg")
        return digest

    monkeypatch.setattr(de, "_fd_digest", digest_then_swap)
    trash = make_trash(env)
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
    )
    assert report["status"] == "FAILED"
    assert report["error_code"] == de.EXECUTION_FAILED
    assert (env["photos"] / "a.jpg").read_bytes() == b"photo X"
    assert os.path.lexists(env["photos"] / "a2.jpg")
    assert report["results"][0]["local_removed"] == []
    _, statuses, events, _, _ = heritage_state(env)
    assert statuses == ["FAILED"]
    with closing(sqlite3.connect(env["heritage"])) as db:
        failure = json.loads(db.execute(
            "SELECT details_json FROM events"
            " WHERE event_type = 'DELETION_FAILED'"
        ).fetchone()[0])
    assert failure["phase"] == "LOCAL"


@pytest.mark.parametrize("malformed", [
    {"plan_digest": "a" * 64},
    {"plan_digest": "a" * 64, "entries": None},
    {"plan_digest": "a" * 64, "entries": []},
])
def test_execution_malformed_plan_no_keyerror(
    tmp_path, monkeypatch, malformed
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    trash = make_trash(env)
    with pytest.raises(ConsoleFailure) as excinfo:
        de.execute_deletion(
            env["data"], env["config"], malformed, True,
            "a" * 64, trash,
        )
    assert excinfo.value.code == dp.PLAN_STALE
    assert trash.calls == [] and trash.identity_calls == []
    assert os.path.lexists(env["photos"] / "a.jpg")


def test_partial_done_then_failed_then_replay_refused(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, files=COPIES)
    selection = [
        content_id(env, "a.jpg"), content_id(env, "b.jpg"),
    ]
    plan = dp.build_deletion_plan(env["data"], env["config"],
                                  selection)
    # Identification changee entre qualification et execution :
    # premier contenu DONE complet, second FAILED.
    real_collect = dp.collect_sources

    def collect_then_change(stack, data, config_path):
        sources = real_collect(stack, data, config_path)
        (env["photos"] / "b.jpg").write_bytes(b"photo X")
        return sources

    monkeypatch.setattr(dp, "collect_sources", collect_then_change)
    trash = make_trash(env)
    report = de.execute_deletion(
        env["data"], env["config"], plan, True,
        plan["plan_digest"], trash,
    )
    assert report["status"] == "FAILED"
    first, second = report["results"]
    assert first["status"] == "DONE"
    assert first["amazon_trashed"] == ["amazon-1"]
    assert first["local_removed"] == [
        "Photos totales/a.jpg", "Photos totales/a2.jpg",
    ]
    assert second["status"] == "FAILED"
    assert second["amazon_trashed"] == []
    assert second["local_removed"] == []
    assert (env["photos"] / "b.jpg").read_bytes() == b"photo X"
    states, statuses, events, _, _ = heritage_state(env)
    # DONE enregistre par contenu des que complet ; le second est
    # FAILED, tombstone et evenements conserves.
    assert statuses == ["DONE", "FAILED"]
    assert states[content_id(env, "a.jpg")] == "DELETE"
    assert "DELETION_COMPLETED" in events
    assert "DELETION_FAILED" in events
    with closing(sqlite3.connect(env["heritage"])) as db:
        completed = db.execute(
            "SELECT COUNT(*) FROM events"
            " WHERE event_type = 'DELETION_COMPLETED'"
        ).fetchone()[0]
    assert completed == 1
    # Rejeu du meme digest deja FAILED : refuse, zero action.
    replay = make_trash(env)
    with pytest.raises(ConsoleFailure) as excinfo:
        de.execute_deletion(
            env["data"], env["config"], plan, True,
            plan["plan_digest"], replay,
        )
    assert excinfo.value.code == dp.PLAN_STALE
    assert replay.calls == [] and replay.identity_calls == []
