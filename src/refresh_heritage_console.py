"""Console structuree HERITAGE_REFRESH.

CLI sans argument : actualisation transactionnelle du referentiel
patrimonial (data/heritage.db) a partir des deux inventaires publies
data/local.db et data/amazon.db, en lecture seule, sans aucun appel
reseau. Parcours BOTH uniquement : les deux generations de source
sont obligatoires.

Contrat terminal (version 1) :

- stdout : un unique document JSON strict (<= 4 Kio) avec les champs
  exacts : version, operation, status, outcome, qualified, published,
  qualified_for_absence, refresh_id, local_scan_id,
  local_finished_at, amazon_publication_id, amazon_published_at,
  finished_at, backup_verified, contents_before, contents_after,
  contents_added, locations_before, locations_after,
  locations_added, events_added, error_code.
  status OK ou FAIL ; outcome PUBLISHED, NO_CHANGE ou null ; code
  retour 0 uniquement pour OK, 1 pour FAIL.
- stderr : progression JSONL bornee (<= 64 Kio), phases
  qualification / backup / observation / publication, etats
  started / ok / failed. Champs autorises par evenement :
    qualification started : aucun compteur
    qualification ok      : local_assets, amazon_assets
    backup started        : aucun compteur
    backup ok             : verified
    observation started   : aucun compteur
    observation ok        : local_observed, amazon_observed
    publication started   : aucun compteur
    publication ok        : refresh_id, contents_added,
                            locations_added, events_added, published
    <phase> failed        : aucun compteur
  Jamais de chemins absolus, de noms de photos, d'identifiants
  Amazon, de MD5 individuels ni d'exceptions brutes.

Flux : verrous inventory.lock puis local.lock puis heritage.lock
conserver pendant tout le parcours, qualification stricte des deux
sources (fraicheur <= 24 h, horodatages a fuseau, scan local complet
et empreintes conforme au disque), snapshots des deux sources
conserves ouverts jusqu'a la fin de la publication sous les verrous
moteur, sauvegarde coherent via l'API Backup precedant toute
ecriture, puis transaction SQLite unique BEGIN IMMEDIATE contenant
la migration additive refresh_history (V1 -> V2), le snapshot
faisant autorite, les observations, la preuve refresh_history et
les controles finaux. publication/started est emise avant la
tentative de COMMIT, publication/ok uniquement apres sa
confirmation.

L6-05-P02-M02 : consommation des preuves persistantes de
disparition qualifiee produites par P02-M01 (absence_history cote
local, absence_evidence cote Amazon), dans la meme transaction que
l'actualisation :
- les emplacements dont la disparition est qualifiee et coherente
  avec l'inventaire actuellement publie transitent vers ABSENT ;
  l'historique (contenus, localisations, premieres/dernieres
  observations, evenements) est integralement preserve ;
- chaque preuve est traitee une seule fois (absence_processing),
  y compris quand plusieurs generations d'inventaire precedent
  l'actualisation ; une preuve invalide ou incoherente avec
  l'inventaire publie refuse la publication ;
- les arbitrages persistants sont crees par identite de contenu
  (MD5 + taille), jamais par fichier ; une decision memorisee n'est
  reutilisee que si la situation est inchangee, sinon elle est
  declaree obsolete ; seuls les contenus concernes sont touches.
Regle fondamentale : H_apres = H_avant UNION L UNION A, identite
MD5 normalise + taille. Aucune inference d'absence hors preuve
qualifiee, aucune modification de desired_state, aucun COMMIT
intermediaire. Aucune restauration automatique : une decision de
restauration n'est qu'une intention ; aucune demande de suppression
n'est une autorisation d'execution physique.
Publication incertaine post-COMMIT : ENGINE_RESULT_UNKNOWN,
published=null. Aucun retry, aucune restauration automatique.
"""

import json
import os
import sqlite3
import sys
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync.download_manager import execution_lock
from amazon_sync.heritage_store import HeritageStore
from amazon_sync import heritage_absence
from amazon_sync.local_inventory import fingerprint
from amazon_sync.physical_inventory import PhysicalInventoryAdapter


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CONFIG = ROOT / "config/local_scope.json"

VERSION = 1
OPERATION = "HERITAGE_REFRESH"
STDOUT_LIMIT_BYTES = 4096
STDERR_LIMIT_BYTES = 65536
MAX_SOURCE_AGE_SECONDS = 86400

