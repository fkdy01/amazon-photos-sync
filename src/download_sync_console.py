"""Console structuree DOWNLOAD_SYNC.

CLI sans argument : execution exclusive des actions DOWNLOAD d'un
plan de synchronisation immuable et qualifie, publie sous
data/sync-plans/<plan_id>/ (L6-06-M01). Aucun autre traitement :
les actions UPLOAD, REVIEW, ACCEPTED_GAP et
ACCEPTED_DISAPPEARANCE ne sont jamais executees. Aucune
actualisation des inventaires ni du patrimoine (D55=A), aucune
publication implicite d'un nouveau plan, aucun rejeu automatique.

Contrat terminal (version 1) :

- stdin : une demande JSON stricte et boornee (<= 64 Kio), champs
  exacts {plan_id, plan_digest, mode, confirmed_count,
  confirmed_bytes, confirm} plus, en mode "unit", l'objet
  content {md5, size}. mode dans {"unit", "batch"} ; plan_id au
  format d'identifiant de plan ; plan_digest SHA-256 64 caracteres
  hexadecimaux minuscules ; md5 32 caracteres hexadecimaux
  minuscules ; tailles et compteurs entiers ; confirm doit valoir
  true. Toute destination, URL Amazon ou liste de transferts fournie
  par le client est refusee : le moteur determine lui-meme les
  lignes autorisees a partir du plan.
- stdout : un unique document JSON strict (<= 4 Kio) avec les champs
  exacts : version (entier 1), operation ("DOWNLOAD_SYNC"), status
  ("OK" ou "FAIL"), plan_id, plan_digest, mode, selected_count,
  downloaded_count, already_present_count, refused_count,
  failed_count, unprocessed_count, transferred_bytes, finished_at
  (ISO 8601|null), error_code (chaine|null). Code retour 0 pour OK,
  1 pour FAIL. status OK uniquement si failed, refused et
  unprocessed valent tous zero : un resultat partiellement reussi
  n'est jamais un succes complet.
- stderr : progression JSONL boornee (<= 64 Kio), phases
  qualification / download / summary, etats started / ok / failed,
  puis evenements "progress" pendant le transfert (processed, total,
  downloaded, already_present, refused, failed,
  transferred_bytes) cadences par un gate et reserves aux evenements
  de phase. Jamais de chemins absolus, d'URL signees, de secrets ni
  d'exceptions brutes.

Liste fermee d'erreurs : ENGINE_BUSY,
ENGINE_PRECONDITION_FAILED, LOCAL_DISK_UNAVAILABLE,
DOWNLOAD_SYNC_REQUEST_INVALID,
DOWNLOAD_SYNC_CONFIRMATION_REQUIRED,
DOWNLOAD_SYNC_PLAN_REFUSED, PLAN_SOURCE_STALE,
PLAN_SOURCE_INCONSISTENT, PLAN_HERITAGE_INCONSISTENT,
DOWNLOAD_SYNC_SUSPENDED, DOWNLOAD_SYNC_INCOMPLETE,
ENGINE_RESULT_UNKNOWN.

Qualification : sous les verrous moteur, le pointeur courant, le
manifeste et le CSV du plan sont verifies (identites, digests,
fraicheur, champs types) ; les fonctions de qualification de
PLAN_SYNC sont reutilisees (generations locale, Amazon et
patrimoniale, empreinte metier incluant arbitrages et protections) ;
les generations du plan doivent correspondre aux generations
sourcees qualifiees et l'empreinte metier recalculee doit correspondre
au manifeste. Le perimetre confirme de la demande est conforme au
plan : mode "batch" exige la totalite des lignes DOWNLOAD de taille
strictement positive ; mode "unit" exige une identite de contenu du
plan. Toute divergence est un refus (DOWNLOAD_SYNC_PLAN_REFUSED).
Le resultat metier attendu est egalement recalcule en memoire a
partir des sources qualifiees (digest du CSV attendu, compteurs
d'actions, volumes, references des sources, coherence de
l'identifiant du plan avec son digest) et compare au plan publie :
un plan publie mais altere, meme auto-coherent, est refuse sans
publication d'un nouveau plan. Les elements variables propres a
une nouvelle generation (horodatage de creation, expiration,
identifiant complet) ne sont jamais compares.

Flux : verrous inventory.lock, local.lock, heritage.lock,
upload.lock puis download.lock, dans cet ordre unique et global
(extension de l'ordre existant, aucune acquisition circulaire).
Le perimetre photographique configure est le seul utilise (dossier
Photos totales du montage attendu). La presence physique des
contenus est verifiee par MD5 + taille avant tout telechargement ;
le cache MD5 de l'inventaire local est reutilise lorsque les
empreintes physiques restent valides. Le telechargement reutilise
le parcours existant : ancrage et controle de l'identite du compte
Amazon, BrowserDownloadClient, controles des metadonnées,
telechargement temporaire, classement chronologique D52,
publication atomique sans ecrasement, verification finale. Le
stockage est qualifie avant tout appel Amazon necessitant un
transfert : montage attendu en lecture-ecriture, identite
physique du disque, repertoires et montages imbriques controles,
perimetre reellement utilise conforme au perimetre qualifie ;
toute non-conformite est refusee par une erreur normalisee.
Aucune photo utilisateur existante n'est ecrasee, deplacee ou
supprimee ; seuls les fichiers temporaires de l'operation sont
supprimes.

Incidents (D54=A) : seuls les echecs isoles autorises permettent
la poursuite du lot : objet Amazon introuvable = echec individuel
trace (failed), nom de fichier invalide = refus individuel trace
(refused). Toute incoherence des metadonnées ou de l'integrite,
incident d'authentification (y compris pendant le telechargement),
incident d'identite du compte, incident de session, de stockage ou
technique non qualifie = suspension du lot (contenus restants non
traites), bilan des contenus deja realises conserve. Un resultat
incomplet, incertain ou suspendu n'est jamais un succes : status
OK uniquement si le lot est entier et sans incident qualifie.
selected_count = downloaded_count + already_present_count +
refused_count + failed_count + unprocessed_count en tout etat.
Aucun rejeu automatique ; un rejeu explicite ne duplique jamais un
contenu deja present.

transferred_bytes : octets effectivement telecharges et verifies
par le moteur (telechargements du lot et publications retournant
already_present apres verification), jamais les octets des
contenus deja presents constates par pre-scan local.

Traçabilite : journal prive data/download-sync.log (JSONL,
append-only, permissions 0600 ; un journal existant non regular,
symbolique ou insuffisamment protege est refuse) avec une entree
par execution, une entree par contenu deja present constatee —
meme lorsqu'aucune session Amazon n'est ouverte — et une entree
par contenu traite. Tout echec de tracabilite mene a une
suspension prudente avec conservation du bilan des resultats
etablis. Aucune nouvelle base de donnees ni aucune infrastructure
de jobs. Aucun inventaire ni patrimoine modifie pendant le
telechargement.
"""

