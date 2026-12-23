"""L8-02 — Moteur d'execution BOTH, testable hors ligne.

Flux unique, sous verrous moteur acquis pour toute la duree de
l'operation :

1. Confirmation explicite stricte : booleen reel True et digest
   du plan exactement egal au digest presente. Tout echec de
   confirmation est un refus avant toute mutation (aucun appel,
   aucun effacement).
2. Revalidation du plan sous les verrous (qualifications moteur
   L8-01, plan courant strictement identique) ; un plan perime,
   modifie ou deja consomme est refuse (PLAN_STALE).
3. Persistance avant toute suppression : sauvegarde patrimoine
   verifiee a l'image des operations moteur existantes, puis
   intention DELETE (desired_state) et demande de suppression
   EXECUTING par contenu, avec digest du plan, dans une
   transaction commise avant le premier appel distant. Aucun
   rejeu automatique d'une demande existante.
4. Phase Amazon d'abord, via l'interface corbeille injectee
   (aucune route HTTP inventee, aucun connecteur reel) :
   identite distante fraiche verifiee juste avant chaque appel
   (identity(amazon_id) normalise : ID exact + MD5 + taille),
   puis move_to_trash(amazon_id) et absence de galerie
   confirmee (in_gallery(amazon_id) strictement False). Toute
   divergence ou erreur d'identite : zero action. Tant que les
   copies distantes visees ne sont pas retirées de maniere
   probante,
   aucune suppression locale.
5. Phase locale : toutes les copies prevues (y compris les
    contenus locaux seuls), montage et perimetre canoniques
    verifies, aucun lien symbolique suivi dans aucun composant
    (chaque composant ouvert par dir_fd, O_DIRECTORY|O_NOFOLLOW),
    MD5 + taille recalcules par descripteur immediatement avant
    chaque suppression, refus des chemins hors perimetre,
    suppression d'un fichier regulier uniquement via dir_fd du
    parent protege (stat final non suivie et comparaison
    dev/inode/taille/mtime pres de l'unlink), absence confirmee
    dans ce meme parent.
6. Trace : un event par support succeed (corbeille, suppression
    locale) et un event d'echec ; demande EXECUTING -> DONE si
    toutes ses copies sont verifiees, FAILED (tombstone conserve)
    des le premier echec ou la moindre ambiguite ; le reste est
    suspendu puis cloture FAILED, sans rollback, sans purge, sans
    remise en galerie. Un digest deja FAILED n'est jamais rejouable.

Protocole de la corbeille (objet `trash` injecte) :
- identity(amazon_id) : identite distante fraiche normalisee
  (md5 minuscule, taille) ou None si inconnue ; leve une erreur
  en cas d'echec de lecture ;
- move_to_trash(amazon_id) : deplace l'actif vers la corbeille
  native ; leve une erreur en cas d'echec ;
- in_gallery(amazon_id) : bool ; False quand l'actif n'est plus
  present dans la galerie.

Aucune base d'inventaire n'est modifiee ; les historiques contenu
et evenements sont conserves ; aucune copie de recuperation,
quarantaine ou retention n'est creee. Pas de CLI tant que le
connecteur distant n'est pas qualifie.
"""

import hashlib
import os
import sqlite3
import stat

from contextlib import ExitStack
from pathlib import Path

import deletion_plan as plan_engine
from amazon_sync.heritage_store import HeritageStore
from amazon_sync.physical_inventory import PhysicalInventoryAdapter
from refresh_heritage_console import (
    ConsoleFailure,
    _backup,
    _open_source,
    require,
)

VERSION = 1
OPERATION = "DELETION_EXECUTION"

CONFIRMATION_INVALID = "DELETION_CONFIRMATION_INVALID"
PLAN_STALE = plan_engine.PLAN_STALE
SOURCE_INCONSISTENT = plan_engine.SOURCE_INCONSISTENT
EXECUTION_FAILED = "DELETION_EXECUTION_FAILED"

# Tout digest deja present avec l'un de ces statuts n'est jamais
# rejouable, FAILED compris.
REQUEST_BLOCKING_STATUSES = ("EXECUTING", "DONE", "FAILED")
REQUEST_BY = "USER_CONFIRMED"
REQUEST_REASON = "L8-02 explicit BOTH deletion"


def _require_confirmation(plan, confirmed, confirmed_digest):
    """Confirmation explicite stricte, avant toute mutation."""
    require(
        type(plan) is dict,
        CONFIRMATION_INVALID,
        "Plan must be an object",
    )
    require(
        type(plan.get("plan_digest")) is str,
        CONFIRMATION_INVALID,
        "Confirmation requires a plan digest",
    )
    require(
        confirmed is True,
        CONFIRMATION_INVALID,
        "Explicit boolean confirmation required",
    )
    require(
        type(confirmed_digest) is str
        and confirmed_digest == plan["plan_digest"],
        CONFIRMATION_INVALID,
        "Confirmed digest differs from plan digest",
    )