BUSY = "ENGINE_BUSY"
PRECONDITION = "ENGINE_PRECONDITION_FAILED"
DISK = "LOCAL_DISK_UNAVAILABLE"
STALE = "HERITAGE_SOURCE_STALE"
SOURCE_INCONSISTENT = "HERITAGE_SOURCE_INCONSISTENT"
BACKUP_FAILED = "HERITAGE_BACKUP_FAILED"
HERITAGE_INCONSISTENT = "HERITAGE_INCONSISTENT"
UNKNOWN = "ENGINE_RESULT_UNKNOWN"

LOCK_BUSY_MESSAGE = "Un autre gestionnaire est actif"
DISK_MESSAGES = frozenset({
    "Expected disk is not mounted",
    "Mounted disk changed during scan",
    "Invalid directory or nested mount in inventory",
    "Non-regular media or nested mount",
})

REPORT_FIELDS = (
    "version", "operation", "status", "outcome",
    "qualified", "published", "qualified_for_absence",
    "refresh_id", "local_scan_id", "local_finished_at",
    "amazon_publication_id", "amazon_published_at",
    "finished_at", "backup_verified",
    "contents_before", "contents_after", "contents_added",
    "locations_before", "locations_after", "locations_added",
    "events_added", "error_code",
)

LOCAL_ASSET_COLUMNS = (
    "path", "relative_path", "filename", "kind", "extension",
    "size", "mtime_ns", "ctime_ns", "device", "inode",
    "md5", "capture_date", "indexed_at",
)

DELETION_REQUEST_COLUMNS = (
    "request_id", "content_id", "status", "requested_at",
    "requested_by", "reason", "approved_at", "approved_by",
    "approval_reason", "plan_digest", "retention_until",
)

REFRESH_HISTORY_COLUMNS = (
    "refresh_id", "local_scan_id", "amazon_publication_id",
    "finished_at", "stats_json",
)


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
    if isinstance(exc, FileNotFoundError):
        return DISK
    if isinstance(exc, RuntimeError) and str(exc) in DISK_MESSAGES:
        return DISK
    return UNKNOWN


def parse_timestamp(value):
    if not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if timestamp.utcoffset() is None:
        return None
    return timestamp


def fresh_timestamp(value):
    """Horodatage a fuseau, age dans [0, 86400] secondes."""
    timestamp = parse_timestamp(value)
    if timestamp is None:
        return False
    age = (datetime.now(timezone.utc) - timestamp).total_seconds()
    return 0 <= age <= MAX_SOURCE_AGE_SECONDS


def _check_schema(db, required, code):
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    for table, columns in required.items():
        require(
            table in tables,
            code,
            "Incompatible source schema",
        )
        present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        require(
            set(columns) <= present,
            code,
            "Incompatible source schema",
        )


def _open_source(stack, data, name):
    path = data / name
    require(path.exists(), PRECONDITION, "Source database missing")
    try:
        db = stack.enter_context(closing(sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True,
        )))
    except sqlite3.Error:
        raise ConsoleFailure(PRECONDITION, "Source database unreadable") from None
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    require(
        db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
        SOURCE_INCONSISTENT,
        "Source integrity failure",
    )
    return db


