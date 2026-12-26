"""Console structuree UPLOAD_SYNC.

CLI sans argument : execution exclusive des actions UPLOAD d'un
plan de synchronisation immuable et qualifie, publie sous
data/sync-plans/<plan_id>/ (L6-07-M01). Aucun autre traitement :
les actions DOWNLOAD, REVIEW, ACCEPTED_GAP et
ACCEPTED_DISAPPEARANCE ne sont jamais executees. Aucune
actualisation des inventaires ni du patrimoine ni du plan, aucune
publication implicite, aucun rejeu automatique.

Contrat terminal (version 1) :

- stdin : une demande JSON stricte et boornee (<= 64 Kio), champs
  exacts {plan_id, plan_digest, mode, confirmed_count,
  confirmed_bytes, confirm} plus, en mode "unit", l'objet
  content {md5, size}, plus, en option, l'objet
  inventaire_qualifie {publication_id, cycle_id} (F3). mode dans
  {"unit", "batch"} ; plan_id au
  format d'identifiant de plan ; plan_digest SHA-256 64 caracteres
  hexadecimaux minuscules ; md5 32 caracteres hexadecimaux
  minuscules ; tailles et compteurs entiers ; confirm doit valoir
  true. Aucun chemin source, nom distant ou destination fournie
  par le client n'est accepte : le moteur determine lui-meme les
  lignes autorisees a partir du plan et resout les chemins via les
  localisations qualifiees.
- stdout : un unique document JSON strict (<= 4 Kio) avec les champs
  exacts : version (entier 1), operation ("UPLOAD_SYNC"), status
  ("OK" ou "FAIL"), plan_id, plan_digest, mode, selected_count,
  uploaded_count, already_present_count, refused_count,
  failed_count, uncertain_count, unprocessed_count,
  transferred_bytes, finished_at (ISO 8601|null), error_code
  (chaine|null). Code retour 0 pour OK, 1 pour FAIL. status OK
  uniquement si refused, failed, uncertain et unprocessed valent
  tous zero : un resultat partiellement reussi n'est jamais un
  succes complet. selected_count = uploaded_count +
  already_present_count + refused_count + failed_count +
  uncertain_count + unprocessed_count en tout etat.
- stderr : progression JSONL boornee (<= 64 Kio), phases
  qualification / upload / summary, etats started / ok / failed,
  puis evenements "progress" pendant le transfert (processed,
  total, uploaded, already_present, refused, failed,
  transferred_bytes, debit et ETA lorsque calculables), cadences
  par le gate existant et reserves aux evenements de phase. Jamais
  de chemins absolus, d'URL signees, de secrets ni d'exceptions
  brutes.

Liste fermee d'erreurs : ENGINE_BUSY,
ENGINE_PRECONDITION_FAILED, LOCAL_DISK_UNAVAILABLE,
UPLOAD_SYNC_REQUEST_INVALID,
UPLOAD_SYNC_CONFIRMATION_REQUIRED, UPLOAD_SYNC_PLAN_REFUSED,
PLAN_SOURCE_STALE, PLAN_SOURCE_INCONSISTENT,
PLAN_HERITAGE_INCONSISTENT, UPLOAD_SYNC_SUSPENDED,
UPLOAD_SYNC_INCOMPLETE, ENGINE_RESULT_UNKNOWN.

Qualification : sous les verrous moteur, le pointeur courant, le
manifeste et le CSV du plan sont verifies (identites, digests,
fraicheur, champs types) ; les fonctions de qualification de
PLAN_SYNC sont reutilisees (generations locale, Amazon et
patrimoniale, empreinte metier incluant arbitrages et protections,
journaux d'uploads en lecture seule) ; les generations du plan
doivent correspondre aux generations sourcees qualifiees et
l'empreinte metier recalculee doit correspondre au manifeste. Le
perimetre confirme de la demande est conforme au plan : mode
"batch" exige la totalite des lignes UPLOAD de taille strictement
positive ; mode "unit" exige une identite de contenu du plan.
Toute divergence est un refus (UPLOAD_SYNC_PLAN_REFUSED). Le
resultat metier attendu est egalement recalcule en memoire a
partir des sources qualifiees et compare au plan publie.

Les ecritures dans data/uploads.db modifient l'empreinte metier
PLAN_SYNC. L'empreinte est calculee une seule fois pendant la
qualification, sous les verrous et avant toute premiere ecriture :
les ecritures du lot en cours ne l'invalident jamais ; elles
rendent en revanche tout plan antereur non reutilisable a la
demande suivante (recalcul normal de la qualification). Les regles
PLAN_SYNC ne sont ni modifiees ni affaiblies.

Flux : verrous inventory.lock, local.lock, heritage.lock puis
upload.lock, dans cet ordre unique et global (pas de
download.lock). Perimetre photographique configure (Photos
totales du montage attendu). Le stockage est qualifie avant tout
appel Amazon (montage attendu, identite physique du disque,
repertoires et montages imbriques controles) ; aucun acces en
ecriture au perimetre photographique n'est requis.

Integrite locale : chaque contenu est controle (montage,
perimetre, type de fichier, chemin via les localisations
qualifiees, taille et MD5) avant son envoi ; les octets
effectivement transmis sont relus et re-verifies par MD5 et taille
par le client d'upload avant tout POST. Un fichier modifie entre
qualification et lecture ne provoque jamais l'envoi d'un autre
contenu (etat FAILED, sans POST). Aucun original local n'est
modifie, deplace ou supprime.

Controle distant : la recherche native MD5 n'etant pas qualifiee,
la deduplication repose sur l'inventaire distant complet
temporaire existant (une collecte au maximum par execution
normale, jamais par fichier), avec controle de l'identite du
compte, de la pagination, des objets precedemment connus et des
divergences ; une collecte insuffisante suspend le lot. Un
contenu juge deja present est revifie par get_node (identite,
MD5, taille) et jamais re-envoye. Les controles de propagation
existants sont reutilises apres chaque televersement effectif.
qualified_for_absence n'est jamais modifie ni utilise comme
autorisation de suppression.

Reutilisation F3 : si la demande porte inventaire_qualifie,
l'inventaire Amazon complet qualifie publie par REMOTE_REFRESH
(reference du cycle global) est reutilise a la place de la
collecte temporaire ; aucun appel Amazon de collecte
supplementaire dans le parcours nominal. Les presences Amazon
effectivement verifiees apres televersement sont publiees en une
actualisation INCREMENTAL de amazon.db (identite MD5 + taille,
identifiant Amazon, trace durable et reference au cycle) ;
aucune preuve d'absence n'est produite, la derniere collecte
exhaustive FULL et sa fraicheur globale sont preservees, un run
suspendu ne publie jamais et un upload incertain n'est jamais
compte comme presence etablie. L'execution autonome historique
sans ce champ est strictement inchangee.

Collisions et journal : renommage distant deterministe
(stem_md5.ext) en cas de collision, jamais d'ecrasement, nom
effectivement utilise trace (colon additive remote_name de
uploads.db, migration additive compatible). Checkpoint durable
avant POST, verification distante (get_node : identite, MD5,
taille) apres POST ; toute creation distante potentielle non
confirmee declenche l'etat incertain UNCERTAIN, jamais rejouee
automatiquement, meme apres interruption.

Incidents : seuls les echecs isoles autorises permettent la
poursuite du lot : format ou taille non pris en charge = refus
individuel trace (refused) ; contenu local modifié ou absent =
echec individuel trace (failed). Toute incoherence des
metadonnees ou de l'integrite, incident d'authentification,
d'identite du compte, de session, de collecte distante, de
stockage ou technique non qualifie = suspension du lot (contenus
restants non traites), bilan des contenus deja realises conserve.
Un resultat incomplet, incertain ou suspendu n'est jamais un
succes. Aucun rejeu automatique.

transferred_bytes : octets effectivement televerses et verifies
par le moteur, jamais les octets des contenus deja presents.

Tracabilite : journal prive data/upload-sync.log (JSONL,
append-only, permissions 0600 ; un journal existant non regular,
symbolique ou insuffisamment protege est refuse) avec une entree
par execution et une entree par contenu traite. Tout echec de
tracabilite mene a une suspension prudente avec conservation du
bilan des resultats etablis. Aucune nouvelle base de donnees ni
infrastructure de jobs ; la seule collecte distante est temporaire
et supprimee.
"""