def _revalidate_under_locks(stack, data, config_path, plan):
    """Plan courant reconstruit sous les verrous deja acquis."""
    try:
        # Plan deja consomme (demande EXECUTING/DONE/FAILED pour
        # ce digest) : refuse par code ferme avant toute
        # qualification, sans rejeu automatique.
        consumed = _open_source(
            stack, data, "heritage.db",
        ).execute(
            "SELECT 1 FROM deletion_requests"
            " WHERE plan_digest = ? AND status IN (?, ?, ?)"
            " LIMIT 1",
            (plan["plan_digest"], *REQUEST_BLOCKING_STATUSES),
        ).fetchone()
        require(
            consumed is None, PLAN_STALE, "Plan already consumed",
        )
        sources = plan_engine.collect_sources(
            stack, data, config_path,
        )
        content_ids = []
        entries = plan.get("entries")
        require(
            type(entries) is list and entries,
            PLAN_STALE,
            "Plan revalidation requires plan entries",
        )
        for entry in entries:
            require(type(entry) is dict, PLAN_STALE,
                    "Malformed plan entry")
            identifier = entry.get("content_id")
            require(
                type(identifier) is int and identifier >= 1,
                PLAN_STALE,
                "Malformed plan entry identifier",
            )
            content_ids.append(identifier)
        current = plan_engine.assemble_plan(
            plan_engine.generations_of(sources),
            plan_engine.entries_for(
                stack, data, content_ids,
                sources["local"], sources["remote"],
                sources["root"],
            ),
        )
    except sqlite3.Error:
        raise ConsoleFailure(
            SOURCE_INCONSISTENT, "Source database unreadable",
        ) from None
    require(current == plan, PLAN_STALE, "Plan changed since generation")
    return sources


def _persist_intent(store, plan):
    """Intention DELETE + demande EXECUTING, avant toute
    suppression ; refuse un plan deja consomme."""
    digest = plan["plan_digest"]
    with store.transaction():
        for entry in plan["entries"]:
            content_id = entry["content_id"]
            consumed = store.db.execute(
                "SELECT 1 FROM deletion_requests"
                " WHERE content_id = ? AND plan_digest = ?"
                " AND status IN (?, ?, ?)",
                (content_id, digest, *REQUEST_BLOCKING_STATUSES),
            ).fetchone()
            require(
                consumed is None,
                PLAN_STALE,
                "Plan already consumed for this content",
            )
            store.db.execute(
                "UPDATE contents SET desired_state = 'DELETE'"
                " WHERE content_id = ?",
                (content_id,),
            )
            cursor = store.db.execute(
                "INSERT INTO deletion_requests (content_id,"
                " status, requested_at, requested_by, reason,"
                " plan_digest) VALUES (?, 'EXECUTING', ?, ?, ?, ?)",
                (content_id, HeritageStore.now(), REQUEST_BY,
                 REQUEST_REASON, digest),
            )
            store.record_event(
                content_id,
                "DELETION_INTENT_RECORDED",
                {
                    "plan_digest": digest,
                    "request_id": cursor.lastrowid,
                    "amazon_ids": entry["amazon_ids"],
                    "local_copies": entry["local_copies"],
                },
            )
    return [
        store.db.execute(
            "SELECT request_id FROM deletion_requests"
            " WHERE content_id = ? AND plan_digest = ?"
            " AND status = 'EXECUTING'",
            (entry["content_id"], digest),
        ).fetchone()[0]
        for entry in plan["entries"]
    ]


def _fail(store, request_id, content_id, phase, support, error):
    """Tombstone FAILED trace, sans rollback ni purge."""
    with store.transaction():
        store.db.execute(
            "UPDATE deletion_requests SET status = 'FAILED'"
            " WHERE request_id = ?",
            (request_id,),
        )
        store.record_event(
            content_id,
            "DELETION_FAILED",
            {
                "phase": phase,
                "support": support,
                "error": str(error),
            },
        )