def _qualify_local(stack, data, config_path):
    db = _open_source(stack, data, "local.db")
    _check_schema(db, {
        "assets": LOCAL_ASSET_COLUMNS,
        "scan_history": (
            "scan_id", "started_at", "finished_at", "status",
            "scan_limit", "cleanup_requested", "qualified_for_absence",
            "stats_json", "error_message",
        ),
        "errors": ("path", "error", "updated_at"),
    }, SOURCE_INCONSISTENT)
    count = db.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    require(count > 0, SOURCE_INCONSISTENT, "Empty local inventory")
    require(
        not db.execute("""
            SELECT 1 FROM assets
            WHERE md5 IS NULL OR length(md5) != 32
               OR lower(md5) GLOB '*[^0-9a-f]*'
               OR typeof(size) != 'integer' OR size < 0
        """).fetchone(),
        SOURCE_INCONSISTENT,
        "Invalid stored MD5 or size",
    )
    require(
        not db.execute("SELECT 1 FROM errors LIMIT 1").fetchone(),
        SOURCE_INCONSISTENT,
        "Errors table not empty",
    )
    scan = db.execute("""
        SELECT scan_id, status, finished_at, scan_limit,
               qualified_for_absence, stats_json
        FROM scan_history ORDER BY scan_id DESC LIMIT 1
    """).fetchone()
    require(
        scan is not None
        and scan[1] == "COMPLETE"
        and scan[3] is None
        and scan[4] == 0,
        SOURCE_INCONSISTENT,
        "Complete unlimited local scan required",
    )
    require(
        fresh_timestamp(scan[2]),
        STALE,
        "Local scan timestamp invalid or stale",
    )
    try:
        stats = json.loads(scan[5]) if scan[5] else {}
    except ValueError:
        raise ConsoleFailure(
            SOURCE_INCONSISTENT, "Unreadable scan statistics"
        ) from None
    require(
        stats.get("processed") == count
        and stats.get("unseen_assets") == 0
        and stats.get("errors") == 0
        and stats.get("cache_errors") == 0,
        SOURCE_INCONSISTENT,
        "Local scan carries errors or unseen assets",
    )

    require(Path(config_path).exists(), PRECONDITION, "Scope configuration missing")
    try:
        adapter = PhysicalInventoryAdapter(config_path)
    except ValueError:
        raise ConsoleFailure(
            PRECONDITION, "Invalid scope configuration"
        ) from None
    adapter.check_mount()

    rows = []
    pairs = set()
    for path, size, mtime, ctime, device, inode, md5, filename, captured in db.execute("""
        SELECT path, size, mtime_ns, ctime_ns, device, inode,
               md5, filename, capture_date
        FROM assets ORDER BY path
    """):
        candidate = Path(path)
        require(
            candidate.is_relative_to(adapter.root)
            and any(candidate.is_relative_to(d) for d in adapter.directories),
            SOURCE_INCONSISTENT,
            "Asset outside configured scope",
        )
        try:
            info = candidate.stat()
        except OSError:
            raise ConsoleFailure(
                DISK, "Local asset unreadable"
            ) from None
        require(
            fingerprint(info) == (size, mtime, ctime, device, inode)
            and device == adapter.device,
            SOURCE_INCONSISTENT,
            "Physical fingerprint changed since scan",
        )
        rows.append((md5.lower(), size, path, filename, captured))
        pairs.add((md5.lower(), size))
    try:
        absence = heritage_absence.load_local_evidence(db)
    except ValueError as exc:
        raise ConsoleFailure(
            SOURCE_INCONSISTENT, "Invalid absence evidence"
        ) from None
    return {
        "scan_id": scan[0],
        "finished_at": scan[2],
        "count": count,
        "rows": rows,
        "pairs": pairs,
        "absence": absence,
        "identities": {
            (md5, size, path) for md5, size, path, _, _ in rows
        },
    }


def _qualify_remote(stack, data):
    db = _open_source(stack, data, "amazon.db")
    _check_schema(db, {
        "assets": (
            "amazon_id", "filename", "md5", "size", "capture_date",
        ),
        "publication_history": (
            "publication_id", "kind", "published_at",
            "previous_count", "new_count",
        ),
    }, SOURCE_INCONSISTENT)
    count = db.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    require(count > 0, SOURCE_INCONSISTENT, "Empty remote inventory")
    require(
        not db.execute("""
            SELECT 1 FROM assets
            WHERE amazon_id IS NULL OR amazon_id = ''
               OR md5 IS NULL OR length(md5) != 32
               OR lower(md5) GLOB '*[^0-9a-f]*'
               OR typeof(size) != 'integer' OR size < 0
        """).fetchone(),
        SOURCE_INCONSISTENT,
        "Invalid stored identity",
    )
    # B04 : l'ancre de qualification est la derniere collecte
    # exhaustive FULL ; les publications subsequentes (par exemple
    # les actualisations INCREMENTAL des televersements) doivent
    # Continuer la chaine de comptage et aboutir au comptage
    # courant, mais ne rafraichissent jamais la fraicheur globale
    # de l'inventaire distant.
    publications = db.execute("""
        SELECT publication_id, kind, published_at,
               previous_count, new_count
        FROM publication_history ORDER BY publication_id
    """).fetchall()
    require(
        publications,
        SOURCE_INCONSISTENT,
        "Published remote inventory required",
    )
    anchor = None
    for index, publication in enumerate(publications):
        if publication[1] == "FULL":
            anchor = index
    require(
        anchor is not None,
        SOURCE_INCONSISTENT,
        "Full remote collection required",
    )
    publication = publications[anchor]
    attendu = publication[4]
    for suivant in publications[anchor + 1:]:
        require(
            suivant[3] == attendu,
            SOURCE_INCONSISTENT,
            "Remote publication chain broken",
        )
        attendu = suivant[4]
    require(
        attendu == count,
        SOURCE_INCONSISTENT,
        "Remote publication count mismatch",
    )
    require(
        fresh_timestamp(publication[2]),
        STALE,
        "Remote publication timestamp invalid or stale",
    )
    rows = []
    pairs = set()
    for md5, size, amazon_id, filename, captured in db.execute("""
        SELECT md5, size, amazon_id, filename, capture_date
        FROM assets ORDER BY amazon_id
    """):
        rows.append((md5.lower(), size, amazon_id, filename, captured))
        pairs.add((md5.lower(), size))
    try:
        absence = heritage_absence.load_remote_evidence(db)
    except ValueError as exc:
        raise ConsoleFailure(
            SOURCE_INCONSISTENT, "Invalid absence evidence"
        ) from None
    return {
        "publication_id": publication[0],
        "published_at": publication[2],
        "count": count,
        "rows": rows,
        "pairs": pairs,
        "absence": absence,
        "identities": {
            (md5, size, amazon_id)
            for md5, size, amazon_id, _, _ in rows
        },
    }