import csv
import io
import json
import os
import re
import stat
import sqlite3
import subprocess
import sys
import tempfile

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync import download_flow
from amazon_sync.account_identity import load_anchor
from amazon_sync.browser_download import BrowserDownloadClient
from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import (
    AuthenticationError,
    IntegrityError,
    NotFoundError,
    ProtocolError,
    TransientError,
)
from amazon_sync.inventory_qualification import (
    fingerprint, read_identity,
)
from amazon_sync.physical_inventory import PhysicalInventoryAdapter
from amazon_sync.plan_generator import (
    ACTIONS,
    CSV_DELIMITER,
    CSV_EXCLUDED,
    PLAN_COLUMNS,
    business_fingerprint,
    build_plan,
    plan_digest,
    render_csv,
)
from amazon_sync.progress import (
    PROGRESS_RESERVE_BYTES,
    ProgressGate,
)
from plan_sync_console import (
    _check_generation_qualifications,
    _journal_uploads,
    _load_observations,
    _qualify_plan_heritage,
)
from refresh_heritage_console import (
    DISK_MESSAGES,
    LOCK_BUSY_MESSAGE,
    ConsoleFailure,
    _Sink,
    _qualify_local,
    _qualify_remote,
    parse_timestamp,
    require,
)


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CONFIG = ROOT / "config/local_scope.json"

VERSION = 1
OPERATION = "DOWNLOAD_SYNC"
STDOUT_LIMIT_BYTES = 4096
STDERR_LIMIT_BYTES = 65536
STDIN_LIMIT_BYTES = 65536
MAX_JSON_DEPTH = 8
MANIFEST_LIMIT_BYTES = 65536
PLAN_CSV_LIMIT_BYTES = 64 * 1024 * 1024
POINTER_LIMIT_BYTES = 4096

# Ordre global des verrous : extension de l'ordre existant des
# consoles et producteurs de journaux, le verrou de telechargement
# en dernier. Une seule acquisition, aucun interblocage.
ENGINE_LOCKS = (
    "inventory.lock", "local.lock", "heritage.lock", "upload.lock",
    "download.lock",
)

BUSY = "ENGINE_BUSY"
PRECONDITION = "ENGINE_PRECONDITION_FAILED"
DISK = "LOCAL_DISK_UNAVAILABLE"
REQUEST_INVALID = "DOWNLOAD_SYNC_REQUEST_INVALID"
CONFIRMATION_REQUIRED = "DOWNLOAD_SYNC_CONFIRMATION_REQUIRED"
PLAN_REFUSED = "DOWNLOAD_SYNC_PLAN_REFUSED"
STALE = "PLAN_SOURCE_STALE"
SOURCE_INCONSISTENT = "PLAN_SOURCE_INCONSISTENT"
HERITAGE_INCONSISTENT = "PLAN_HERITAGE_INCONSISTENT"
SUSPENDED = "DOWNLOAD_SYNC_SUSPENDED"
INCOMPLETE = "DOWNLOAD_SYNC_INCOMPLETE"
UNKNOWN = "ENGINE_RESULT_UNKNOWN"

# Remapping des codes L6-04 vers la liste fermee DOWNLOAD_SYNC.
CODE_REMAP = {
    "HERITAGE_SOURCE_STALE": STALE,
    "HERITAGE_SOURCE_INCONSISTENT": SOURCE_INCONSISTENT,
}