def _trash_remote(store, entry, digest, trash, sources, result):
    """Phase Amazon : identite distante fraiche verifiee juste
    avant chaque appel (ID exact + MD5 + taille), corbeille,
    absence de galerie prouvee par l'adaptateur. Zero action sur
    toute divergence ou erreur ; progression exacte par copie
    dans le resultat. Leve ConsoleFailure au premier probleme."""
    for amazon_id in entry["amazon_ids"]:
        identity = next(
            (
                (stored_md5, stored_size)
                for stored_md5, stored_size, observed_id, _, _
                in sources["remote"]["rows"]
                if observed_id == amazon_id
            ),
            None,
        )
        require(
            identity == (entry["md5"], entry["size"]),
            EXECUTION_FAILED,
            "Remote identity no longer exact",
        )
        try:
            fresh = trash.identity(amazon_id)
        except Exception:
            # Erreur de lecture d'identite : echec trace, zero
            # action, jamais d'erreur brute ni de rejeu.
            raise ConsoleFailure(
                EXECUTION_FAILED, "Remote identity lookup failed",
            ) from None
        require(
            type(fresh) is tuple and len(fresh) == 2
            and fresh[0] == entry["md5"]
            and fresh[1] == entry["size"],
            EXECUTION_FAILED,
            "Fresh remote identity no longer exact",
        )
        try:
            trash.move_to_trash(amazon_id)
            removed = trash.in_gallery(amazon_id) is False
        except Exception:
            # Erreur de l'adaptage corbeille : echec trace,
            # jamais d'erreur brute ni de rejeu automatique.
            raise ConsoleFailure(
                EXECUTION_FAILED, "Remote trash operation failed",
            ) from None
        require(
            removed,
            EXECUTION_FAILED,
            "Gallery removal not confirmed",
        )
        result["amazon_trashed"].append(amazon_id)
        with store.transaction():
            store.record_event(
                entry["content_id"],
                "DELETION_AMAZON_TRASHED",
                {
                    "amazon_id": amazon_id,
                    "md5": entry["md5"],
                    "size": entry["size"],
                    "plan_digest": digest,
                },
            )


def _openat_chain(path):
    """Ouvre un chemin absolu sans suivre aucun lien symbolique,
    au modele de _open_source de browser_upload.py : chaque
    composant est ouvert par openat depuis le descripteur du
    precedent (O_DIRECTORY|O_NOFOLLOW pour les parents,
    O_NOFOLLOW pour le fichier final). Retourne
    (descripteur du parent, descripteur du fichier) ; l'appelant
    ferme les deux. Toute divergence (lien, disparition, droit)
    est une OSError, jamais une lecture."""
    parts = path.parts
    if len(parts) < 2:
        raise OSError("Chemin invalide")
    dir_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in parts[1:-1]:
            next_fd = os.open(
                component,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=dir_fd,
            )
            os.close(dir_fd)
            dir_fd = next_fd
        file_fd = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd,
        )
    except OSError:
        os.close(dir_fd)
        raise
    return dir_fd, file_fd