def _qualify_heritage(data):
    path = data / "heritage.db"
    require(path.exists(), PRECONDITION, "Heritage database missing")
    try:
        with closing(sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True,
        )) as db:
            db.execute("PRAGMA query_only=ON")
            require(
                db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                PRECONDITION,
                "Heritage integrity failure",
            )
            require(
                db.execute("PRAGMA user_version").fetchone()[0]
                in HeritageStore.SUPPORTED_SCHEMA_VERSIONS,
                PRECONDITION,
                "Unsupported heritage schema version",
            )
            _check_schema(db, {
                "contents": ("content_id", "md5", "size", "desired_state"),
                "locations": ("location_id", "content_id", "backend", "locator"),
                "events": ("event_id", "content_id", "event_type"),
                "deletion_requests": ("request_id", "content_id", "status"),
            }, PRECONDITION)
            require(
                db.execute("SELECT COUNT(*) FROM contents").fetchone()[0] > 0,
                PRECONDITION,
                "Heritage database empty",
            )
            require(
                not db.execute("PRAGMA foreign_key_check").fetchone(),
                PRECONDITION,
                "Heritage referential integrity failure",
            )
    except sqlite3.Error:
        raise ConsoleFailure(
            PRECONDITION, "Heritage database unreadable"
        ) from None


def _backup(data, stamp):
    """Sauvegarde coherence via l'API Backup, verifiee, unique."""
    source_path = data / "heritage.db"
    destination = data / "backups" / f"heritage-before-refresh-{stamp}.db"
    try:
        destination.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(
            source_path.as_uri() + "?mode=ro", uri=True,
        )) as source:
            with closing(sqlite3.connect(destination)) as target:
                source.backup(target)
                require(
                    target.execute("PRAGMA quick_check").fetchall() == [("ok",)],
                    BACKUP_FAILED,
                    "Backup integrity failure",
                )
                require(
                    not target.execute("PRAGMA foreign_key_check").fetchone(),
                    BACKUP_FAILED,
                    "Backup referential failure",
                )
        os.chmod(destination, 0o600)
    except ConsoleFailure:
        raise
    except (sqlite3.Error, OSError):
        raise ConsoleFailure(
            BACKUP_FAILED, "Heritage backup failure"
        ) from None


def _deletion_columns(db):
    present = {
        row[1] for row in db.execute("PRAGMA table_info(deletion_requests)")
    }
    return [
        column for column in DELETION_REQUEST_COLUMNS if column in present
    ]


