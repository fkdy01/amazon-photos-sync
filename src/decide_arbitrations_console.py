"""Console structuree HERITAGE_ARBITRATION_DECISION.

L6-05-P02-M03 : interface d'enregistrement des arbitrages. CLI sans
argument : lit une requete JSON stricte sur stdin, enregistre des
decisions d'arbitrage individuelles ou groupees (1 a 100) via la
logique metier M02 existante (heritage_absence.decide_arbitration
et HeritageStore), et repond par un unique document JSON sur
stdout. Aucun argument en ligne de commande : aucune commande
arbitraire, aucun chemin de base, aucune requete SQL n'est
accepte.

Contrat terminal (version 1) :

- entree stdin : un unique document JSON strict (<= 64 Kio),
  champs exactement : idempotency_key (chaine 16..128, jeu
  [A-Za-z0-9._:-]), decision (chaine strictement egal a RESTORE,
  ACCEPT_GAP ou REQUEST_DELETION), arbitrations (liste de 1 a 100
  objets dont les champs sont exactement arbitration_id et
  situation_key), et confirm_deletion (boolean strictement vrai,
  exige et uniquement autorise pour REQUEST_DELETION). Champs
  inconnus, doublons JSON, identifiants booleens, non entiers ou
  hors capacite SQLite (1..2^63-1), arbitrages en double,
  situation_key invalide, imbrication JSON excessive (profondeur
  maximale 8) : requete refusee. decided_by n'est jamais accepte
  depuis le client.
- sortie stdout : un unique document JSON strict (<= 4 Kio) avec
  les champs exacts : version, operation, status, outcome,
  replayed, idempotency_key, request_fingerprint, recorded,
  arbitration_ids, finished_at, backup_verified, error_code.
  status OK ou FAIL ; outcome RECORDED, REPLAYED ou null ; code
  retour 0 uniquement pour OK, 1 pour FAIL.
- stderr : progression JSONL bornee (<= 64 Kio), phases
  qualification / backup / recording, etats started / ok / failed.
  Jamais de chemins absolus, de traceback, de secret ni de SQL.

Decisions autorisees : RESTORE, ACCEPT_GAP et REQUEST_DELETION
pour LOCAL_ABSENT et AMAZON_ABSENT. BOTH_ABSENT : aucune decision
humaine autorisee ; l'acceptation automatique existante est
conservee telle quelle. RESTORE n'enregistre qu'une intention ;
REQUEST_DELETION ne cree qu'une demande PENDING_REVIEW ; aucune
operation physique, aucun appel reseau.

Fraicheur du patrimoine : sous les verrous et avant toute nouvelle
decision, la derniere actualisation patrimoniale (refresh_history)
doit correspondre aux dernieres generations qualifiees des
inventaires local.db et amazon.db (local_scan_id et
amazon_publication_id compares, mechanisms de qualification et de
fraicheur reutilises de refresh_heritage_console). Sources
absentes, incertaines ou incompatibles : ENGINE_PRECONDITION_FAILED ;
horodatages invalides ou perimes, patrimoine plus ancien que les
generations publiees : HERITAGE_SOURCE_STALE. Aucune actualisation
automatique des inventaires. Un rejeu authentique d'une decision
deja enregistree reste possible independamment de toute evolution
ulterieure des inventaires.

Transaction et idempotence : verrous inventory.lock puis local.lock
puis heritage.lock (ordre canonique) pendant tout le parcours ; une
transaction SQLite unique BEGIN IMMEDIATE pour le groupe entier,
aucun COMMIT intermediaire ; rollback integral au moindre echec,
y compris evenements, demandes de suppression et cle d'idempotence.
La table additive arbitration_idempotency est creee dans la meme
transaction (schema heritage reste en version 2). L'idempotence est
consultee en lecture seule sous les verrous avant toute sauvegarde.
Meme cle et meme requete (empreinte canonique identique) : le
resultat enregistre est valide strictement (structure complete,
nombre, selection, decisions, statuts DECIDED, aucun champ
inattendu) puis restitue (outcome REPLAYED) sans aucune nouvelle
ecriture metier ni aucune sauvegarde ; toute incoherence du
resultat enregistre : HERITAGE_INCONSISTENT ; meme cle et requete
differente : refus IDEMPOTENCY_CONFLICT, sans sauvegarde.
Sauvegarde coherence via l'API Backup precedant toute nouvelle
ecriture ; backup_verified est vrai uniquement lorsqu'une
sauvegarde verifiee precede la reponse (faux pour un rejeu, qui ne
produit aucune sauvegarde). Une base heritage absente ou
incompatible n'est jamais initialisee silencieusement.

Codes d'erreur fermes : ENGINE_BUSY, ENGINE_PRECONDITION_FAILED,
HERITAGE_SOURCE_STALE,
ARBITRATION_REQUEST_INVALID, ARBITRATION_CONFIRMATION_REQUIRED,
ARBITRATION_STATE_CONFLICT, ARBITRATION_SITUATION_FORBIDDEN,
IDEMPOTENCY_CONFLICT, HERITAGE_BACKUP_FAILED, HERITAGE_INCONSISTENT,
ENGINE_RESULT_UNKNOWN.
"""

