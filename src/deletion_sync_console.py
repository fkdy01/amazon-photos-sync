"""Console structuree DELETION_SYNC (L8-04-M01).

CLI sans argument : deux modes dans un seul script, a partir des
moteurs existants deletion_plan (L8-01) et deletion_execution
(L8-02) et du connecteur corbeille BrowserTrashClient (L8-03).
Aucune autre action : aucune actualisation des inventaires ni du
patrimoine, aucune publication de plan, aucun rejeu automatique,
aucun retry.

Contrat terminal (version 1) :

- stdin : une demande JSON stricte et boornee (<= 64 Kio), champs
  exacts selon le mode. mode "preview" : {mode, content_ids},
  selection de 1 a 100 content_id entiers positifs sans doublon
  (validation fine par le moteur). mode "execute" : {mode, plan,
  plan_digest, scope, confirm}, ou plan est exactement le plan
  immuable renvoye par le preview, plan_digest un SHA-256 64
  caracteres hexadecimaux minuscules, scope strictement "BOTH" et
  confirm strictement vrai (booleen ; toute autre valeur est un
  refus DELETION_CONFIRMATION_REQUIRED avant toute action).
  Champs inconnus, doublons JSON, identifiants booleens,
  imbrication excessive (profondeur maximale 8) : requete refusee.
  Aucun chemin, aucune URL et aucun secret n'est accepte.
- stdout : un unique document JSON strict (<= 64 Kio) avec les
  champs exacts : version (entier 1), operation ("DELETION_SYNC"),
  status ("OK" ou "FAIL"), mode, plan_id (chaine|null),
  plan_digest (chaine|null), selected_count (entier|null),
  trashed_count (entier|null), removed_count (entier|null),
  failed_count (entier|null), plan (objet|null, renvoye par le
  preview seulement), results (liste|null, execute seulement),
  finished_at (ISO 8601|null), error_code (chaine|null).
  Le plan du preview est qualifie, canonique et immuable (sans
  horloge murale) : deux previews sur des sources inchangees
  produisent le meme plan et le meme digest. Les chemins locaux
  sont toujours relatifs ; aucun chemin absolu n'apparait dans
  le rapport. Code retour 0 pour OK, 1 pour FAIL ; un resultat
  partiellement reussi est un FAIL, jamais un succes.
- stderr : progression JSONL boornee (<= 64 Kio), phases preview
  et execution, etats started / progress / ok / failed (la
  progression par contenu est cadencee et best-effort). Jamais de chemins
  absolus, d'exceptions brutes ni de secrets.

Execute : ancre de compte data/account-identity.json exigee avant
toute ouverture de session (sinon ENGINE_PRECONDITION_FAILED) ;
BrowserTrashClient est cree avec headless=False ; le moteur
revalide fraichement le plan sous les verrous moteur existants,
exige la confirmation explicite BOTH et le digest exact, sauve
garde le patrimoine avant toute mutation, phase Amazon d'abord
(identite fraiche, PATCH corbeille unique, absence de galerie
prouvee), puis suppression locale protegee. Aucune action si la
confirmation est absente. Pas de retry, meme ambigu.

Liste fermee d'erreurs : ENGINE_BUSY,
ENGINE_PRECONDITION_FAILED, DELETION_REQUEST_INVALID,
DELETION_CONFIRMATION_REQUIRED,
DELETION_PLAN_SELECTION_INVALID,
DELETION_PLAN_CONTENT_REFUSED, DELETION_PLAN_STALE,
DELETION_CONFIRMATION_INVALID, PLAN_SOURCE_INCONSISTENT,
PLAN_HERITAGE_INCONSISTENT, LOCAL_DISK_UNAVAILABLE,
HERITAGE_SOURCE_STALE, HERITAGE_SOURCE_INCONSISTENT,
HERITAGE_BACKUP_FAILED, DELETION_EXECUTION_FAILED,
ENGINE_RESULT_UNKNOWN.
"""

import json
import re
import sys

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync.account_identity import load_anchor
from amazon_sync.browser_trash import BrowserTrashClient
from deletion_execution import execute_deletion
from deletion_plan import SCOPE_BOTH, build_deletion_plan
from refresh_heritage_console import (
    LOCK_BUSY_MESSAGE,
    ConsoleFailure,
    _Progress,
    _Sink,
    require,
)


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CONFIG = ROOT / "config/local_scope.json"

VERSION = 1
OPERATION = "DELETION_SYNC"
STDOUT_LIMIT_BYTES = 65536
STDIN_LIMIT_BYTES = 65536
MAX_JSON_DEPTH = 8