def _snapshot(store):
    """Photographie logique faisant autorite, dans la transaction."""
    db = store.db
    deletion_columns = _deletion_columns(db)
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    return {
        "contents": db.execute(
            "SELECT content_id, md5, size, desired_state, first_seen, "
            "reference_filename, capture_date FROM contents"
        ).fetchall(),
        "locations": db.execute(
            "SELECT location_id, content_id, backend, locator, "
            "observed_state, first_seen, last_seen FROM locations"
        ).fetchall(),
        "events": db.execute(
            "SELECT event_id, content_id, event_type, occurred_at, "
            "details_json FROM events ORDER BY event_id"
        ).fetchall(),
        "max_event_id": db.execute(
            "SELECT COALESCE(MAX(event_id), 0) FROM events"
        ).fetchone()[0],
        "deletion_requests": db.execute(
            "SELECT {} FROM deletion_requests ORDER BY request_id".format(
                ", ".join(deletion_columns)
            )
        ).fetchall(),
        "refresh_history": db.execute(
            "SELECT {} FROM refresh_history ORDER BY refresh_id".format(
                ", ".join(REFRESH_HISTORY_COLUMNS)
            )
        ).fetchall(),
        "absence_processing": db.execute(
            "SELECT {} FROM absence_processing ORDER BY processing_id".format(
                ", ".join(heritage_absence.PROCESSING_COLUMNS)
            )
        ).fetchall() if "absence_processing" in tables else [],
        "arbitrations": db.execute(
            "SELECT {} FROM arbitrations ORDER BY arbitration_id".format(
                ", ".join(heritage_absence.ARBITRATION_COLUMNS)
            )
        ).fetchall() if "arbitrations" in tables else [],
    }