import hashlib
import json
import os
import re
import sqlite3
import sys
from contextlib import (
    ExitStack,
    closing,
    redirect_stderr,
    redirect_stdout,
)
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync.download_manager import execution_lock
from amazon_sync.heritage_store import HeritageStore
from amazon_sync import heritage_absence
import refresh_heritage_console as rconsole


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

VERSION = 1
OPERATION = "HERITAGE_ARBITRATION_DECISION"
STDOUT_LIMIT_BYTES = 4096
STDERR_LIMIT_BYTES = 65536
STDIN_LIMIT_BYTES = 65536
MIN_GROUP = 1
MAX_GROUP = 100
MAX_JSON_DEPTH = 8
SQLITE_MAX_ID = 9223372036854775807

# Operateur fixe : decided_by n'est jamais fourni par le client.
OPERATOR = "CONSOLE"

HUMAN_DECISIONS = frozenset({
    "RESTORE", "ACCEPT_GAP", "REQUEST_DELETION",
})

KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]{16,128}")
SITUATION_KEY_PATTERN = re.compile(r"[a-f0-9]{64}")

BUSY = "ENGINE_BUSY"
PRECONDITION = "ENGINE_PRECONDITION_FAILED"
STALE = "HERITAGE_SOURCE_STALE"
INVALID_REQUEST = "ARBITRATION_REQUEST_INVALID"
CONFIRMATION_REQUIRED = "ARBITRATION_CONFIRMATION_REQUIRED"
STATE_CONFLICT = "ARBITRATION_STATE_CONFLICT"
SITUATION_FORBIDDEN = "ARBITRATION_SITUATION_FORBIDDEN"
IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
BACKUP_FAILED = "HERITAGE_BACKUP_FAILED"
INCONSISTENT = "HERITAGE_INCONSISTENT"
UNKNOWN = "ENGINE_RESULT_UNKNOWN"

REPLAY_RESULT_FIELDS = frozenset({
    "arbitration_id", "status", "decision",
})

LOCK_BUSY_MESSAGE = "Un autre gestionnaire est actif"

# Table additive creee dans la transaction du groupe ; le schema
# heritage reste en version 2 (aucune promotion).
IDEMPOTENCY_DDL = """
CREATE TABLE IF NOT EXISTS arbitration_idempotency (
    idempotency_key TEXT PRIMARY KEY,
    request_fingerprint TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""


class ConsoleFailure(Exception):
    """Echec normalise porteur d'un code d'erreur ferme."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def require(condition, code, message):
    if not condition:
        raise ConsoleFailure(code, message)


def error_code(exc):
    if isinstance(exc, ConsoleFailure):
        return exc.code
    if isinstance(exc, RuntimeError) and str(exc) == LOCK_BUSY_MESSAGE:
        return BUSY
    if isinstance(exc, sqlite3.OperationalError):
        return BUSY
    if isinstance(exc, FileNotFoundError):
        return PRECONDITION
    return UNKNOWN