BUSY = "ENGINE_BUSY"
PRECONDITION = "ENGINE_PRECONDITION_FAILED"
REQUEST_INVALID = "DELETION_REQUEST_INVALID"
CONFIRMATION_REQUIRED = "DELETION_CONFIRMATION_REQUIRED"
UNKNOWN = "ENGINE_RESULT_UNKNOWN"

DIGEST_RE = re.compile(r"[a-f0-9]{64}")

PREVIEW_FIELDS = frozenset({"mode", "content_ids"})
EXECUTE_FIELDS = frozenset({
    "mode", "plan", "plan_digest", "scope", "confirm",
})

REPORT_FIELDS = (
    "version", "operation", "status", "mode", "plan_id",
    "plan_digest", "selected_count", "trashed_count",
    "removed_count", "failed_count", "plan", "results",
    "finished_at", "error_code",
)


def error_code(exc):
    if isinstance(exc, ConsoleFailure):
        return exc.code
    if isinstance(exc, RuntimeError) and str(exc) == LOCK_BUSY_MESSAGE:
        return BUSY
    return UNKNOWN


def _now():
    return datetime.now(timezone.utc).isoformat()


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConsoleFailure(
                REQUEST_INVALID, "Duplicate JSON field"
            )
        result[key] = value
    return result


def _check_depth(value, level=0):
    if level > MAX_JSON_DEPTH:
        raise ConsoleFailure(
            REQUEST_INVALID, "Request nesting too deep"
        )
    if isinstance(value, dict):
        for child in value.values():
            _check_depth(child, level + 1)
    elif isinstance(value, list):
        for child in value:
            _check_depth(child, level + 1)


def _read_request(stream):
    """Entree JSON stricte et boornee ; jamais de demande partielle."""
    try:
        raw = stream.read(STDIN_LIMIT_BYTES + 1)
    except (OSError, ValueError):
        raise ConsoleFailure(
            REQUEST_INVALID, "Request unreadable"
        ) from None
    if raw is None or len(raw.encode("utf-8", "replace")) > STDIN_LIMIT_BYTES:
        raise ConsoleFailure(
            REQUEST_INVALID, "Request too large"
        )
    try:
        request = json.loads(
            raw, object_pairs_hook=_strict_object
        )
    except (ValueError, RecursionError):
        raise ConsoleFailure(
            REQUEST_INVALID, "Request not strict JSON"
        ) from None
    if not isinstance(request, dict):
        raise ConsoleFailure(
            REQUEST_INVALID, "Request must be an object"
        )
    _check_depth(request)
    return request


def _validate_request(request):
    """Schema ferme de la demande ; aucun chemin ni secret accepte."""
    mode = request.get("mode")
    require(
        mode in ("preview", "execute"),
        REQUEST_INVALID,
        "Request mode invalid",
    )
    if mode == "preview":
        require(
            set(request) == PREVIEW_FIELDS,
            REQUEST_INVALID,
            "Request fields invalid",
        )
        # La selection fine (1..100, entiers positifs, sans
        # doublon) est validee par le moteur (refus ferme).
        return request
    require(
        set(request) == EXECUTE_FIELDS,
        REQUEST_INVALID,
        "Request fields invalid",
    )
    require(
        type(request["plan"]) is dict,
        REQUEST_INVALID,
        "Request plan must be an object",
    )
    digest = request["plan_digest"]
    require(
        type(digest) is str and DIGEST_RE.fullmatch(digest) is not None,
        REQUEST_INVALID,
        "Request plan digest invalid",
    )
    require(
        request["scope"] == SCOPE_BOTH,
        REQUEST_INVALID,
        "Request scope must be BOTH",
    )
    # Confirmation BOTH explicite : booleen strictement vrai.
    # Aucune action si la confirmation est absente ou fausse.
    require(
        request["confirm"] is True,
        CONFIRMATION_REQUIRED,
        "Explicit boolean confirmation required",
    )
    return request


def _empty_report():
    return {
        "version": VERSION,
        "operation": OPERATION,
        "status": None,
        "mode": None,
        "plan_id": None,
        "plan_digest": None,
        "selected_count": None,
        "trashed_count": None,
        "removed_count": None,
        "failed_count": None,
        "plan": None,
        "results": None,
        "finished_at": None,
        "error_code": None,
    }


def _failure_report(code, known=None):
    report = _empty_report()
    report["status"] = "FAIL"
    report["error_code"] = code
    report.update({
        key: value for key, value in (known or {}).items()
        if key in report
    })
    return report