def _final_checks(store, snap, local, remote, before, after, transitioned):
    """Controles de conservation avant COMMIT effectif."""
    db = store.db
    require(
        not db.execute("PRAGMA foreign_key_check").fetchone(),
        HERITAGE_INCONSISTENT,
        "Foreign key violation before commit",
    )
    # Les sources doivent toujours satisfaire la politique de fraicheur.
    require(
        fresh_timestamp(local["finished_at"])
        and fresh_timestamp(remote["published_at"]),
        STALE,
        "Source freshness policy failed before commit",
    )
    expected = {
        (md5, size, backend, locator)
        for backend, rows in (("LOCAL", local["rows"]), ("AMAZON", remote["rows"]))
        for md5, size, locator, _, _ in rows
    }
    content_sizes = {}
    for (content_id, md5, size, state,
         first_seen, filename, captured) in snap["contents"]:
        row = db.execute(
            "SELECT md5, size, desired_state, first_seen, "
            "reference_filename, capture_date FROM contents "
            "WHERE content_id=?",
            (content_id,),
        ).fetchone()
        require(
            row is not None,
            HERITAGE_INCONSISTENT,
            "Historical content lost",
        )
        require(
            tuple(row[:3]) == (md5, size, state)
            and row[3] == first_seen,
            HERITAGE_INCONSISTENT,
            "Historical content altered",
        )
        require(
            (filename is None or row[4] == filename)
            and (captured is None or row[5] == captured),
            HERITAGE_INCONSISTENT,
            "Historical metadata altered",
        )
        content_sizes[content_id] = (md5, size)
    for (location_id, content_id, backend, locator,
         state, first_seen, last_seen) in snap["locations"]:
        row = db.execute(
            "SELECT content_id, backend, locator, observed_state, "
            "first_seen, last_seen FROM locations WHERE location_id=?",
            (location_id,),
        ).fetchone()
        require(
            row is not None,
            HERITAGE_INCONSISTENT,
            "Historical location lost",
        )
        require(
            tuple(row[:3]) == (content_id, backend, locator)
            and row[4] == first_seen,
            HERITAGE_INCONSISTENT,
            "Historical location altered",
        )
        md5, size = content_sizes[content_id]
        if (md5, size, backend, locator) in expected:
            require(
                row[3] == "PRESENT",
                HERITAGE_INCONSISTENT,
                "Positive observation not recorded as PRESENT",
            )
        elif (content_id, backend, locator) in transitioned:
            # Disparition qualifiee : seule la transition vers ABSENT
            # est autorisee ; premieres et dernieres observations
            # preservees.
            require(
                row[3] == "ABSENT",
                HERITAGE_INCONSISTENT,
                "Qualified absence transition invalid",
            )
            require(
                row[5] == last_seen,
                HERITAGE_INCONSISTENT,
                "Qualified absence altered observation dates",
            )
        else:
            # Non observee positivement : etat historique conserve,
            # aucune nouvelle transition, last_seen non actualise.
            require(
                row[3] == state and row[5] == last_seen,
                HERITAGE_INCONSISTENT,
                "Unobserved historical location altered",
            )
    # Conservation exacte des evenements historiques et de leurs donnees.
    require(
        {tuple(row) for row in snap["events"]} <= {
            tuple(row) for row in db.execute(
                "SELECT event_id, content_id, event_type, occurred_at, "
                "details_json FROM events"
            )
        },
        HERITAGE_INCONSISTENT,
        "Historical events altered",
    )
    # Demandes de suppression : conservation integrale. Seule
    # transition autorisee : l'annulation transactionnelle et auditee
    # (CANCELLED) d'une demande liee a une decision REQUEST_DELETION
    # devenue obsolete pendant le traitement ; les demandes
    # independantes restent strictement identiques, aucune insertion
    # ni suppression n'est autorisee.
    deletion_columns = _deletion_columns(db)
    current_requests = {
        row[0]: tuple(row) for row in db.execute(
            "SELECT {} FROM deletion_requests ORDER BY request_id".format(
                ", ".join(deletion_columns)
            )
        ).fetchall()
    }
    status_index = (
        deletion_columns.index("status")
        if "status" in deletion_columns else -1
    )
    reason_index = (
        deletion_columns.index("reason")
        if "reason" in deletion_columns else -1
    )
    requested_by_index = (
        deletion_columns.index("requested_by")
        if "requested_by" in deletion_columns else -1
    )
    content_index = (
        deletion_columns.index("content_id")
        if "content_id" in deletion_columns else -1
    )
    # Arbitrages de suppression devenus obsoletes pendant le
    # traitement : seule une decision REQUEST_DELETION memorisee
    # peut porter une demande liee.
    obsoleted = {}
    for row in snap["arbitrations"]:
        if row[5] not in ("PENDING", "DECIDED"):
            continue
        if row[6] != "REQUEST_DELETION":
            continue
        current = db.execute(
            "SELECT status FROM arbitrations"
            " WHERE arbitration_id=?",
            (row[0],),
        ).fetchone()
        if current is not None and current[0] == "OBSOLETE":
            obsoleted[row[0]] = row[1]
    cancellable = set()
    if (
        status_index >= 0
        and reason_index >= 0
        and requested_by_index >= 0
        and content_index >= 0
    ):
        for row in snap["deletion_requests"]:
            if (
                row[status_index] != "PENDING_REVIEW"
                or row[requested_by_index]
                != heritage_absence.DELETION_REQUEST_BY
            ):
                continue
            try:
                parsed = json.loads(row[reason_index])
            except (TypeError, ValueError):
                continue
            if not isinstance(parsed, dict):
                continue
            linked = parsed.get("arbitration_id")
            if (
                type(linked) is int
                and obsoleted.get(linked) == row[content_index]
            ):
                cancellable.add(row[0])
    require(
        len(current_requests) == len(snap["deletion_requests"]),
        HERITAGE_INCONSISTENT,
        "Deletion decisions altered",
    )
    for row in snap["deletion_requests"]:
        current = current_requests.get(row[0])
        require(
            current is not None,
            HERITAGE_INCONSISTENT,
            "Deletion decisions altered",
        )
        if current == tuple(row):
            continue
        require(
            row[0] in cancellable
            and current[status_index] == "CANCELLED"
            and current[:status_index] == tuple(row)[:status_index]
            and current[status_index + 1:]
            == tuple(row)[status_index + 1:],
            HERITAGE_INCONSISTENT,
            "Deletion decisions altered",
        )
    # Historique des actualisations : lignes anterieures conservees,
    # une seule nouvelle preuve par publication reussie.
    current_history = {
        tuple(row) for row in db.execute(
            "SELECT {} FROM refresh_history ORDER BY refresh_id".format(
                ", ".join(REFRESH_HISTORY_COLUMNS)
            )
        )
    }
    require(
        len(current_history) == len(snap["refresh_history"]) + 1
        and {tuple(row) for row in snap["refresh_history"]} <= current_history,
        HERITAGE_INCONSISTENT,
        "Refresh history inconsistent",
    )
    # Traceabilite des preuves : aucune ligne de traitement anterieure
    # n'est modifiee ni supprimee (table additive en accumulation).
    current_processing = {
        tuple(row)
        for row in db.execute(
            "SELECT {} FROM absence_processing".format(
                ", ".join(heritage_absence.PROCESSING_COLUMNS)
            )
        )
    }
    require(
        {tuple(row) for row in snap["absence_processing"]}
        <= current_processing,
        HERITAGE_INCONSISTENT,
        "Absence processing history altered",
    )
    # Arbitrages anterieurs : conservation integrale, seule une
    # transition explicite vers OBSOLETE est autorisee.
    current_arbitrations = {
        row[0]: tuple(row)
        for row in db.execute(
            "SELECT {} FROM arbitrations".format(
                ", ".join(heritage_absence.ARBITRATION_COLUMNS)
            )
        )
    }
    for row in snap["arbitrations"]:
        current = current_arbitrations.get(row[0])
        require(
            current is not None,
            HERITAGE_INCONSISTENT,
            "Historical arbitration lost",
        )
        require(
            current[:5] == tuple(row[:5])
            and current[6:] == tuple(row[6:]),
            HERITAGE_INCONSISTENT,
            "Historical arbitration altered",
        )
        if current[5] != row[5]:
            require(
                row[5] in ("PENDING", "DECIDED")
                and current[5] == "OBSOLETE",
                HERITAGE_INCONSISTENT,
                "Arbitration transition unauthorized",
            )
    final_pairs = {
        tuple(row)
        for row in db.execute("SELECT md5, size FROM contents")
    }
    for pair in local["pairs"] | remote["pairs"]:
        require(
            pair in final_pairs,
            HERITAGE_INCONSISTENT,
            "Source content absent from final heritage",
        )
    present_locations = {
        tuple(row)
        for row in db.execute("""
            SELECT c.md5, c.size, l.backend, l.locator
            FROM locations l JOIN contents c ON c.content_id = l.content_id
            WHERE l.observed_state='PRESENT'
        """)
    }
    require(
        expected <= present_locations,
        HERITAGE_INCONSISTENT,
        "Expected location missing from final heritage",
    )
    require(
        after["contents"] >= before["contents"]
        and after["locations"] >= before["locations"]
        and after["events"] >= before["events"],
        HERITAGE_INCONSISTENT,
        "Final counters inconsistent",
    )