def request_fingerprint(request):
    """Empreinte canonique de la requete validee."""
    canonical = json.dumps({
        "decision": request["decision"],
        "items": sorted(
            (
                {
                    "arbitration_id": item["arbitration_id"],
                    "situation_key": item["situation_key"],
                }
                for item in request["arbitrations"]
            ),
            key=lambda item: item["arbitration_id"],
        ),
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _reject_duplicate_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConsoleFailure(INVALID_REQUEST, "Duplicate JSON field")
        result[key] = value
    return result


def _depth_exceeded(raw):
    """Vrai si l'imbrication JSON depasse MAX_JSON_DEPTH."""
    depth = 0
    in_string = False
    escaped = False
    for char in raw:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                return True
        elif char in "]}":
            depth -= 1
    return False


def _read_request(stream):
    raw = stream.read(STDIN_LIMIT_BYTES + 1)
    require(
        len(raw.encode("utf-8")) <= STDIN_LIMIT_BYTES,
        INVALID_REQUEST, "Request document too large",
    )
    require(
        not _depth_exceeded(raw),
        INVALID_REQUEST, "Request nesting too deep",
    )
    try:
        request = json.loads(
            raw, object_pairs_hook=_reject_duplicate_fields
        )
    except ConsoleFailure:
        raise
    except ValueError:
        raise ConsoleFailure(
            INVALID_REQUEST, "Invalid JSON request document"
        ) from None
    except RecursionError:
        raise ConsoleFailure(
            INVALID_REQUEST, "Invalid JSON request document"
        ) from None
    require(
        isinstance(request, dict),
        INVALID_REQUEST, "Request must be a JSON object",
    )
    return request


def _validate_request(request):
    allowed = {"idempotency_key", "decision", "arbitrations"}
    decision = request.get("decision")
    if decision == "REQUEST_DELETION":
        allowed.add("confirm_deletion")
    require(
        {"idempotency_key", "decision", "arbitrations"} <= set(request)
        and set(request) <= allowed,
        INVALID_REQUEST, "Unexpected request fields",
    )
    key = request["idempotency_key"]
    require(
        isinstance(key, str) and KEY_PATTERN.fullmatch(key),
        INVALID_REQUEST, "Invalid idempotency key",
    )
    require(
        isinstance(decision, str) and decision in HUMAN_DECISIONS,
        INVALID_REQUEST, "Decision not allowed by this console",
    )
    if decision == "REQUEST_DELETION":
        require(
            request.get("confirm_deletion") is True,
            CONFIRMATION_REQUIRED,
            "Explicit deletion confirmation required",
        )
    items = request["arbitrations"]
    require(
        isinstance(items, list)
        and MIN_GROUP <= len(items) <= MAX_GROUP,
        INVALID_REQUEST, "Arbitration group size out of range",
    )
    seen = set()
    for item in items:
        require(
            isinstance(item, dict)
            and set(item) == {"arbitration_id", "situation_key"},
            INVALID_REQUEST, "Unexpected arbitration fields",
        )
        arbitration_id = item["arbitration_id"]
        require(
            type(arbitration_id) is int
            and 1 <= arbitration_id <= SQLITE_MAX_ID,
            INVALID_REQUEST, "Invalid arbitration identifier",
        )
        situation_key = item["situation_key"]
        require(
            isinstance(situation_key, str)
            and SITUATION_KEY_PATTERN.fullmatch(situation_key),
            INVALID_REQUEST, "Invalid situation key",
        )
        require(
            arbitration_id not in seen,
            INVALID_REQUEST, "Duplicate arbitration selection",
        )
        seen.add(arbitration_id)
    return request


def _check_schema(db, required, code):
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    for table, columns in required.items():
        require(table in tables, code, "Incompatible heritage schema")
        present = {
            row[1] for row in db.execute(f"PRAGMA table_info({table})")
        }
        require(
            set(columns) <= present,
            code, "Incompatible heritage schema",
        )


def _qualify_heritage(data):
    """Base heritage existante, intacte et compatible ; jamais creee."""
    path = data / "heritage.db"
    require(path.exists(), PRECONDITION, "Heritage database missing")
    try:
        with closing(sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True,
        )) as db:
            db.execute("PRAGMA query_only=ON")
            require(
                db.execute("PRAGMA integrity_check").fetchall()
                == [("ok",)],
                PRECONDITION, "Heritage integrity failure",
            )
            require(
                db.execute("PRAGMA user_version").fetchone()[0]
                in HeritageStore.SUPPORTED_SCHEMA_VERSIONS,
                PRECONDITION, "Unsupported heritage schema version",
            )
            _check_schema(db, {
                "contents": ("content_id", "md5", "size"),
                "locations": ("location_id", "content_id"),
                "events": ("event_id", "content_id"),
                "deletion_requests": ("request_id", "content_id"),
                "arbitrations": heritage_absence.ARBITRATION_COLUMNS,
            }, PRECONDITION)
    except sqlite3.Error:
        raise ConsoleFailure(
            PRECONDITION, "Heritage database unreadable"
        ) from None


def _backup(data, stamp):
    """Sauvegarde coherence via l'API Backup, verifiee, unique."""
    source_path = data / "heritage.db"
    destination = (
        data / "backups" / f"heritage-before-arbitration-{stamp}.db"
    )
    try:
        destination.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(
            source_path.as_uri() + "?mode=ro", uri=True,
        )) as source:
            with closing(sqlite3.connect(destination)) as target:
                source.backup(target)
                require(
                    target.execute("PRAGMA quick_check").fetchall()
                    == [("ok",)],
                    BACKUP_FAILED, "Backup integrity failure",
                )
                require(
                    not target.execute(
                        "PRAGMA foreign_key_check"
                    ).fetchone(),
                    BACKUP_FAILED, "Backup referential failure",
                )
        os.chmod(destination, 0o600)
    except ConsoleFailure:
        raise
    except (sqlite3.Error, OSError):
        raise ConsoleFailure(
            BACKUP_FAILED, "Heritage backup failure"
        ) from None