PLAN_ID_RE = re.compile(r"\d{8}T\d{6}\d{6}Z-[a-f0-9]{16}")
DIGEST_RE = re.compile(r"[a-f0-9]{64}")
MD5_RE = re.compile(r"[a-f0-9]{32}")
AMAZON_ID_RE = re.compile(r"[A-Za-z0-9_-]+")

REQUEST_FIELDS = frozenset({
    "plan_id", "plan_digest", "mode",
    "confirmed_count", "confirmed_bytes", "confirm",
})
POINTER_FIELDS = frozenset({"plan_id", "plan_digest", "generated_at"})
MANIFEST_FIELDS = frozenset({
    "contract_version", "plan_id", "generated_at",
    "engine_revision", "local_scan_id", "local_finished_at",
    "amazon_publication_id", "amazon_published_at",
    "heritage_refresh_id", "heritage_finished_at", "qualified",
    "qualified_for_absence", "plan_digest", "row_count",
    "actions", "volumes_octets", "business_fingerprint",
    "expires_at",
})

REPORT_FIELDS = (
    "version", "operation", "status", "plan_id", "plan_digest",
    "mode", "selected_count", "downloaded_count",
    "already_present_count", "refused_count", "failed_count",
    "unprocessed_count", "transferred_bytes", "finished_at",
    "error_code",
)

LOG_NAME = "download-sync.log"


def error_code(exc):
    if isinstance(exc, ConsoleFailure):
        return CODE_REMAP.get(exc.code, exc.code)
    if isinstance(exc, RuntimeError) and str(exc) == LOCK_BUSY_MESSAGE:
        return BUSY
    if isinstance(exc, FileNotFoundError):
        return DISK
    if isinstance(exc, RuntimeError) and str(exc) in DISK_MESSAGES:
        return DISK
    return UNKNOWN