import csv
import hashlib
import io
import json
import os
import re
import stat
import sqlite3
import sys
import tempfile
import time

from contextlib import (
    ExitStack, closing, redirect_stderr, redirect_stdout,
)
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync import upload_flow
from amazon_sync.account_identity import load_anchor
from amazon_sync.browser_upload import (
    MAX_UPLOAD_BYTES,
    SUPPORTED_UPLOAD_EXTENSIONS,
    BrowserUploadClient,
)
from amazon_sync.download_flow import check_mount
from amazon_sync.download_manager import execution_lock
from amazon_sync.exceptions import (
    AuthenticationError,
    IntegrityError,
    ProtocolError,
    TransientError,
)
from amazon_sync.inventory_history import record_publication
from amazon_sync.inventory_manager import InventoryManager
from amazon_sync.inventory_qualification import (
    fingerprint, read_identity,
)
from amazon_sync.physical_inventory import PhysicalInventoryAdapter
from amazon_sync.plan_generator import (
    ACTIONS,
    CSV_DELIMITER,
    PLAN_COLUMNS,
    business_fingerprint,
    build_plan,
    plan_digest,
    render_csv,
)
from amazon_sync.upload_manager import UploadManager
from amazon_sync.upload_store import UploadStore
from download_sync_console import (
    DIGEST_RE,
    MANIFEST_FIELDS,
    MANIFEST_LIMIT_BYTES,
    MD5_RE,
    PLAN_CSV_LIMIT_BYTES,
    PLAN_ID_RE,
    POINTER_FIELDS,
    POINTER_LIMIT_BYTES,
    REQUEST_FIELDS,
    STDIN_LIMIT_BYTES,
    STDOUT_LIMIT_BYTES,
    _SyncProgress,
    _check_depth,
    _check_scope,
    _load_scope,
    _strict_object,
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
OPERATION = "UPLOAD_SYNC"

# Ordre global des verrous : extension de l'ordre existant, le
# verrou d'upload en dernier. Une seule acquisition, aucun
# interblocage ; pas de download.lock (telechargement hors perimetre).
ENGINE_LOCKS = (
    "inventory.lock", "local.lock", "heritage.lock", "upload.lock",
)

BUSY = "ENGINE_BUSY"
PRECONDITION = "ENGINE_PRECONDITION_FAILED"
DISK = "LOCAL_DISK_UNAVAILABLE"
REQUEST_INVALID = "UPLOAD_SYNC_REQUEST_INVALID"
CONFIRMATION_REQUIRED = "UPLOAD_SYNC_CONFIRMATION_REQUIRED"
PLAN_REFUSED = "UPLOAD_SYNC_PLAN_REFUSED"
STALE = "PLAN_SOURCE_STALE"
SOURCE_INCONSISTENT = "PLAN_SOURCE_INCONSISTENT"
HERITAGE_INCONSISTENT = "PLAN_HERITAGE_INCONSISTENT"
SUSPENDED = "UPLOAD_SYNC_SUSPENDED"
INCOMPLETE = "UPLOAD_SYNC_INCOMPLETE"
UNKNOWN = "ENGINE_RESULT_UNKNOWN"

# Remapping des codes generiques vers la liste fermee UPLOAD_SYNC.
CODE_REMAP = {
    "HERITAGE_SOURCE_STALE": STALE,
    "HERITAGE_SOURCE_INCONSISTENT": SOURCE_INCONSISTENT,
}

REPORT_FIELDS = (
    "version", "operation", "status", "plan_id", "plan_digest",
    "mode", "selected_count", "uploaded_count",
    "already_present_count", "refused_count", "failed_count",
    "uncertain_count", "unprocessed_count", "transferred_bytes",
    "finished_at", "error_code",
)

LOG_NAME = "upload-sync.log"

# Pause existante entre deux televersements effectifs (historique
# upload_photos.py), conservee pour l'usage raisonnable du service.
UPLOAD_PAUSE_SECONDS = 2

# Identifiant de cycle global (F3) : reference durable de la
# reutilisation de l'inventaire qualifie du cycle courant.
CYCLE_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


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
    """Suspension du lot : incident qualifie, arret prudent."""

    def __init__(self, reason, detail=None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _now():
    return datetime.now(timezone.utc).isoformat()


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
    """Schema ferme de la demande ; aucun chemin ni nom acceptee."""
    mode = request.get("mode")
    allowed = set(REQUEST_FIELDS)
    if mode == "unit":
        allowed = allowed | {"content"}
    if "inventaire_qualifie" in request:
        allowed = allowed | {"inventaire_qualifie"}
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
    if "inventaire_qualifie" in request:
        # F3 : reference stricte de l'inventaire Amazon complet
        # qualifie du cycle courant ; aucun autre contenu.
        qualifie = request["inventaire_qualifie"]
        require(
            type(qualifie) is dict
            and set(qualifie) == {"publication_id", "cycle_id"},
            REQUEST_INVALID,
            "Request qualified inventory invalid",
        )
        require(
            type(qualifie["publication_id"]) is int
            and qualifie["publication_id"] >= 1,
            REQUEST_INVALID,
            "Request qualified publication id invalid",
        )
        cycle_id = qualifie["cycle_id"]
        require(
            type(cycle_id) is str
            and CYCLE_ID_RE.fullmatch(cycle_id) is not None,
            REQUEST_INVALID,
            "Request cycle id invalid",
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

    Retourne (manifeste, lignes UPLOAD de taille strictement
    positive). Toute anomalie est un refus, jamais une
    reconstruction.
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
    uploads = []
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
        if action == "UPLOAD" and int(size) > 0:
            # Une ligne UPLOAD ne porte jamais d'identifiant
            # distant : classification sans contenu Amazon ni
            # journal confirme.
            require(
                not amazon_id,
                PLAN_REFUSED,
                "Plan CSV upload identity invalid",
            )
            uploads.append({
                "md5": md5,
                "size": int(size),
                "filename": filename,
                "capture_date": capture_date,
            })
    require(
        manifest["row_count"] == len(rows) - 1,
        PLAN_REFUSED,
        "Manifest row count inconsistent",
    )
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
        require(
            manifest["volumes_octets"][action] >= volume,
            PLAN_REFUSED,
            "Manifest volumes inconsistent",
        )
    return manifest, uploads


def _select(uploads, request):
    """Perimetre confirme conforme au plan, ou refus."""
    if request["mode"] == "batch":
        require(
            request["confirmed_count"] == len(uploads)
            and request["confirmed_bytes"]
            == sum(row["size"] for row in uploads),
            PLAN_REFUSED,
            "Confirmed scope inconsistent with plan",
        )
        return list(uploads)
    content = request["content"]
    require(
        request["confirmed_count"] == 1
        and request["confirmed_bytes"] == content["size"],
        PLAN_REFUSED,
        "Confirmed scope inconsistent with plan",
    )
    matches = [
        row for row in uploads
        if row["md5"] == content["md5"]
        and row["size"] == content["size"]
    ]
    require(
        len(matches) == 1,
        PLAN_REFUSED,
        "Confirmed content not in plan",
    )
    return matches


def _resolve_sources(selected, observations, photos):
    """Chemins sources via les localisations qualifiees ; refus des
    formats et tailles non pris en charge. Retourne
    (pending, refusals) ; pending porte le chemin resolu."""
    pending = []
    refusals = []
    for row in selected:
        identity = (row["md5"], row["size"])
        local = observations["local"].get(identity)
        require(
            local is not None
            and local["filename"] == row["filename"]
            and Path(local["path"]).is_relative_to(photos),
            PLAN_REFUSED,
            "Plan source identity inconsistent",
        )
        path = Path(local["path"])
        if path.suffix.lower() not in SUPPORTED_UPLOAD_EXTENSIONS:
            refusals.append((row, path, "unsupported_format"))
        elif row["size"] > MAX_UPLOAD_BYTES:
            refusals.append((row, path, "unsupported_size"))
        else:
            pending.append((row, path))
    return pending, refusals


def _check_storage(config_path, scope):
    """Stockage conforme avant tout appel Amazon (montage attendu,
    identite physique du disque, repertoires et montages imbriques
    controles). L'upload n'ecrit jamais dans le perimetre
    photographique : aucune sonde d'ecriture n'est requise."""
    mount = scope["root"]
    photos = scope["photos"]
    try:
        check_mount(mount, photos)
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


def _append_log(data, entries):
    """Journal prive JSONL append-only ; OSError propage a l'appelant.

    Un journal existant non regular, lie par un lien symbolique ou
    insuffisamment protege (permissions autres que 0600) est refuse
    par OSError."""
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


def _known_remote_ids(data):
    """Identifiants Amazon deja publies, en lecture seule."""
    path = Path(data) / "amazon.db"
    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True
    )) as db:
        return {
            row[0] for row in db.execute(
                "SELECT amazon_id FROM assets"
            )
        }


def _maps_inventaire_qualifie(remote_qualifie):
    """Maps de deduplication depuis l'inventaire Amazon complet
    qualifie publie par REMOTE_REFRESH (F3) : meme structure que
    la collecte temporaire, sans aucun appel Amazon."""
    ids = set()
    remote = {}
    remote_names = set()
    remote_by_id = {}
    for md5, size, amazon_id, filename, _capture in (
        remote_qualifie["rows"]
    ):
        ids.add(amazon_id)
        remote[(md5, size)] = amazon_id
        if filename:
            remote_names.add(filename.casefold())
        remote_by_id[amazon_id] = (md5, size)
    return ids, remote, remote_names, remote_by_id


def _publier_presences_verifiees(data, request, verifies, debut):
    """F3 : publie les presences distantes verifiees apres
    televersement en actualisation INCREMENTAL de amazon.db.

    Aucune preuve d'absence n'est produite
    (qualified_for_absence reste 0), la derniere collecte
    exhaustive FULL et sa fraicheur globale sont preservees ;
    chaque ligne est inseree avec les colonnes reelles du noeud
    distant verifie (identifiant Amazon, nom, MD5, taille, type,
    dates) et le JSON complet du noeud dans raw_json, de maniere
    conforme au contrat d'inspection des snapshots. Les controles
    par noeud (identifiant, proprietaire unique, identite MD5 +
    taille + nom) suspendent la publication en cas d'incoherence,
    comme le comptage. La trace de verification durable (operation,
    cycle global, publication reutilisee) est conservee dans le
    rapport de publication."""
    qualifie = request["inventaire_qualifie"]
    cycle_id = qualifie["cycle_id"]
    owners = set()
    lignes = []
    for item in verifies:
        node = item.get("item")
        if not isinstance(node, dict):
            raise _Suspend("publication")
        require(
            node.get("id") == item["amazon_id"],
            SUSPENDED,
            "Verified node identity inconsistent",
        )
        owner = node.get("ownerId")
        require(
            isinstance(owner, str) and bool(owner),
            SUSPENDED,
            "Verified node owner missing",
        )
        owners.add(owner)
        try:
            normalized = InventoryManager.normalize(node)
        except ProtocolError as exc:
            raise _Suspend("publication") from exc
        require(
            normalized[0] == item["amazon_id"]
            and normalized[2] == item["md5"]
            and normalized[3] == item["size"]
            and (normalized[1] or "").casefold()
            == item["filename"].casefold(),
            SUSPENDED,
            "Verified node metadata inconsistent",
        )
        lignes.append(normalized)
    require(
        len(owners) == 1, SUSPENDED,
        "Verified nodes from multiple owners",
    )
    path = Path(data) / "amazon.db"
    require(path.exists(), SUSPENDED, "Remote inventory unavailable")
    db = sqlite3.connect(
        path.as_uri() + "?mode=rw", uri=True, isolation_level=None,
    )
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        avant = db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]
        db.executemany("""
            INSERT INTO assets (
                amazon_id, filename, md5, size, mime_type,
                created_date, modified_date, capture_date,
                raw_json, indexed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(amazon_id) DO UPDATE SET
                filename = excluded.filename,
                md5 = excluded.md5,
                size = excluded.size,
                mime_type = excluded.mime_type,
                created_date = excluded.created_date,
                modified_date = excluded.modified_date,
                capture_date = excluded.capture_date,
                raw_json = excluded.raw_json,
                indexed_at = excluded.indexed_at
        """, [
            tuple(normalized) for normalized in lignes
        ])
        apres = db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]
        require(
            apres == avant + len(verifies),
            SUSPENDED,
            "Publication count inconsistent",
        )
        record_publication(
            db,
            kind="INCREMENTAL",
            started_at=debut,
            finished_at=_now(),
            previous_count=avant,
            new_count=apres,
            observed_count=len(verifies),
            report={
                "source": OPERATION,
                "cycle_id": cycle_id,
                "reused_publication_id": qualifie["publication_id"],
                "verified_count": len(verifies),
                "published": True,
            },
        )
        db.execute("COMMIT")
    except BaseException:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        db.close()