def _validate_arbitration(store, arbitration_id, expected_key):
    row = store.db.execute(
        "SELECT situation, situation_key, status FROM arbitrations"
        " WHERE arbitration_id=?",
        (arbitration_id,),
    ).fetchone()
    require(row is not None, STATE_CONFLICT, "Unknown arbitration")
    require(row[2] == "PENDING", STATE_CONFLICT, "Arbitration not pending")
    require(
        row[0] != "BOTH_ABSENT",
        SITUATION_FORBIDDEN,
        "No human decision allowed for bilateral disappearance",
    )
    require(
        row[1] == expected_key,
        STATE_CONFLICT, "Situation changed since selection",
    )


def _parse_replay(result_json, request):
    """Validation stricte d'un resultat enregistre avant restitution.

    Structure complete et types exacts, nombre de results egal a la
    selection, identifiants exactement conformes (ensemble et absence
    de doublon), decisions conformes a la requete, statuts DECIDED,
    aucun champ inattendu. Toute incoherence : HERITAGE_INCONSISTENT,
    sans succes ni nouvelle ecriture metier.
    """
    try:
        results = json.loads(
            result_json, object_pairs_hook=_reject_duplicate_fields
        )
    except (TypeError, ValueError, RecursionError, ConsoleFailure):
        raise ConsoleFailure(
            INCONSISTENT, "Stored result unreadable"
        ) from None
    items = request["arbitrations"]
    require(
        isinstance(results, list) and len(results) == len(items),
        INCONSISTENT, "Stored result size mismatch",
    )
    seen = set()
    # Comme pour request_fingerprint, la selection est non ordonnee.
    # Restituer les identifiants dans leur ordre initial.
    expected = {item["arbitration_id"] for item in items}
    for result in results:
        require(
            isinstance(result, dict)
            and set(result) == set(REPLAY_RESULT_FIELDS),
            INCONSISTENT, "Stored result structure invalid",
        )
        require(
            type(result["arbitration_id"]) is int
            and result["arbitration_id"] in expected,
            INCONSISTENT, "Stored result selection mismatch",
        )
        require(
            result["status"] == "DECIDED",
            INCONSISTENT, "Stored result not decided",
        )
        require(
            result["decision"] == request["decision"],
            INCONSISTENT, "Stored decision mismatch",
        )
        require(
            result["arbitration_id"] not in seen,
            INCONSISTENT, "Stored result carries duplicates",
        )
        seen.add(result["arbitration_id"])
    return results