def _open_trash(anchor_path):
    """Session corbeille : compte ancre, browser non headless.

    Le connecteur verifie lui-meme l'identite du compte contre
    l'ancre avant tout appel mutant (L8-03)."""
    return BrowserTrashClient(anchor_path, headless=False)


def _preview(data, config_path, request, progress):
    """Plan immuable qualifie ; aucune mutation, aucune session."""
    progress.emit("preview", "started")
    plan = build_deletion_plan(
        data, config_path, request["content_ids"],
    )
    progress.emit(
        "preview", "ok", selected_count=len(plan["entries"])
    )
    report = _empty_report()
    report.update({
        "status": "OK",
        "mode": "preview",
        "plan_id": plan["plan_id"],
        "plan_digest": plan["plan_digest"],
        "selected_count": len(plan["entries"]),
        "plan": plan,
        "finished_at": _now(),
    })
    return report


def _execute(data, config_path, request, progress):
    """Execution BOTH sous confirmation explicite, via le moteur
    L8-02 (revalidation fraiche, verrous, sauvegarde, pas de
    retry) et le connecteur corbeille L8-03."""
    progress.emit("execution", "started")
    anchor_path = data / "account-identity.json"
    try:
        load_anchor(anchor_path)
    except Exception:
        raise ConsoleFailure(
            PRECONDITION, "Identity anchor unavailable or invalid",
        ) from None
    total = len(request["plan"]["entries"])

    def _sur_progres(results):
        # Progression par contenu : etat `progress` borne du contrat
        # stderr (cadence existante), jamais une preuve terminale.
        progress.emit(
            "execution", "progress",
            selected_count=total,
            done_count=sum(
                1 for result in results if result["status"] == "DONE"),
            trashed_count=sum(
                len(result["amazon_trashed"]) for result in results),
            removed_count=sum(
                len(result["local_removed"]) for result in results),
            failed_count=sum(
                1 for result in results if result["status"] != "DONE"),
        )

    with _open_trash(anchor_path) as trash:
        engine = execute_deletion(
            data, config_path, request["plan"],
            request["confirm"], request["plan_digest"], trash,
            sur_progres=_sur_progres,
        )
    results = engine["results"]
    done = engine["status"] == "DONE"
    trashed = sum(len(result["amazon_trashed"]) for result in results)
    removed = sum(len(result["local_removed"]) for result in results)
    failed = sum(
        1 for result in results if result["status"] != "DONE"
    )
    plan = request["plan"]
    plan_id = plan.get("plan_id")
    progress.emit(
        "execution", "ok" if done else "failed",
        selected_count=len(plan["entries"]),
        trashed_count=trashed, removed_count=removed,
        failed_count=failed,
    )
    report = _empty_report()
    report.update({
        "status": "OK" if done else "FAIL",
        "mode": "execute",
        "plan_id": plan_id if type(plan_id) is str else None,
        "plan_digest": engine["plan_digest"],
        "selected_count": len(plan["entries"]),
        "trashed_count": trashed,
        "removed_count": removed,
        "failed_count": failed,
        "results": results,
        "finished_at": _now(),
        "error_code": engine["error_code"],
    })
    return report


def deletion_sync(data, config_path, request, progress):
    data = Path(data)
    if request["mode"] == "preview":
        return _preview(data, config_path, request, progress)
    return _execute(data, config_path, request, progress)


def _write_report(report):
    try:
        payload = json.dumps(
            report, ensure_ascii=True, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        )
    except (TypeError, ValueError):
        report = _failure_report(UNKNOWN)
        payload = json.dumps(report)
    if len(payload.encode("utf-8")) > STDOUT_LIMIT_BYTES:
        report = _failure_report(UNKNOWN)
        payload = json.dumps(report)
    sys.stdout.write(payload + "\n")
    sys.stdout.flush()
    return report


def main(argv=None):

    argv = sys.argv[1:] if argv is None else argv

    progress = _Progress()

    if argv:
        # Arguments inattendus (dont --help) : aucune execution.
        _write_report(_failure_report(PRECONDITION))
        return 1

    try:
        with redirect_stdout(_Sink()), redirect_stderr(_Sink()):
            request = _validate_request(_read_request(sys.stdin))
            report = deletion_sync(DATA, CONFIG, request, progress)
    except Exception as exc:
        progress.fail_open_phase()
        _write_report(_failure_report(error_code(exc)))
        return 1

    return 0 if _write_report(report)["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