class _Suspend(Exception):
    """Suspension du lot : incident qualifie, arret prudent (D54)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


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
    """Schema ferme de la demande ; aucune destination acceptee."""
    mode = request.get("mode")
    allowed = set(REQUEST_FIELDS)
    if mode == "unit":
        allowed = allowed | {"content"}
    require(
        set(request) == allowed,
        REQUEST_INVALID,
        "Request fields invalid",
    )
    require(
        mode in ("unit", "batch"),
        REQUEST_INVALID,
        "Request mode invalid",
    )
    plan_id = request["plan_id"]
    require(
        type(plan_id) is str
        and PLAN_ID_RE.fullmatch(plan_id) is not None,
        REQUEST_INVALID,
        "Request plan id invalid",
    )
    digest = request["plan_digest"]
    require(
        type(digest) is str
        and DIGEST_RE.fullmatch(digest) is not None,
        REQUEST_INVALID,
        "Request plan digest invalid",
    )
    for field in ("confirmed_count", "confirmed_bytes"):
        value = request[field]
        require(
            type(value) is int and value >= 0,
            REQUEST_INVALID,
            "Request confirmed counters invalid",
        )
    require(
        request["confirm"] is True,
        CONFIRMATION_REQUIRED,
        "Explicit confirmation required",
    )
    if mode == "unit":
        content = request["content"]
        require(
            type(content) is dict
            and set(content) == {"md5", "size"},
            REQUEST_INVALID,
            "Request content identity invalid",
        )
        require(
            type(content["md5"]) is str
            and MD5_RE.fullmatch(content["md5"]) is not None,
            REQUEST_INVALID,
            "Request content md5 invalid",
        )
        require(
            type(content["size"]) is int and content["size"] > 0,
            REQUEST_INVALID,
            "Request content size invalid",
        )
    return request


def _qualify_pointer(data):
    """Pointeur courant strict : identite, digest, horodatage."""
    path = data / "sync-plans" / "current.json"
    try:
        raw = path.read_bytes()
    except OSError:
        raise ConsoleFailure(
            PLAN_REFUSED, "Current plan unavailable"
        ) from None
    require(
        len(raw) <= POINTER_LIMIT_BYTES,
        PLAN_REFUSED,
        "Pointer too large",
    )
    try:
        pointer = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_strict_object
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ConsoleFailure(
            PLAN_REFUSED, "Pointer unreadable"
        ) from None
    require(
        type(pointer) is dict and set(pointer) == POINTER_FIELDS,
        PLAN_REFUSED,
        "Pointer fields invalid",
    )
    require(
        PLAN_ID_RE.fullmatch(pointer["plan_id"]) is not None,
        PLAN_REFUSED,
        "Pointer plan id invalid",
    )
    require(
        DIGEST_RE.fullmatch(pointer["plan_digest"]) is not None,
        PLAN_REFUSED,
        "Pointer plan digest invalid",
    )
    generated = parse_timestamp(pointer["generated_at"])
    require(
        generated is not None
        and generated <= datetime.now(timezone.utc),
        PLAN_REFUSED,
        "Pointer timestamp invalid",
    )
    return pointer


def _qualify_manifest(data, pointer):
    """Manifeste et CSV du plan : digests, structure, comptages.

    Retourne (manifeste, lignes DOWNLOAD de taille strictement
    positive). Toute anomalie est un refus, jamais une reconstruction.
    """
    plan_id = pointer["plan_id"]
    directory = data / "sync-plans" / plan_id
    try:
        raw = (directory / "manifest.json").read_bytes()
    except OSError:
        raise ConsoleFailure(
            PLAN_REFUSED, "Plan manifest unavailable"
        ) from None
    require(
        len(raw) <= MANIFEST_LIMIT_BYTES,
        PLAN_REFUSED,
        "Manifest too large",
    )
    try:
        manifest = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_strict_object
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ConsoleFailure(
            PLAN_REFUSED, "Manifest unreadable"
        ) from None
    require(
        type(manifest) is dict and set(manifest) == MANIFEST_FIELDS,
        PLAN_REFUSED,
        "Manifest fields invalid",
    )
    require(
        type(manifest["contract_version"]) is int
        and manifest["contract_version"] == VERSION,
        PLAN_REFUSED,
        "Manifest contract version invalid",
    )
    require(
        manifest["plan_id"] == plan_id,
        PLAN_REFUSED,
        "Manifest plan id mismatch",
    )
    require(
        manifest["qualified"] is True,
        PLAN_REFUSED,
        "Plan not qualified",
    )
    require(
        manifest["qualified_for_absence"] is False,
        PLAN_REFUSED,
        "Plan qualified for absence unexpectedly",
    )
    require(
        manifest["plan_digest"] == pointer["plan_digest"],
        PLAN_REFUSED,
        "Manifest digest mismatch with pointer",
    )
    now = datetime.now(timezone.utc)
    generated = parse_timestamp(manifest["generated_at"])
    expires = parse_timestamp(manifest["expires_at"])
    require(
        generated is not None and generated <= now,
        PLAN_REFUSED,
        "Manifest generated_at invalid",
    )
    require(
        expires is not None and expires > now,
        PLAN_REFUSED,
        "Plan expired",
    )
    for field in (
        "local_scan_id", "amazon_publication_id",
        "heritage_refresh_id",
    ):
        require(
            type(manifest[field]) is int and manifest[field] >= 1,
            PLAN_REFUSED,
            "Manifest generation identifier invalid",
        )
    require(
        type(manifest["row_count"]) is int
        and manifest["row_count"] >= 0,
        PLAN_REFUSED,
        "Manifest row count invalid",
    )
    for field in ("actions", "volumes_octets"):
        value = manifest[field]
        require(
            type(value) is dict
            and all(
                type(key) is str
                and type(item) is int and item >= 0
                for key, item in value.items()
            ),
            PLAN_REFUSED,
            "Manifest counters invalid",
        )

    try:
        csv_raw = (directory / "plan.csv").read_bytes()
    except OSError:
        raise ConsoleFailure(
            PLAN_REFUSED, "Plan CSV unavailable"
        ) from None
    require(
        len(csv_raw) <= PLAN_CSV_LIMIT_BYTES,
        PLAN_REFUSED,
        "Plan CSV too large",
    )
    require(
        plan_digest(csv_raw) == manifest["plan_digest"],
        PLAN_REFUSED,
        "Plan digest inconsistent",
    )
    try:
        rows = list(csv.reader(
            io.StringIO(csv_raw.decode("utf-8"), newline=""),
            delimiter=CSV_DELIMITER,
        ))
    except (UnicodeDecodeError, csv.Error):
        raise ConsoleFailure(
            PLAN_REFUSED, "Plan CSV unreadable"
        ) from None
    require(
        rows and tuple(rows[0]) == PLAN_COLUMNS,
        PLAN_REFUSED,
        "Plan CSV header invalid",
    )
    identities = set()
    recount = {}
    volumes = {}
    downloads = []
    for row in rows[1:]:
        require(
            len(row) == len(PLAN_COLUMNS),
            PLAN_REFUSED,
            "Plan CSV column count invalid",
        )
        action, md5, size, filename, capture_date, _, amazon_id = row
        require(
            action in ACTIONS,
            PLAN_REFUSED,
            "Plan CSV action not authorized",
        )
        require(
            MD5_RE.fullmatch(md5) is not None,
            PLAN_REFUSED,
            "Plan CSV identity invalid",
        )
        require(
            size.isdigit(),
            PLAN_REFUSED,
            "Plan CSV size invalid",
        )
        identity = (md5, int(size))
        require(
            identity not in identities,
            PLAN_REFUSED,
            "Plan CSV identity duplicated",
        )
        identities.add(identity)
        recount[action] = recount.get(action, 0) + 1
        volumes[action] = volumes.get(action, 0) + int(size)
        if action == "DOWNLOAD" and int(size) > 0:
            require(
                AMAZON_ID_RE.fullmatch(amazon_id or "") is not None,
                PLAN_REFUSED,
                "Plan CSV download identity invalid",
            )
            downloads.append({
                "md5": md5,
                "size": int(size),
                "filename": filename,
                "capture_date": capture_date,
                "amazon_id": amazon_id,
            })
    require(
        manifest["row_count"] == len(rows) - 1,
        PLAN_REFUSED,
        "Manifest row count inconsistent",
    )
    # Les actions exclues du CSV (COMMON, ACCEPTED_GAP,
    # ACCEPTED_DISAPPEARANCE) sont comptabilisees dans le manifeste
    # mais jamais ecrites : seuls les comptages recalcules sont
    # compares.
    require(
        set(recount) <= set(manifest["actions"]),
        PLAN_REFUSED,
        "Manifest actions incomplete",
    )
    for action, count in recount.items():
        require(
            manifest["actions"][action] == count,
            PLAN_REFUSED,
            "Manifest actions inconsistent",
        )
    require(
        set(recount) <= set(manifest["volumes_octets"]),
        PLAN_REFUSED,
        "Manifest volumes incomplete",
    )
    for action, volume in volumes.items():
        # Un volume recalcule doit correspondre ; les actions
        # exclues du CSV ne figurent jamais dans recount.
        require(
            manifest["volumes_octets"][action] >= volume,
            PLAN_REFUSED,
            "Manifest volumes inconsistent",
        )
    return manifest, downloads


def _select(downloads, request):
    """Perimetre confirme conforme au plan, ou refus."""
    if request["mode"] == "batch":
        require(
            request["confirmed_count"] == len(downloads)
            and request["confirmed_bytes"]
            == sum(row["size"] for row in downloads),
            PLAN_REFUSED,
            "Confirmed scope inconsistent with plan",
        )
        return list(downloads)
    content = request["content"]
    require(
        request["confirmed_count"] == 1
        and request["confirmed_bytes"] == content["size"],
        PLAN_REFUSED,
        "Confirmed scope inconsistent with plan",
    )
    matches = [
        row for row in downloads
        if row["md5"] == content["md5"]
        and row["size"] == content["size"]
    ]
    require(
        len(matches) == 1,
        PLAN_REFUSED,
        "Confirmed content not in plan",
    )
    return matches


def _load_scope(config_path):
    try:
        config = json.loads(Path(config_path).read_text())
        root = Path(config["root"])
        extensions = {
            extension.lower()
            for extension in config["photo_extensions"]
        }
    except (OSError, ValueError, KeyError, TypeError):
        raise ConsoleFailure(
            PRECONDITION, "Invalid scope configuration"
        ) from None
    return {
        "root": root,
        "photos": root / "Photos totales",
        "extensions": extensions,
    }


def _check_scope(scope, observations):
    """Le perimetre reellement utilise correspond au perimetre
    qualifie (B3) ; toute divergence est un stockage non conforme."""
    qualified = observations["scope"]
    require(
        Path(qualified["root"]) == scope["root"]
        and scope["photos"]
        == scope["root"] / "Photos totales"
        and scope["photos"].relative_to(scope["root"]).as_posix()
        in qualified["directories"]
        and scope["extensions"] == set(qualified["extensions"]),
        DISK,
        "Storage scope inconsistent with qualified scope",
    )


def _check_storage(config_path, scope):
    """Stockage conforme avant tout appel Amazon necessitant un
    transfert (B3) : montage attendu en lecture-ecriture, identite
    physique du disque, repertoires et montages imbriques controles
    via PhysicalInventoryAdapter. Toute non-conformite est refusee
    par une erreur normalisee."""
    mount = scope["root"]
    photos = scope["photos"]
    try:
        download_flow.check_mount(mount, photos)
    except ProtocolError as exc:
        raise ConsoleFailure(DISK, str(exc)) from None
    try:
        adapter = PhysicalInventoryAdapter(config_path)
    except ValueError:
        raise ConsoleFailure(
            PRECONDITION, "Invalid scope configuration"
        ) from None
    except OSError:
        raise ConsoleFailure(
            DISK, "Storage configuration unreadable"
        ) from None
    try:
        adapter.check_mount()
        adapter.check_directory(photos)
    except RuntimeError as exc:
        raise ConsoleFailure(DISK, str(exc)) from None
    # Sonde d'ecriture : un montage en lecture seule est refuse avant
    # l'ouverture de toute session Amazon. Le fichier de sonde est
    # unique et supprime immediatement.
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".download-sync-", dir=photos
        ):
            pass
    except OSError:
        raise ConsoleFailure(
            DISK, "Photo scope not writable"
        ) from None


class _SyncProgress:

    """Evenements JSONL de phase et de progression, bornes, sur
    stderr. Les evenements de progression sont cadences par le gate
    existant et ne consomment jamais la reserve des evenements de
    phase."""

    def __init__(self, stream=None, gate=None):
        self.stream = sys.stderr if stream is None else stream
        self.gate = ProgressGate() if gate is None else gate
        self.written = 0
        self.open_phase = None

    def emit(self, phase, status, **counters):
        event = {"phase": phase, "status": status, **counters}
        if status == "started":
            self.open_phase = phase
        elif status == "ok":
            self.open_phase = None
        self._write(event, reserved=False)

    def fail_open_phase(self):
        if self.open_phase is not None:
            self._write(
                {"phase": self.open_phase, "status": "failed"},
                reserved=False,
            )
            self.open_phase = None

    def report(self, processed, total, phase="download", **counters):
        """Progression reelle du transfert ; jamais inventee."""
        if not self.gate.allow():
            return
        event = {
            "phase": phase, "status": "progress",
            "processed": processed, "total": total,
            **counters,
        }
        self._write(event, reserved=True)

    def _write(self, event, reserved):
        line = json.dumps(
            event, ensure_ascii=True, sort_keys=True,
            separators=(",", ":"),
        ) + "\n"
        size = len(line.encode("utf-8"))
        limit = STDERR_LIMIT_BYTES - (
            PROGRESS_RESERVE_BYTES if reserved else 0
        )
        if self.written + size > limit:
            return
        try:
            self.stream.write(line)
            self.stream.flush()
        except (OSError, ValueError):
            return
        self.written += size


def _append_log(data, entries):
    """Journal prive JSONL append-only ; OSError propage a l'appelant.

    B4 : un journal existant non regular, lie par un lien
    symbolique ou insuffisamment protege (permissions autres que
    0600) est refuse par OSError."""
    if not entries:
        return
    payload = "".join(
        json.dumps(
            entry, ensure_ascii=True, sort_keys=True,
            separators=(",", ":"),
        ) + "\n"
        for entry in entries
    ).encode("utf-8")
    descriptor = os.open(
        Path(data) / LOG_NAME,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
        0o600,
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(
            info.st_mode
        ) != 0o600:
            raise OSError("Private log not regular or protected")
        view = memoryview(payload)
        while len(view):
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("Zero-byte write on private log")
            view = view[written:]
    finally:
        os.close(descriptor)


def _transfer_item(client, identity, row, mount, photos):
    """Un contenu du plan ; leve _Suspend en cas d'incident qualifie."""
    name = row["filename"]
    amazon_id = row["amazon_id"]
    size = row["size"]
    md5 = row["md5"]

    try:
        download_flow.check_photo_name(name)
    except ProtocolError:
        return {"outcome": "refused", "detail": "invalid_filename"}

    try:
        item = client.get_node(amazon_id)
    except NotFoundError:
        return {"outcome": "failed", "detail": "not_found"}
    except (
        AuthenticationError, TransientError, ProtocolError
    ) as exc:
        raise _Suspend("authentication") from exc

    if not download_flow.check_remote_item(
        item, amazon_id, identity[1], name, size, md5
    ):
        raise _Suspend("metadata")

    mime = (item.get("contentProperties") or {}).get(
        "contentType"
    ) or ""
    if not mime.startswith("image/"):
        raise _Suspend("format")

    try:
        temporary = tempfile.TemporaryDirectory(
            prefix=".amazon-sync-", dir=mount
        )
    except OSError as exc:
        raise _Suspend("storage") from exc

    with temporary:
        source = Path(temporary.name) / name

        try:
            client.download(amazon_id, source, metadata=item)
        except NotFoundError:
            return {"outcome": "failed", "detail": "not_found"}
        except AuthenticationError as exc:
            raise _Suspend("authentication") from exc
        except IntegrityError as exc:
            raise _Suspend("integrity") from exc
        except (ProtocolError, TransientError) as exc:
            raise _Suspend("session") from exc
        except OSError as exc:
            raise _Suspend("storage") from exc

        try:
            month, date_source = download_flow.classify(
                source, row["capture_date"]
            )
        except (
            OSError, ValueError, KeyError, IndexError,
            subprocess.SubprocessError,
        ) as exc:
            raise _Suspend("technical") from exc

        try:
            destination, status = download_flow.publish_photo(
                source, month, size, md5, photos, mount
            )
        except OSError as exc:
            raise _Suspend("storage") from exc
        except ProtocolError as exc:
            raise _Suspend(
                "integrity" if str(exc) == "Final integrity failure"
                else "storage"
            ) from exc

    return {
        "outcome": status,
        "detail": None,
        "month": month,
        "date_source": date_source,
        "destination": str(destination.relative_to(photos)),
    }