def _lookup_idempotency(data, key):
    """Consultation en lecture seule de l'idempotence, sous verrous.

    Effectuee avant toute sauvegarde : un rejeu authentique ou une
    collision de cle ne declenche aucune sauvegarde supplementaire.
    """
    path = data / "heritage.db"
    try:
        with closing(sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True,
        )) as db:
            db.execute("PRAGMA query_only=ON")
            tables = {
                row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "arbitration_idempotency" not in tables:
                return None
            return db.execute(
                "SELECT request_fingerprint, result_json"
                " FROM arbitration_idempotency WHERE idempotency_key=?",
                (key,),
            ).fetchone()
    except sqlite3.Error:
        raise ConsoleFailure(
            PRECONDITION, "Heritage database unreadable"
        ) from None


def _open_inventory(stack, data, name):
    """Inventaire source en lecture seule via le mecanisme existant
    de refresh_heritage_console ; tout echec d'ouverture devient une
    precondition fermee (source absente, illisible, incertaine ou
    incompatible)."""
    try:
        return rconsole._open_source(stack, data, name)
    except rconsole.ConsoleFailure:
        raise ConsoleFailure(
            PRECONDITION, "Source inventory unavailable or inconsistent"
        ) from None


def _qualify_sources(stack, data):
    """Fraicheur du patrimoine, sous les verrous et avant toute
    nouvelle decision : la derniere actualisation patrimoniale doit
    correspondre aux dernieres generations qualifiees publiees dans
    local.db et amazon.db. Aucune actualisation automatique."""
    local = _open_inventory(stack, data, "local.db")
    _check_schema(local, {
        "assets": rconsole.LOCAL_ASSET_COLUMNS,
        "errors": ("path", "error", "updated_at"),
        "scan_history": (
            "scan_id", "status", "finished_at", "scan_limit",
            "cleanup_requested", "qualified_for_absence",
            "error_message", "stats_json",
        ),
    }, PRECONDITION)
    scan = local.execute("""
        SELECT scan_id, status, finished_at, scan_limit,
               cleanup_requested, qualified_for_absence, error_message,
               stats_json
        FROM scan_history ORDER BY scan_id DESC LIMIT 1
    """).fetchone()
    require(
        scan is not None, PRECONDITION, "Local generation missing"
    )
    require(
        scan[1] == "COMPLETE" and scan[3] is None and scan[4] == 0
        and scan[5] == 0 and scan[6] is None,
        PRECONDITION, "Latest local generation not qualified",
    )
    require(
        rconsole.fresh_timestamp(scan[2]),
        STALE, "Local scan timestamp invalid or stale",
    )
    local_count = local.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    try:
        stats = json.loads(scan[7], object_pairs_hook=_reject_duplicate_fields)
    except (TypeError, ValueError, RecursionError, ConsoleFailure):
        raise ConsoleFailure(PRECONDITION, "Invalid local statistics") from None
    counters = {
        "processed": local_count, "unseen_assets": 0,
        "errors": 0, "cache_errors": 0,
    }
    require(
        local_count > 0 and isinstance(stats, dict)
        and all(type(stats.get(k)) is int and stats[k] == v
                for k, v in counters.items())
        and not local.execute("SELECT 1 FROM errors LIMIT 1").fetchone(),
        PRECONDITION, "Inconsistent local inventory",
    )
    remote = _open_inventory(stack, data, "amazon.db")
    _check_schema(remote, {
        "assets": ("amazon_id", "md5", "size", "filename", "capture_date"),
        "publication_history": (
            "publication_id", "published_at", "new_count",
        ),
    }, PRECONDITION)
    for source in (local, remote):
        require(
            not source.execute("""
                SELECT 1 FROM assets
                WHERE md5 IS NULL OR length(md5) != 32
                   OR lower(md5) GLOB '*[^0-9a-f]*'
                   OR typeof(size) != 'integer' OR size < 0
                LIMIT 1
            """).fetchone(),
            PRECONDITION, "Invalid asset identity",
        )
    require(
        not remote.execute(
            "SELECT 1 FROM assets WHERE amazon_id IS NULL OR amazon_id='' LIMIT 1"
        ).fetchone(),
        PRECONDITION, "Invalid Amazon identity",
    )
    count = remote.execute(
        "SELECT COUNT(*) FROM assets"
    ).fetchone()[0]
    require(count > 0, PRECONDITION, "Empty remote inventory")
    publication = remote.execute("""
        SELECT publication_id, published_at, new_count
        FROM publication_history ORDER BY publication_id DESC LIMIT 1
    """).fetchone()
    require(
        publication is not None, PRECONDITION,
        "Published remote inventory required",
    )
    require(
        publication[2] == count, PRECONDITION,
        "Remote publication count mismatch",
    )
    require(
        rconsole.fresh_timestamp(publication[1]),
        STALE, "Remote publication timestamp invalid or stale",
    )
    try:
        with closing(sqlite3.connect(
            (data / "heritage.db").as_uri() + "?mode=ro", uri=True,
        )) as heritage:
            heritage.execute("PRAGMA query_only=ON")
            last = heritage.execute("""
                SELECT local_scan_id, amazon_publication_id
                FROM refresh_history ORDER BY refresh_id DESC LIMIT 1
            """).fetchone()
    except sqlite3.Error:
        raise ConsoleFailure(
            PRECONDITION, "Heritage database unreadable"
        ) from None
    require(last is not None, STALE, "Heritage never refreshed")
    require(
        tuple(last) == (scan[0], publication[0]),
        STALE, "Heritage older than published source generations",
    )


def _report(request, fingerprint, outcome, arbitration_ids,
            backup_verified):
    return {
        "version": VERSION,
        "operation": OPERATION,
        "status": "OK",
        "outcome": outcome,
        "replayed": outcome == "REPLAYED",
        "idempotency_key": request["idempotency_key"],
        "request_fingerprint": fingerprint,
        "recorded": len(arbitration_ids),
        "arbitration_ids": arbitration_ids,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "backup_verified": backup_verified,
        "error_code": None,
    }


def _record(data, request, fingerprint, emit):
    store = HeritageStore(data / "heritage.db", migrate=False)
    results = None
    replay = None
    try:
        store.db.execute("BEGIN IMMEDIATE")
        try:
            store.db.execute(IDEMPOTENCY_DDL)
            existing = store.db.execute(
                "SELECT request_fingerprint, result_json"
                " FROM arbitration_idempotency WHERE idempotency_key=?",
                (request["idempotency_key"],),
            ).fetchone()
            if existing is not None:
                require(
                    existing[0] == fingerprint,
                    IDEMPOTENCY_CONFLICT,
                    "Idempotency key already bound to another request",
                )
                replay = _parse_replay(existing[1], request)
            else:
                for item in request["arbitrations"]:
                    _validate_arbitration(
                        store,
                        item["arbitration_id"],
                        item["situation_key"],
                    )
                emit("recording", "started")
                results = [
                    heritage_absence.decide_arbitration(
                        store,
                        item["arbitration_id"],
                        request["decision"],
                        OPERATOR,
                    )
                    for item in request["arbitrations"]
                ]
                store.db.execute(
                    "INSERT INTO arbitration_idempotency ("
                    " idempotency_key, request_fingerprint,"
                    " result_json, created_at"
                    ") VALUES (?, ?, ?, ?)",
                    (
                        request["idempotency_key"],
                        fingerprint,
                        json.dumps(
                            results, sort_keys=True,
                            separators=(",", ":"),
                        ),
                        store.now(),
                    ),
                )
        except BaseException as exc:
            if store.db.in_transaction:
                store.db.rollback()
            if isinstance(exc, ConsoleFailure):
                raise
            if isinstance(exc, ValueError):
                raise ConsoleFailure(
                    STATE_CONFLICT, "Arbitration refused by engine"
                ) from None
            raise ConsoleFailure(
                INCONSISTENT, "Recording interrupted"
            ) from None
        if replay is None:
            try:
                store.commit()
            except BaseException:
                if store.db.in_transaction:
                    store.db.rollback()
                    raise ConsoleFailure(
                        INCONSISTENT, "Commit rejected"
                    ) from None
                raise ConsoleFailure(
                    UNKNOWN, "Commit outcome uncertain"
                ) from None
            emit("recording", "ok", recorded=len(results))
    finally:
        store.close()
    if replay is not None:
        emit("recording", "ok", recorded=len(replay), replayed=True)
        arbitration_ids = [
            result["arbitration_id"] for result in replay
        ]
    else:
        arbitration_ids = [
            result["arbitration_id"] for result in results
        ]
    return _report(
        request, fingerprint,
        "REPLAYED" if replay is not None else "RECORDED",
        arbitration_ids,
        # Une sauvegarde verifiee precede toujours cette reponse :
        # le rejeu nominal est traite en amont, sans sauvegarde.
        True,
    )


def decide(data, request, emit):
    """Orchestration complete ; leve ConsoleFailure ou erreur moteur."""
    os.umask(0o077)
    data = Path(data).resolve()
    fingerprint = request_fingerprint(request)
    with ExitStack() as stack:
        for name in ("inventory.lock", "local.lock", "heritage.lock"):
            stack.enter_context(execution_lock(data / name))
        emit("qualification", "started")
        _qualify_heritage(data)
        existing = _lookup_idempotency(
            data, request["idempotency_key"]
        )
        if existing is not None:
            # Rejeu authentique : independant de toute evolution
            # ulterieure des inventaires ; aucune sauvegarde,
            # aucune ecriture metier.
            require(
                existing[0] == fingerprint,
                IDEMPOTENCY_CONFLICT,
                "Idempotency key already bound to another request",
            )
            replay = _parse_replay(existing[1], request)
            emit("qualification", "ok")
            emit(
                "recording", "ok",
                recorded=len(replay), replayed=True,
            )
            return _report(
                request, fingerprint, "REPLAYED",
                [result["arbitration_id"] for result in replay],
                False,
            )
        _qualify_sources(stack, data)
        emit("qualification", "ok")
        emit("backup", "started")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        _backup(data, stamp)
        emit("backup", "ok", verified=True)
        return _record(data, request, fingerprint, emit)


class _Sink:

    """Recolte et jette stdout/stderr : aucun log brut relais."""

    def write(self, data):
        return len(data)


class _Progress:

    """Evenements JSONL de phase, bornes et assainis, sur stderr."""

    def __init__(self, stream=None):
        self.stream = sys.stderr if stream is None else stream
        self.written = 0
        self.open_phase = None

    def emit(self, phase, status, **counters):
        event = {"phase": phase, "status": status, **counters}
        if status == "started":
            self.open_phase = phase
        elif status == "ok":
            self.open_phase = None
        self._write(event)

    def fail_open_phase(self):
        if self.open_phase is not None:
            self._write({"phase": self.open_phase, "status": "failed"})
            self.open_phase = None

    def _write(self, event):
        line = json.dumps(
            event, ensure_ascii=True, sort_keys=True,
            separators=(",", ":"),
        ) + "\n"
        size = len(line.encode("utf-8"))
        if self.written + size > STDERR_LIMIT_BYTES:
            return
        try:
            self.stream.write(line)
            self.stream.flush()
        except (OSError, ValueError):
            return
        self.written += size


def _failure_report(code, known=None):
    known = known or {}
    report = {
        "version": VERSION,
        "operation": OPERATION,
        "status": "FAIL",
        "outcome": None,
        "replayed": None,
        "idempotency_key": None,
        "request_fingerprint": None,
        "recorded": None,
        "arbitration_ids": None,
        "finished_at": None,
        "backup_verified": None,
        "error_code": code,
    }
    report.update(
        {key: value for key, value in known.items() if key in report}
    )
    return report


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
        # Arguments inattendus (dont --help) : aucune decision.
        _write_report(_failure_report(PRECONDITION))
        return 1

    try:
        request = _validate_request(_read_request(sys.stdin))
    except Exception as exc:
        _write_report(_failure_report(error_code(exc)))
        return 1

    try:
        with redirect_stdout(_Sink()), redirect_stderr(_Sink()):
            report = decide(DATA, request, progress.emit)
    except Exception as exc:
        progress.fail_open_phase()
        _write_report(_failure_report(error_code(exc)))
        return 1

    return 0 if _write_report(report)["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