def _observe(store, backend, rows):
    for md5, size, locator, filename, captured in rows:
        store.observe(md5, size, backend, locator, filename, captured)


def _significance(store, snap, before, after):
    """Changement patrimonial significatif au sens D35."""
    if after["contents"] > before["contents"]:
        return True
    if after["locations"] > before["locations"]:
        return True
    # Nouveaux evenements identifies par l'identifiant maximal
    # historique, pas par le compteur (identifiants non contigus).
    significant_types = {
        row[0]
        for row in store.db.execute(
            "SELECT event_type FROM events WHERE event_id > ?",
            (snap["max_event_id"],),
        )
    }
    if significant_types & {
        "CONTENT_DISCOVERED",
        "LOCATION_DISCOVERED",
        "DELETED_CONTENT_REAPPEARED",
        "LOCATION_ABSENT",
        "ARBITRATION_OPENED",
        "ARBITRATION_OBSOLETE",
        "ARBITRATION_DECIDED",
    }:
        return True
    for (content_id, md5, size, state,
         first_seen, filename, captured) in snap["contents"]:
        row = store.db.execute(
            "SELECT reference_filename, capture_date FROM contents WHERE content_id=?",
            (content_id,),
        ).fetchone()
        if row and (
            (filename is None and row[0] is not None)
            or (captured is None and row[1] is not None)
        ):
            return True
    return False