def _suspension_reason(exc):
    """Qualifie un incident inattendu du parcours client (B2)."""
    if isinstance(exc, AuthenticationError):
        return "authentication"
    if isinstance(exc, (TransientError, ProtocolError)):
        return "session"
    if isinstance(exc, OSError):
        return "storage"
    return "technical"


def _execute(data, config_path, scope, plan_id, plan_digest_value,
             request, selected, progress):
    """Phase de telechargement ; retourne (rapport, suspendu)."""
    photos = scope["photos"]
    mount = scope["root"]

    # B3 : stockage conforme en lecture-ecriture avant tout appel
    # Amazon necessitant un transfert.
    _check_storage(config_path, scope)

    try:
        cache = download_flow.load_md5_cache(data)
    except (sqlite3.Error, OSError):
        raise ConsoleFailure(
            PRECONDITION, "Local inventory unreadable"
        ) from None

    try:
        contents, _, _ = download_flow.scan_photos(
            mount, photos, scope["extensions"], cache
        )
    except ProtocolError as exc:
        raise ConsoleFailure(DISK, str(exc)) from None

    # Presence physique par MD5 + taille : aucun doublon meme si un
    # telechargement precedant a reussi depuis le dernier inventaire.
    already_present = [
        row for row in selected
        if (row["md5"], row["size"]) in contents
    ]
    pending = [
        row for row in selected
        if (row["md5"], row["size"]) not in contents
    ]

    downloaded = 0
    refused = 0
    failed = 0
    transferred = 0
    completed = 0
    reason = None
    # already_present couvre le pre-scan puis les retours
    # "already_present" de la publication ; jamais double-compte.
    present = len(already_present)

    try:
        _append_log(data, [{
            "at": _now(),
            "event": "run_start",
            "plan_id": plan_id,
            "plan_digest": plan_digest_value,
            "mode": request["mode"],
            "selected_count": len(selected),
            "confirmed_count": request["confirmed_count"],
            "confirmed_bytes": request["confirmed_bytes"],
        }])
    except OSError:
        # Sans tracabilite, aucun transfert n'est autorise.
        raise ConsoleFailure(
            SUSPENDED, "Private log unavailable"
        ) from None

    # B4 : chaque contenu deja present est trace individuellement,
    # meme lorsqu'aucune session Amazon n'est ouverte. Rien n'a
    # encore ete transfere : un echec de tracabilite suspend.
    for row in already_present:
        try:
            _append_log(data, [{
                "at": _now(),
                "event": "item",
                "plan_id": plan_id,
                "md5": row["md5"],
                "size": row["size"],
                "amazon_id": row["amazon_id"],
                "outcome": "already_present",
                "detail": "physically_present",
                "bytes": 0,
                "month": None,
                "date_source": None,
                "destination": None,
            }])
        except OSError:
            raise ConsoleFailure(
                SUSPENDED, "Private log unavailable"
            ) from None

    if pending:
        try:
            anchor = load_anchor(data / "account-identity.json")
        except ProtocolError:
            raise ConsoleFailure(
                PRECONDITION, "Identity anchor unavailable or invalid"
            ) from None

        try:
            with BrowserDownloadClient(headless=False) as client:
                try:
                    try:
                        identity = read_identity(client)
                    except (
                        AuthenticationError, TransientError,
                        ProtocolError,
                    ) as exc:
                        raise _Suspend("authentication") from exc
                    if fingerprint(
                        identity
                    ) != anchor["account_fingerprint"]:
                        raise _Suspend("identity")

                    for row in pending:
                        outcome = _transfer_item(
                            client, identity, row, mount, photos
                        )
                        completed += 1
                        kind = outcome["outcome"]
                        if kind == "downloaded":
                            downloaded += 1
                            transferred += row["size"]
                        elif kind == "already_present":
                            # Publication verifiee apres
                            # telechargement temporaire reel.
                            present += 1
                            transferred += row["size"]
                        elif kind == "refused":
                            refused += 1
                        elif kind == "failed":
                            failed += 1
                        try:
                            _append_log(data, [{
                                "at": _now(),
                                "event": "item",
                                "plan_id": plan_id,
                                "md5": row["md5"],
                                "size": row["size"],
                                "amazon_id": row["amazon_id"],
                                "outcome": kind,
                                "detail": outcome.get("detail"),
                                "bytes": (
                                    row["size"]
                                    if kind in (
                                        "downloaded",
                                        "already_present",
                                    ) else 0
                                ),
                                "month": outcome.get("month"),
                                "date_source": outcome.get(
                                    "date_source"
                                ),
                                "destination": outcome.get(
                                    "destination"
                                ),
                            }])
                        except OSError:
                            raise _Suspend("storage") from None
                        progress.report(
                            processed=len(already_present) + completed,
                            total=len(selected),
                            downloaded=downloaded,
                            already_present=present,
                            refused=refused,
                            failed=failed,
                            transferred_bytes=transferred,
                        )
                except _Suspend as exc:
                    reason = exc.reason
        except Exception as exc:
            # B2 : erreurs d'ouverture ou de fermeture du contexte
            # client, et incidents inattendus : comptes sans
            # perdre les operations deja realises.
            if reason is None:
                reason = _suspension_reason(exc)

    unprocessed = len(pending) - completed
    complete = (
        reason is None
        and failed == 0
        and refused == 0
        and unprocessed == 0
    )
    report = {
        "version": VERSION,
        "operation": OPERATION,
        "status": "OK" if complete else "FAIL",
        "plan_id": plan_id,
        "plan_digest": plan_digest_value,
        "mode": request["mode"],
        "selected_count": len(selected),
        "downloaded_count": downloaded,
        "already_present_count": present,
        "refused_count": refused,
        "failed_count": failed,
        "unprocessed_count": unprocessed,
        "transferred_bytes": transferred,
        "finished_at": _now(),
        "error_code": None if complete else (
            SUSPENDED if reason is not None else INCOMPLETE
        ),
    }
    try:
        _append_log(data, [{
            "at": _now(),
            "event": "run_end",
            "plan_id": plan_id,
            "status": report["status"],
            "error_code": report["error_code"],
            "reason": reason,
            "downloaded_count": downloaded,
            "already_present_count": present,
            "refused_count": refused,
            "failed_count": failed,
            "unprocessed_count": unprocessed,
            "transferred_bytes": transferred,
        }])
    except OSError:
        # B4 : echec de tracabilite terminale : suspension
        # prudente, bilan des contenus deja traites conserve.
        if reason is None:
            reason = "storage"
        report["status"] = "FAIL"
        report["error_code"] = SUSPENDED
    return report, reason is not None