def _fd_digest(fd):
    digest = hashlib.md5()
    with os.fdopen(os.dup(fd), "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remove_local(candidate, root, directories, entry):
    """Suppression locale protegee : perimetre canonique, aucun
    lien symbolique suivi dans aucun composant, fichier regulier
    ouvert par dir_fd O_NOFOLLOW, identite MD5 + taille par
    descripteur, stat final non suivie et comparaison
    dev/inode/taille/mtime juste avant l'unlink via dir_fd,
    absence confirmee dans ce meme parent."""
    require(
        candidate.is_relative_to(root)
        and any(
            candidate.is_relative_to(directory)
            for directory in directories
        ),
        EXECUTION_FAILED,
        "Copy outside configured scope",
    )
    name = candidate.parts[-1]
    try:
        dir_fd, file_fd = _openat_chain(candidate)
    except OSError:
        raise ConsoleFailure(
            EXECUTION_FAILED,
            "Local copy unreachable without following links",
        ) from None
    try:
        try:
            info = os.fstat(file_fd)
        except OSError:
            raise ConsoleFailure(
                EXECUTION_FAILED, "Local copy unreadable",
            ) from None
        require(
            stat.S_ISREG(info.st_mode),
            EXECUTION_FAILED,
            "Copy is not a regular file",
        )
        require(
            _fd_digest(file_fd) == entry["md5"]
            and info.st_size == entry["size"],
            EXECUTION_FAILED,
            "Local identity changed before deletion",
        )
        # Stat final non suivie, juste avant l'unlink : toute
        # substitution (inode, taille, mtime) est un refus.
        try:
            near = os.stat(
                name, dir_fd=dir_fd, follow_symlinks=False,
            )
        except OSError:
            raise ConsoleFailure(
                EXECUTION_FAILED, "Local copy unreadable near unlink",
            ) from None
        require(
            (near.st_dev, near.st_ino, near.st_size,
             near.st_mtime_ns)
            == (info.st_dev, info.st_ino, info.st_size,
                info.st_mtime_ns),
            EXECUTION_FAILED,
            "Copy replaced near unlink",
        )
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError:
            raise ConsoleFailure(
                EXECUTION_FAILED, "Local deletion failed",
            ) from None
        try:
            os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        except OSError:
            raise ConsoleFailure(
                EXECUTION_FAILED, "Absence not verifiable",
            ) from None
        else:
            raise ConsoleFailure(
                EXECUTION_FAILED, "Copy still present after deletion",
            )
    finally:
        os.close(file_fd)
        os.close(dir_fd)


def execute_deletion(data, config_path, plan, confirmed,
                     confirmed_digest, trash, sur_progres=None):
    """Execution BOTH complete ; leve ConsoleFailure pour tout
    refus precondition, rend un rapport DONE/FAILED sinon.

    `sur_progres(results)` : callback optionnel de progression, appele
    apres chaque contenu dont la demande passe a DONE, avec la liste
    live des resultats. La progression est best-effort : une exception
    du callback est avalee et n'interrompt jamais la suppression."""
    _require_confirmation(plan, confirmed, confirmed_digest)
    data = Path(data)
    with ExitStack() as stack:
        plan_engine.acquire_locks(stack, data)
        sources = _revalidate_under_locks(
            stack, data, config_path, plan,
        )
        # Sauvegarde patrimoine verifiee avant toute mutation.
        _backup(data, f"deletion-{plan['plan_digest'][:16]}")
        store = HeritageStore(data / "heritage.db", migrate=False)
        try:
            request_ids = _persist_intent(store, plan)
            root = sources["root"]
            inventory = PhysicalInventoryAdapter(config_path)
            directories = inventory.directories
            results = []
            failure = None
            for entry, request_id in zip(
                plan["entries"], request_ids,
            ):
                result = {
                    "content_id": entry["content_id"],
                    "md5": entry["md5"],
                    "size": entry["size"],
                    "desired_state": "DELETE",
                    "amazon_trashed": [],
                    "local_removed": [],
                    "status": "DONE",
                }
                results.append(result)
                phase = "AMAZON"
                try:
                    _trash_remote(
                        store, entry, plan["plan_digest"],
                        trash, sources, result,
                    )
                    phase = "LOCAL"
                    if entry["local_copies"]:
                        try:
                            inventory.check_mount()
                        except (OSError, RuntimeError):
                            raise ConsoleFailure(
                                EXECUTION_FAILED,
                                "Configured disk not mounted",
                            ) from None
                        for relative in entry["local_copies"]:
                            candidate = root / relative
                            _remove_local(
                                candidate, root, directories,
                                entry,
                            )
                            result["local_removed"].append(relative)
                            with store.transaction():
                                store.record_event(
                                    entry["content_id"],
                                    "DELETION_LOCAL_REMOVED",
                                    {
                                        "path": relative,
                                        "md5": entry["md5"],
                                        "size": entry["size"],
                                    },
                                )
                except ConsoleFailure as exc:
                    failure = exc
                    support = (
                        entry["amazon_ids"]
                        if phase == "AMAZON"
                        else entry["local_copies"]
                    )
                    _fail(
                        store, request_id, entry["content_id"],
                        phase, support, exc,
                    )
                    result["status"] = "FAILED"
                    break
                # Demande DONE des que toutes les copies de ce
                # contenu sont verifiees ; les suivants ne seront
                # plus que suspendus/FAILED en cas d'echec.
                with store.transaction():
                    store.db.execute(
                        "UPDATE deletion_requests"
                        " SET status = 'DONE'"
                        " WHERE request_id = ?",
                        (request_id,),
                    )
                    store.record_event(
                        entry["content_id"],
                        "DELETION_COMPLETED",
                        {"plan_digest": plan["plan_digest"]},
                    )
                if sur_progres is not None:
                    try:
                        sur_progres(results)
                    except Exception:
                        # La progression n'est jamais bloquante.
                        pass
            if failure is not None:
                # Le reste est suspendu : plus aucune demande
                # EXECUTING orpheline, chaque contenu suspendu
                # est trace par un event. Tombstones conserves.
                suspended = [
                    request_id
                    for request_id in request_ids
                    if store.db.execute(
                        "SELECT status FROM deletion_requests"
                        " WHERE request_id = ?",
                        (request_id,),
                    ).fetchone()[0] == "EXECUTING"
                ]
                with store.transaction():
                    for request_id in suspended:
                        content_id = store.db.execute(
                            "SELECT content_id FROM deletion_requests"
                            " WHERE request_id = ?",
                            (request_id,),
                        ).fetchone()[0]
                        store.record_event(
                            content_id,
                            "DELETION_SUSPENDED",
                            {"plan_digest": plan["plan_digest"]},
                        )
                    store.db.execute(
                        "UPDATE deletion_requests"
                        " SET status = 'FAILED'"
                        " WHERE plan_digest = ? AND status = 'EXECUTING'",
                        (plan["plan_digest"],),
                    )
            return {
                "contract_version": VERSION,
                "operation": OPERATION,
                "status": "DONE" if failure is None else "FAILED",
                "plan_digest": plan["plan_digest"],
                "results": results,
                "error_code": None if failure is None
                else failure.code,
            }
        finally:
            store.close()