def _publish(data, local, remote, emit):
    heritage_path = data / "heritage.db"
    # Migration additive V1 -> V2 integree a la transaction globale :
    # toute erreur avant COMMIT laisse le schema V1 intact.
    store = HeritageStore(heritage_path, migrate=False)
    try:
        store.db.execute("BEGIN IMMEDIATE")
        try:
            if store.db.execute(
                "PRAGMA user_version"
            ).fetchone()[0] < 2:
                store.migrate_refresh_history()
            # Tables additives des disparitions/arbitrages, dans la
            # transaction globale : un arret avant COMMIT ne laisse
            # aucune trace partielle.
            heritage_absence.ensure_schema(store.db)
            before = store.stats()
            snap = _snapshot(store)
            emit("observation", "started")
            _observe(store, "LOCAL", local["rows"])
            _observe(store, "AMAZON", remote["rows"])
            absence_result = heritage_absence.process_absences(
                store,
                local["absence"],
                remote["absence"],
                local["identities"],
                remote["identities"],
                observations={
                    "LOCAL": local["finished_at"],
                    "AMAZON": remote["published_at"],
                },
            )
            after = store.stats()
            significant = _significance(store, snap, before, after)
            finished_at = datetime.now(timezone.utc).isoformat()
            refresh_id = store.record_refresh(
                local["scan_id"],
                remote["publication_id"],
                finished_at,
                {
                    "outcome": "PUBLISHED" if significant else "NO_CHANGE",
                    "contents_before": before["contents"],
                    "contents_after": after["contents"],
                    "contents_added": after["contents"] - before["contents"],
                    "locations_before": before["locations"],
                    "locations_after": after["locations"],
                    "locations_added": after["locations"] - before["locations"],
                    "events_added": after["events"] - before["events"],
                    "local_finished_at": local["finished_at"],
                    "amazon_published_at": remote["published_at"],
                    "absences": absence_result["outcomes"],
                    "arbitrations": absence_result["arbitrations"],
                },
            )
            _final_checks(
                store, snap, local, remote, before, after,
                absence_result["transitioned"],
            )
        except BaseException as exc:
            if store.db.in_transaction:
                store.db.rollback()
            if isinstance(exc, ConsoleFailure):
                raise
            if isinstance(exc, ValueError):
                raise ConsoleFailure(
                    SOURCE_INCONSISTENT, "Observation refused"
                ) from None
            raise ConsoleFailure(
                HERITAGE_INCONSISTENT, "Publication interrupted"
            ) from None
        emit("observation", "ok",
             local_observed=local["count"], amazon_observed=remote["count"])
        emit("publication", "started")
        try:
            store.commit()
        except BaseException:
            if store.db.in_transaction:
                store.db.rollback()
                raise ConsoleFailure(
                    HERITAGE_INCONSISTENT, "Commit rejected"
                ) from None
            raise ConsoleFailure(
                UNKNOWN, "Commit outcome uncertain"
            ) from None
        emit("publication", "ok",
             refresh_id=refresh_id,
             contents_added=after["contents"] - before["contents"],
             locations_added=after["locations"] - before["locations"],
             events_added=after["events"] - before["events"],
             published=True)
    finally:
        store.close()

    outcome = "PUBLISHED" if significant else "NO_CHANGE"
    return {
        "version": VERSION,
        "operation": OPERATION,
        "status": "OK",
        "outcome": outcome,
        "qualified": True,
        "published": True,
        "qualified_for_absence": False,
        "refresh_id": refresh_id,
        "local_scan_id": local["scan_id"],
        "local_finished_at": local["finished_at"],
        "amazon_publication_id": remote["publication_id"],
        "amazon_published_at": remote["published_at"],
        "finished_at": finished_at,
        "backup_verified": True,
        "contents_before": before["contents"],
        "contents_after": after["contents"],
        "contents_added": after["contents"] - before["contents"],
        "locations_before": before["locations"],
        "locations_after": after["locations"],
        "locations_added": after["locations"] - before["locations"],
        "events_added": after["events"] - before["events"],
        "error_code": None,
    }


def refresh(data, config_path, emit):
    """Orchestration complete ; leve ConsoleFailure ou erreur moteur."""
    os.umask(0o077)
    data = Path(data).resolve()
    with ExitStack() as stack:
        for name in ("inventory.lock", "local.lock", "heritage.lock"):
            stack.enter_context(execution_lock(data / name))

        emit("qualification", "started")
        # Snapshots SQLite des deux sources conserves ouverts jusqu'a
        # la fin de la publication, sous les verrous moteur.
        local = _qualify_local(stack, data, config_path)
        remote = _qualify_remote(stack, data)
        _qualify_heritage(data)
        emit("qualification", "ok",
             local_assets=local["count"], amazon_assets=remote["count"])

        emit("backup", "started")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        _backup(data, stamp)
        emit("backup", "ok", verified=True)

        return _publish(data, local, remote, emit)


class _Sink:

    """Recolte et jette stdout/stderr : aucun log brut relais."""

    def write(self, data):
        return len(data)

    def flush(self):
        return None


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
        "qualified": False,
        "published": None if code == UNKNOWN else False,
        "qualified_for_absence": False,
        "refresh_id": None,
        "local_scan_id": None,
        "local_finished_at": None,
        "amazon_publication_id": None,
        "amazon_published_at": None,
        "finished_at": None,
        "backup_verified": None,
        "contents_before": None,
        "contents_after": None,
        "contents_added": None,
        "locations_before": None,
        "locations_after": None,
        "locations_added": None,
        "events_added": None,
        "error_code": code,
    }
    report.update({key: value for key, value in known.items() if key in report})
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
        # Arguments inattendus (dont --help) : aucune actualisation.
        _write_report(_failure_report(PRECONDITION))
        return 1

    try:
        with redirect_stdout(_Sink()), redirect_stderr(_Sink()):
            report = refresh(DATA, CONFIG, progress.emit)
    except Exception as exc:
        progress.fail_open_phase()
        _write_report(_failure_report(error_code(exc)))
        return 1

    return 0 if _write_report(report)["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