def download_sync(data, config_path, request, progress):
    """Orchestration complete ; leve ConsoleFailure ou erreur moteur."""
    os.umask(0o077)
    data = Path(data).resolve()
    with ExitStack() as stack:
        for name in ENGINE_LOCKS:
            stack.enter_context(execution_lock(data / name))

        progress.emit("qualification", "started")
        pointer = _qualify_pointer(data)
        require(
            pointer["plan_id"] == request["plan_id"]
            and pointer["plan_digest"] == request["plan_digest"],
            PLAN_REFUSED,
            "Plan no longer current",
        )
        manifest, downloads = _qualify_manifest(data, pointer)
        local = _qualify_local(stack, data, config_path)
        remote = _qualify_remote(stack, data)
        _check_generation_qualifications(stack, data)
        heritage = _qualify_plan_heritage(
            stack, data, local, remote
        )
        require(
            manifest["local_scan_id"] == local["scan_id"]
            and manifest["amazon_publication_id"]
            == remote["publication_id"]
            and manifest["heritage_refresh_id"]
            == heritage["refresh_id"],
            PLAN_REFUSED,
            "Plan generation mismatch",
        )
        observations = _load_observations(stack, data, config_path)
        current_fingerprint = business_fingerprint(
            observations["protected"],
            observations["locations"],
            _journal_uploads(observations["main_uploads"]),
            _journal_uploads(observations["pilot_uploads"]),
            heritage=observations["heritage"],
            scope=observations["scope"],
            arbitrations=observations["arbitration_entries"],
        )
        require(
            current_fingerprint == manifest["business_fingerprint"],
            PLAN_REFUSED,
            "Business fingerprint mismatch",
        )
        # Recalcul deterministe du resultat metier a partir des
        # sources qualifiees (fonctions communes de PLAN_SYNC) : un
        # plan auto-coherent mais altere est refuse, sans publication
        # ni comparaison des elements variables d'une nouvelle
        # generation (horodatage de creation, identifiant complet).
        expected = build_plan(
            observations["local"],
            observations["remote"],
            observations["history"],
            observations["local_other"],
            observations["remote_other"],
            main_uploads=observations["main_uploads"],
            pilot_uploads=observations["pilot_uploads"],
            is_photo=observations["is_photo"],
            qualified_journals=True,
            arbitrations=observations["arbitrations"],
        )
        expected_digest = plan_digest(
            render_csv(expected["entries"]).encode("utf-8")
        )
        require(
            expected_digest == manifest["plan_digest"],
            PLAN_REFUSED,
            "Plan content inconsistent with qualified sources",
        )
        require(
            dict(expected["counts"]) == manifest["actions"]
            and dict(expected["volumes"]) == manifest["volumes_octets"],
            PLAN_REFUSED,
            "Plan counters inconsistent with qualified sources",
        )
        require(
            manifest["local_finished_at"] == local["finished_at"]
            and manifest["amazon_published_at"]
            == remote["published_at"]
            and manifest["heritage_finished_at"]
            == heritage["finished_at"],
            PLAN_REFUSED,
            "Plan source references inconsistent",
        )
        require(
            manifest["plan_id"].rsplit("-", 1)[-1]
            == expected_digest[:16],
            PLAN_REFUSED,
            "Plan identifier inconsistent with digest",
        )
        selected = _select(downloads, request)
        scope = _load_scope(config_path)
        # B3 : le perimetre reellement utilise doit correspondre au
        # perimetre qualifie, avant toute ouverture de session.
        _check_scope(scope, observations)
        progress.emit(
            "qualification", "ok", selected_count=len(selected)
        )

        progress.emit("download", "started")
        report, suspended = _execute(
            data, config_path, scope, manifest["plan_id"],
            manifest["plan_digest"], request, selected, progress,
        )
        # B2 : l'evenement terminal de la phase download porte les
        # compteurs finaux du rapport, meme apres suspension ou
        # echec partiel.
        counters = {
            "selected": report["selected_count"],
            "downloaded": report["downloaded_count"],
            "already_present": report["already_present_count"],
            "refused": report["refused_count"],
            "failed": report["failed_count"],
            "unprocessed": report["unprocessed_count"],
            "transferred_bytes": report["transferred_bytes"],
        }
        if suspended:
            progress.emit("download", "failed", **counters)
        else:
            progress.emit("download", "ok", **counters)
        progress.emit(
            "summary", "ok",
            result=report["status"],
            selected=report["selected_count"],
            downloaded=report["downloaded_count"],
            already_present=report["already_present_count"],
            refused=report["refused_count"],
            failed=report["failed_count"],
            unprocessed=report["unprocessed_count"],
            transferred_bytes=report["transferred_bytes"],
        )

    return report


def _failure_report(code, known=None):
    known = known or {}
    report = {
        "version": VERSION,
        "operation": OPERATION,
        "status": "FAIL",
        "plan_id": None,
        "plan_digest": None,
        "mode": None,
        "selected_count": None,
        "downloaded_count": None,
        "already_present_count": None,
        "refused_count": None,
        "failed_count": None,
        "unprocessed_count": None,
        "transferred_bytes": None,
        "finished_at": None,
        "error_code": code,
    }
    report.update({
        key: value for key, value in known.items() if key in report
    })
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

    progress = _SyncProgress()

    if argv:
        # Arguments inattendus (dont --help) : aucune execution.
        _write_report(_failure_report(PRECONDITION))
        return 1

    try:
        with redirect_stdout(_Sink()), redirect_stderr(_Sink()):
            request = _validate_request(_read_request(sys.stdin))
            report = download_sync(DATA, CONFIG, request, progress)
    except Exception as exc:
        progress.fail_open_phase()
        _write_report(_failure_report(error_code(exc)))
        return 1

    return 0 if _write_report(report)["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