def local_file_matches(path, md5, size):
    """Vereifie que le fichier local correspond a la qualification.
    F02 : seuls les fichiers regulates sont acceptes ; les liens
    symboliques sont refuses, meme vers un contenu identique."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return False
    if path.stat().st_size != size:
        return False
    with path.open("rb") as f:
        return hashlib.file_digest(f, "md5").hexdigest() == md5


def _suspension_reason(exc):
    """Qualifie un incident inattendu du parcours client."""
    if isinstance(exc, AuthenticationError):
        return "authentication"
    if isinstance(exc, (TransientError, ProtocolError)):
        return "session"
    if isinstance(exc, OSError):
        return "storage"
    return "technical"


def _suspension_detail(exc):
    """Trace de suspension : categorie precise de l'erreur et,
    pour la collecte distante, dernier offset et nombre de
    tentatives ; aucune donnee sensible."""
    if isinstance(exc, AuthenticationError):
        return {"category": "authentication"}
    if isinstance(exc, TransientError):
        detail = {"category": "transient"}
        offset = getattr(exc, "collection_offset", None)
        attempts = getattr(exc, "collection_attempts", None)
        if type(offset) is int:
            detail["last_offset"] = offset
        if type(attempts) is int:
            detail["attempts"] = attempts
        return detail
    return {"category": "protocol"}


def _execute(data, config_path, scope, plan_id, plan_digest_value,
             request, selected, observations, progress,
             remote_qualifie=None):
    """Phase de televersement ; retourne (rapport, suspendu)."""
    photos = scope["photos"]
    reuse_actif = remote_qualifie is not None
    verifies = []
    debut = _now()

    _check_storage(config_path, scope)

    pending, refusals = _resolve_sources(selected, observations, photos)

    uploaded = 0
    already = 0
    refused = 0
    failed = 0
    uncertain = 0
    transferred = 0
    completed = 0
    reason = None
    suspension_detail = None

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
        # Sans tracabilite, aucun televersement n'est autorise.
        raise ConsoleFailure(
            SUSPENDED, "Private log unavailable"
        ) from None

    # Refus individuels traces avant toute session Amazon ; rien
    # n'a encore ete transfere : un echec de tracabilite suspend.
    for row, _, detail in refusals:
        try:
            _append_log(data, [{
                "at": _now(),
                "event": "item",
                "plan_id": plan_id,
                "md5": row["md5"],
                "size": row["size"],
                "amazon_id": None,
                "outcome": "refused",
                "detail": detail,
                "bytes": 0,
                "remote_name": None,
            }])
        except OSError:
            raise ConsoleFailure(
                SUSPENDED, "Private log unavailable"
            ) from None
    refused = len(refusals)

    if pending:
        try:
            anchor = load_anchor(data / "account-identity.json")
        except ProtocolError:
            raise ConsoleFailure(
                PRECONDITION, "Identity anchor unavailable or invalid"
            ) from None

        started = time.monotonic()

        try:
            with BrowserUploadClient(headless=False) as client:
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
                    client.owner = identity[1]

                    if reuse_actif:
                        # F3 : l'inventaire Amazon complet
                        # qualifie publie par REMOTE_REFRESH est
                        # reutilise ; aucune collecte Amazon
                        # supplementaire dans le parcours nominal.
                        ids, remote, remote_names, remote_by_id = (
                            _maps_inventaire_qualifie(remote_qualifie)
                        )
                    else:
                        # Une seule collecte distante par execution
                        # normale ; temporaire et supprimee. La
                        # progression de la collecte distante (F04)
                        # reste distincte de celle des televersements.
                        def remote_inventory_progress(processed, total):
                            progress.report(
                                processed=processed,
                                total=total,
                                phase="remote_inventory",
                            )

                        try:
                            with tempfile.TemporaryDirectory(
                                prefix="upload-sync-", dir=data
                            ) as staging:
                                ids, remote, remote_names, remote_by_id = (
                                    upload_flow.collect_remote(
                                        client, identity,
                                        Path(staging) / "remote.db",
                                        on_progress=(
                                            remote_inventory_progress
                                        ),
                                    )
                                )
                        except (
                            AuthenticationError, TransientError,
                            ProtocolError,
                        ) as exc:
                            raise _Suspend(
                                "remote_inventory",
                                _suspension_detail(exc),
                            ) from exc

                    try:
                        known_ids = _known_remote_ids(data)
                    except Exception as exc:
                        raise _Suspend("technical") from exc
                    if not known_ids <= ids:
                        raise _Suspend("remote_divergence")

                    def lookup(md5, size):
                        # Controles de propagation existants avant
                        # chaque consultation distante.
                        upload_flow.check_propagation(
                            client, client.owner, ids
                        )
                        aid = remote.get((md5, size))
                        if not aid:
                            return None
                        item = client.get_node(aid)
                        # F02 : l'identifiant retourne doit
                        # correspondre exactement a celui demande.
                        if not item or item.get("id") != aid:
                            raise ProtocolError(
                                "Identifiant distant different"
                            )
                        return item

                    with UploadStore(data / "uploads.db") as store:
                        store.recover()

                        # Blocage historique (upload_photos.py) :
                        # aucune nouvelle ecriture tant qu'un
                        # upload anterieur non resolu existe, meme
                        # apres recover() (F03).
                        require(
                            not store.uncertain(),
                            SUSPENDED,
                            "Previous uncertain upload requires review",
                        )

                        manager = UploadManager(
                            client, store, lookup,
                            data / "upload.lock",
                        )

                        for row, path in pending:
                            md5 = row["md5"]
                            size = row["size"]
                            outcome = None
                            detail = None
                            remote_name = None
                            logged_id = None
                            auth_interrupt = False
                            post_verify = None
                            # Verification locale avant tout
                            # enqueue : les octets lus doivent
                            # correspondre a la qualification.
                            if not local_file_matches(path, md5, size):
                                outcome = "failed"
                                detail = "local_file_unavailable"
                            else:
                                try:
                                    store.enqueue(
                                        path,
                                        expected_md5=md5,
                                        expected_size=size,
                                    )
                                except FileNotFoundError:
                                    # Fichier disparu entre
                                    # qualification et lecture :
                                    # echec isole, sans POST.
                                    outcome = "failed"
                                    detail = "local_file_unavailable"
                                except IntegrityError:
                                    # F01 : contenu local divergent
                                    # de l'identite confirmee :
                                    # rien n'est enroule, sans POST.
                                    outcome = "failed"
                                    detail = "local_file_changed"

                            if outcome is None:
                                task = store.db.execute("""
                                    SELECT * FROM uploads
                                    WHERE md5=? AND size=?
                                """, (md5, size)).fetchone()
                                if task is None:
                                    raise _Suspend("queue")

                                if task["status"] in (
                                    "DONE", "ALREADY_PRESENT",
                                ):
                                    # Traite precedemment : revie
                                    # contre l'inventaire courant,
                                    # jamais de re-envoi.
                                    if remote_by_id.get(
                                        task["amazon_id"]
                                    ) == (md5, size):
                                        outcome = "already_present"
                                        detail = "journal_confirmed"
                                        remote_name = task[
                                            "remote_name"
                                        ]
                                        logged_id = task[
                                            "amazon_id"
                                        ]
                                    else:
                                        raise _Suspend(
                                            "remote_divergence"
                                        )
                                else:
                                    require(
                                        task["status"] in (
                                            "PENDING", "PAUSED_AUTH",
                                        ) and task["path"]
                                        == str(path),
                                        SUSPENDED,
                                        "Upload requires review",
                                    )
                                    remote_name, _renamed = (
                                        upload_flow.resolve_remote_name(
                                            path, md5, size,
                                            remote, remote_names,
                                        )
                                    )
                                    # F01 : l'identite confirmee est
                                    # transmise au client via le
                                    # gestionnaire ; les octets
                                    # reellement transmis seront
                                    # compares avant tout POST.
                                    try:
                                        manager.process(
                                            task,
                                            remote_name=remote_name,
                                        )
                                    except AuthenticationError as exc:
                                        # F02 : une ecriture etablie
                                        # doit apparaitre au bilan ;
                                        # une creation potentielle
                                        # non confirmee est comptee
                                        # incertaine avant suspension.
                                        interrupted = store.db.execute(
                                            "SELECT * FROM uploads "
                                            "WHERE id=?",
                                            (task["id"],),
                                        ).fetchone()
                                        if interrupted["status"] in (
                                            "UNCERTAIN",
                                            "VERIFY_REMOTE",
                                        ):
                                            outcome = "uncertain"
                                            detail = interrupted[
                                                "status"
                                            ].lower()
                                            logged_id = (
                                                interrupted["amazon_id"]
                                            )
                                            auth_interrupt = True
                                        else:
                                            raise _Suspend(
                                                "authentication"
                                            ) from exc

                                    if outcome is None:
                                        result = store.db.execute(
                                            "SELECT * FROM uploads "
                                            "WHERE id=?",
                                            (task["id"],),
                                        ).fetchone()
                                        status = result["status"]
                                        aid = result["amazon_id"]
                                        logged_id = aid

                                        if status == "DONE":
                                            outcome = "uploaded"
                                            newly = aid not in ids
                                            ids.add(aid)
                                            remote[(md5, size)] = aid
                                            remote_by_id[aid] = (
                                                md5, size,
                                            )
                                            # F02 : l'ecriture etablie
                                            # est comptabilisee et
                                            # tracee avant les
                                            # verifications
                                            # post-DONE ; une
                                            # suspension ulteree ne
                                            # doit pas masquer le
                                            # bilan.
                                            post_verify = (aid, newly)
                                        elif status == "ALREADY_PRESENT":
                                            outcome = "already_present"
                                            detail = "remote_lookup"
                                        elif status == "FAILED":
                                            outcome = "failed"
                                            detail = "local_file_changed"
                                        elif status in (
                                            "UNCERTAIN",
                                            "REVIEW_REQUIRED",
                                            "VERIFY_REMOTE",
                                        ):
                                            outcome = "uncertain"
                                            detail = status.lower()

                            if outcome is not None:
                                completed += 1
                                if outcome == "uploaded":
                                    uploaded += 1
                                    transferred += size
                                elif outcome == "already_present":
                                    already += 1
                                elif outcome == "failed":
                                    failed += 1
                                elif outcome == "uncertain":
                                    uncertain += 1
                                try:
                                    _append_log(data, [{
                                        "at": _now(),
                                        "event": "item",
                                        "plan_id": plan_id,
                                        "md5": md5,
                                        "size": size,
                                        "amazon_id": logged_id,
                                        "outcome": outcome,
                                        "detail": detail,
                                        "bytes": size if outcome
                                        == "uploaded" else 0,
                                        "remote_name": remote_name,
                                    }])
                                except OSError:
                                    raise _Suspend(
                                        "storage"
                                    ) from None
                            else:
                                # Etat non concluant : suspension
                                # prudente, sans rejeu, compte non
                                # traite (F02).
                                raise _Suspend("upload_state")
                            if outcome == "uncertain":
                                # Creation distante potentielle non
                                # confirmee : suspension prudente,
                                # jamais de rejeu automatique.
                                if auth_interrupt:
                                    raise _Suspend("authentication")
                                raise _Suspend("upload_uncertain")
                            if post_verify is not None:
                                aid, newly = post_verify
                                try:
                                    item = client.get_node(aid)
                                    if item.get("ownerId") \
                                            != identity[1]:
                                        raise _Suspend("identity")
                                    if item.get("name"):
                                        remote_names.add(
                                            item["name"]
                                            .casefold()
                                        )
                                except _Suspend:
                                    raise
                                except (
                                    AuthenticationError,
                                    TransientError,
                                    ProtocolError,
                                ) as exc:
                                    raise _Suspend(
                                        "session"
                                    ) from exc
                                remote_names.add(
                                    remote_name.casefold()
                                )
                                if newly:
                                    # Controles de
                                    # propagation existants
                                    # (D61=A).
                                    try:
                                        upload_flow.check_propagation(
                                            client,
                                            client.owner,
                                            ids,
                                        )
                                    except TransientError as exc:
                                        raise _Suspend(
                                            "propagation"
                                        ) from exc
                                    except ProtocolError as exc:
                                        raise _Suspend(
                                            "remote_divergence"
                                        ) from exc
                                if newly and reuse_actif:
                                    # F3 : presence distante
                                    # effectivement verifiee
                                    # apres televersement ; trace
                                    # durable pour la publication
                                    # INCREMENTAL du cycle ; le noeud
                                    # complet est publie tel que lu.
                                    verifies.append({
                                        "amazon_id": aid,
                                        "md5": md5,
                                        "size": size,
                                        "filename": remote_name,
                                        "item": item,
                                    })
                            if outcome in (
                                "uploaded", "already_present",
                            ):
                                time.sleep(UPLOAD_PAUSE_SECONDS)
                            elapsed = time.monotonic() - started
                            events = {
                                "uploaded": uploaded,
                                "already_present": already,
                                "refused": refused,
                                "failed": failed,
                                "uncertain": uncertain,
                                "transferred_bytes": transferred,
                            }
                            rate = (
                                transferred / elapsed
                                if elapsed > 0 and transferred else None
                            )
                            if rate is not None:
                                # Debit et ETA lorsque calculables.
                                remaining = sum(
                                    row["size"] for row, _ in pending
                                    if (row["md5"], row["size"])
                                    not in remote
                                )
                                events["rate"] = rate
                                events["eta_seconds"] = (
                                    remaining / rate
                                )
                            progress.report(
                                processed=refused + completed,
                                total=len(selected),
                                phase="upload",
                                **events,
                            )
                except _Suspend as exc:
                    reason = exc.reason
                    suspension_detail = exc.detail
        except Exception as exc:
            # Erreurs d'ouverture ou de fermeture du contexte client
            # et incidents inattendus : comptes sans perdre les
            # operations deja realises.
            if reason is None:
                reason = _suspension_reason(exc)

    if reuse_actif and verifies and reason is None:
        # F3 : publication INCREMENTAL des presences distantes
        # verifiees ; jamais depuis un run suspendu, jamais de
        # preuve d'absence, jamais d'upload incertain compte.
        try:
            _publier_presences_verifiees(
                data, request, verifies, debut
            )
        except Exception:
            try:
                _append_log(data, [{
                    "at": _now(),
                    "event": "incremental_publication",
                    "status": "failed",
                    "verified_count": len(verifies),
                }])
            except OSError:
                pass
            if reason is None:
                reason = "incremental_publication"
        else:
            try:
                _append_log(data, [{
                    "at": _now(),
                    "event": "incremental_publication",
                    "status": "ok",
                    "verified_count": len(verifies),
                }])
            except OSError:
                if reason is None:
                    reason = "storage"

    unprocessed = len(pending) - completed
    complete = (
        reason is None
        and refused == 0
        and failed == 0
        and uncertain == 0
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
        "uploaded_count": uploaded,
        "already_present_count": already,
        "refused_count": refused,
        "failed_count": failed,
        "uncertain_count": uncertain,
        "unprocessed_count": unprocessed,
        "transferred_bytes": transferred,
        "finished_at": _now(),
        "error_code": None if complete else (
            SUSPENDED if reason is not None else INCOMPLETE
        ),
    }
    entry = {
        "at": _now(),
        "event": "run_end",
        "plan_id": plan_id,
        "status": report["status"],
        "error_code": report["error_code"],
        "reason": reason,
        "uploaded_count": uploaded,
        "already_present_count": already,
        "refused_count": refused,
        "failed_count": failed,
        "uncertain_count": uncertain,
        "unprocessed_count": unprocessed,
        "transferred_bytes": transferred,
    }
    if suspension_detail is not None:
        entry["detail"] = suspension_detail
    try:
        _append_log(data, [entry])
    except OSError:
        # Echec de tracabilite terminale : suspension prudente,
        # bilan des contenus deja traites conserve.
        if reason is None:
            reason = "storage"
        report["status"] = "FAIL"
        report["error_code"] = SUSPENDED
    return report, reason is not None


def upload_sync(data, config_path, request, progress):
    """Orchestration complete ; leve ConsoleFailure ou erreur moteur."""
    os.umask(0o077)
    data = Path(data).resolve()
    with ExitStack() as stack:
        for name in ENGINE_LOCKS:
            stack.enter_context(execution_lock(data / name))

        # Instantanes qualifiees des sources : fermees avant la
        # phase de transfert, sous les memes verrous moteur, pour
        # que la publication INCREMENTAL F3 des presences verifiees
        # puisse committer dans la meme section verrouillee ;
        # l'exclusivite des verrous est inchangee.
        with ExitStack() as sources:
            progress.emit("qualification", "started")
            pointer = _qualify_pointer(data)
            require(
                pointer["plan_id"] == request["plan_id"]
                and pointer["plan_digest"] == request["plan_digest"],
                PLAN_REFUSED,
                "Plan no longer current",
            )
            manifest, uploads = _qualify_manifest(data, pointer)
            local = _qualify_local(sources, data, config_path)
            remote = _qualify_remote(sources, data)
            qualifie = request.get("inventaire_qualifie")
            if qualifie is not None:
                # F3 : la reutilisation porte sur l'inventaire
                # qualifie du cycle courant ; une publication
                # divergente est un refus, jamais une reconstruction.
                require(
                    qualifie["publication_id"]
                    == remote["publication_id"],
                    PLAN_REFUSED,
                    "Qualified inventory no longer current",
                )
            _check_generation_qualifications(sources, data)
            heritage = _qualify_plan_heritage(
                sources, data, local, remote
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
            observations = _load_observations(
                sources, data, config_path
            )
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
                current_fingerprint
                == manifest["business_fingerprint"],
                PLAN_REFUSED,
                "Business fingerprint mismatch",
            )
            # Recalcul deterministe du resultat metier a partir des
            # sources qualifiees : un plan publie mais altere, meme
            # auto-coherent, est refuse, sans publication.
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
                and dict(expected["volumes"])
                == manifest["volumes_octets"],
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
            selected = _select(uploads, request)
            scope = _load_scope(config_path)
            # Le perimetre reellement utilise doit correspondre au
            # perimetre qualifie, avant toute ouverture de session.
            _check_scope(scope, observations)
            # L'empreinte metier n'est jamais recalculee pendant
            # l'execution : les ecritures du lot en cours n'invalident
            # pas le lot verrouille ; un plan anterieur reste
            # non reutilisable a la demande suivante.
            progress.emit(
                "qualification", "ok", selected_count=len(selected)
            )

        progress.emit("upload", "started")
        report, suspended = _execute(
            data, config_path, scope, manifest["plan_id"],
            manifest["plan_digest"], request, selected,
            observations, progress,
            remote_qualifie=remote if qualifie is not None else None,
        )
        # L'evenement terminal de la phase upload porte les
        # compteurs finaux du rapport, meme apres suspension.
        counters = {
            "selected": report["selected_count"],
            "uploaded": report["uploaded_count"],
            "already_present": report["already_present_count"],
            "refused": report["refused_count"],
            "failed": report["failed_count"],
            "uncertain": report["uncertain_count"],
            "unprocessed": report["unprocessed_count"],
            "transferred_bytes": report["transferred_bytes"],
        }
        if suspended:
            progress.emit("upload", "failed", **counters)
        else:
            progress.emit("upload", "ok", **counters)
        progress.emit(
            "summary", "ok",
            result=report["status"],
            selected=report["selected_count"],
            uploaded=report["uploaded_count"],
            already_present=report["already_present_count"],
            refused=report["refused_count"],
            failed=report["failed_count"],
            uncertain=report["uncertain_count"],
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
        "uploaded_count": None,
        "already_present_count": None,
        "refused_count": None,
        "failed_count": None,
        "uncertain_count": None,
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
            report = upload_sync(DATA, CONFIG, request, progress)
    except Exception as exc:
        progress.fail_open_phase()
        _write_report(_failure_report(error_code(exc)))
        return 1

    return 0 if _write_report(report)["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
