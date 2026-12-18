"""Console structuree PLAN_SYNC.

CLI sans argument : generation qualifiee d'un plan de
synchronisation immutable, publie sous data/sync-plans/<plan_id>/
(plan.csv, manifest.json) avec pointeur courant data/sync-plans/
current.json. Aucune action de transfert, aucun appel reseau,
aucune modification des bases sources et de data/sync-plan.csv.

Contrat terminal (version 1) :

- stdout : un unique document JSON strict (<= 4 Kio) avec les champs
  exacts : version (entier 1), operation ("PLAN_SYNC"), status
  ("OK" ou "FAIL"), qualified (booleen), published (booleen, null
  seulement sur FAIL), qualified_for_absence (toujours false),
  plan_id (chaine|null), plan_digest (chaine|null), local_scan_id
  (entier|null), amazon_publication_id (entier|null),
  heritage_refresh_id (entier|null), generated_at (ISO 8601|null),
  expires_at (ISO 8601|null), row_count (entier|null), actions
  (objet action -> entier|null), volumes_octets (objet action ->
  entier|null), error_code (chaine|null). Code retour 0 pour OK,
  1 pour FAIL. actions et volumes_octets comptabilisent COMMON ;
  row_count compte les lignes du CSV sans en-tete ni les actions
  exclues du CSV (COMMON, ACCEPTED_GAP, ACCEPTED_DISAPPEARANCE).
- stderr : progression JSONL bornee (<= 64 Kio), phases
  qualification / generation / publication, etats started / ok /
  failed. qualification ok : local_assets, amazon_assets ;
  generation ok : row_count, actions_total ; publication ok :
  plan_id, published. Jamais de chemins absolus, de noms de photos,
  d'identifiants Amazon, de MD5 individuels ni d'exceptions brutes.

Liste fermee d'erreurs : ENGINE_BUSY,
ENGINE_PRECONDITION_FAILED, LOCAL_DISK_UNAVAILABLE,
PLAN_SOURCE_STALE, PLAN_SOURCE_INCONSISTENT,
PLAN_HERITAGE_INCONSISTENT, PLAN_PUBLICATION_FAILED,
ENGINE_RESULT_UNKNOWN.

Flux : verrous inventory.lock puis local.lock puis heritage.lock
puis upload.lock, dans cet ordre unique et global — le meme que les
producteurs des journaux d'uploads (src/upload_photos.py,
src/prepare_upload_batches.py) — conserves pendant tout le parcours
afin d'eviter double acquisition et interblocage. Qualification
stricte des sources via les controles L6-04 (montage attendu,
empreintes physiques, inventaire local COMPLETE integral et sans
erreur, inventaire Amazon publie et coherent, fraicheur <= 24 h des
deux inventaires), patrimoine V2 avec derniere preuve
refresh_history strictement validee (identifiants entiers positifs,
outcome PUBLISHED/NO_CHANGE, compteurs entiers non négatifs,
coherence arithmetique contents/locations, NO_CHANGE sans ajouts,
dates ISO avec fuseau, aucune publication future, dates sources
egales aux instants des generations qualifiees, fraicheur <= 24 h a
la publication patrimoniale), coherent avec les observations
patrimoniales (integrite referentielle, identites valides et non
ambigues, chaque contenu et chaque localisation positive observee
presente et a l'état PRESENT ; localisations non observees
conservees), journaux
d'uploads principaux et pilotes en lecture seule (journal absent =
optionnel ; journal illisible, incompatible ou a identites
ambigues = refus ; contradictions entre journaux confirmes =
REVIEW_UPLOAD). Snapshots
SQLite en lecture seule conserves ouverts jusqu'a la publication.
qualified_for_absence reste toujours false : aucune absence certain
n'est qualifiee.

Manifest (data/sync-plans/<plan_id>/manifest.json) :
contract_version, plan_id, generated_at, engine_revision,
local_scan_id, local_finished_at, amazon_publication_id,
amazon_published_at, heritage_refresh_id, heritage_finished_at,
qualified=true, qualified_for_absence=false, plan_digest (SHA-256
des octets exacts du CSV), row_count, actions, volumes_octets,
business_fingerprint, expires_at.

Empreinte metier (verification console, sans duplication de la
logique de classification) : payload JSON des collections triees
{"version":3, "protected", "locations", "uploads_main",
"uploads_pilot", "heritage", "scope", "arbitrations"} ou protected
porte
(md5, size, kind) avec kind DELETE_STATE ou DELETION_REQUEST,
locations porte (md5, size, backend, locator, observed_state), les
journaux portent (md5, size, status, amazon_id), heritage porte
(md5, size, reference_filename, capture_date) par identite
patrimoniale et scope porte {"root", "directories", "extensions"}
normalises (extensions en minuscules, listes triees) ; une valeur
absente est null, une chaine vide reste une chaine vide.
arbitrations porte (md5, size, decision) par decision patrimoniale
applicable (RESTORE, ACCEPT_GAP ou ACCEPT_DISAPPEARANCE), independante
des preuves qualifiees.
Serialisation
json.dumps(payload, ensure_ascii=True, sort_keys=True,
separators=(",", ":")) puis SHA-256 des octets UTF-8. Voir
amazon_sync.plan_generator.business_fingerprint.

expires_at = horodatage de la source la plus ancienne
(min(local_finished_at, amazon_published_at)) + 24 heures.

Publication : emplacement temporaire sur le meme systeme de
fichiers, permissions privees (0600/0700), ecriture complete
(boucle d'os.write jusqu'au dernier octet) suivie de fsync, fsync
des reperetoires, renommage atomique du repertoire du plan (jamais
eclase), persistance du repertoire sync-plans nouvellement cree
(fsync du repertoire parent), reverification de la fraicheur des
sources immediatement avant la publication du pointeur courant,
puis os.replace atomique du pointeur current.json. Echec
certain avant renommage : PLAN_PUBLICATION_FAILED, le pointeur
precedent est conserve. Expiration certaine des sources avant le
pointeur : PLAN_SOURCE_STALE, le pointeur precedent est conserve.
Erreur apres renommage : publication potentiellement effectuee mais
non confirmee, ENGINE_RESULT_UNKNOWN. Aucune relance automatique,
aucun nettoyage des plans historiques.
"""

import csv
import io
import json
import os
import sqlite3
import subprocess
import sys
import uuid

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from amazon_sync.download_manager import execution_lock
from amazon_sync.heritage_store import HeritageStore
from amazon_sync.plan_generator import (
    CSV_ACTIONS,
    CSV_EXCLUDED,
    CSV_DELIMITER,
    PLAN_COLUMNS,
    build_plan,
    business_fingerprint,
    identity_key,
    plan_digest,
    render_csv,
)
from refresh_heritage_console import (
    DISK_MESSAGES,
    LOCK_BUSY_MESSAGE,
    ConsoleFailure,
    _check_schema,
    _open_source,
    _Progress,
    _Sink,
    _qualify_local,
    _qualify_remote,
    fresh_timestamp,
    parse_timestamp,
    require,
)


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CONFIG = ROOT / "config/local_scope.json"

VERSION = 1
OPERATION = "PLAN_SYNC"
STDOUT_LIMIT_BYTES = 4096
STDERR_LIMIT_BYTES = 65536
MAX_SOURCE_AGE_SECONDS = 86400
MANIFEST_LIMIT_BYTES = 65536

# Ordre global des verrous, identique a celui des producteurs des
# journaux d'uploads : une seule acquisition, aucun interblocage.
ENGINE_LOCKS = (
    "inventory.lock", "local.lock", "heritage.lock", "upload.lock",
)

BUSY = "ENGINE_BUSY"
PRECONDITION = "ENGINE_PRECONDITION_FAILED"
DISK = "LOCAL_DISK_UNAVAILABLE"
STALE = "PLAN_SOURCE_STALE"
SOURCE_INCONSISTENT = "PLAN_SOURCE_INCONSISTENT"
HERITAGE_INCONSISTENT = "PLAN_HERITAGE_INCONSISTENT"
PUBLICATION_FAILED = "PLAN_PUBLICATION_FAILED"
UNKNOWN = "ENGINE_RESULT_UNKNOWN"

# Remapping des codes L6-04 vers la liste fermee PLAN_SYNC.
CODE_REMAP = {
    "HERITAGE_SOURCE_STALE": STALE,
    "HERITAGE_SOURCE_INCONSISTENT": SOURCE_INCONSISTENT,
}

REPORT_FIELDS = (
    "version", "operation", "status", "qualified", "published",
    "qualified_for_absence", "plan_id", "plan_digest",
    "local_scan_id", "amazon_publication_id",
    "heritage_refresh_id", "generated_at", "expires_at",
    "row_count", "actions", "volumes_octets", "error_code",
)

UPLOAD_COLUMNS = ("md5", "size", "status", "amazon_id")

# Champs obligatoires d'une preuve refresh_history (L6-04) : types
# stricts, les booleens ne sont jamais des entiers.
_REFRESH_COUNTERS = (
    "contents_before", "contents_after", "contents_added",
    "locations_before", "locations_after", "locations_added",
    "events_added",
)
_REFRESH_OUTCOMES = frozenset({"PUBLISHED", "NO_CHANGE"})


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


def _engine_revision():
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ConsoleFailure(
            PRECONDITION, "Engine revision unavailable"
        ) from None
    revision = result.stdout.strip()
    require(
        result.returncode == 0 and revision,
        PRECONDITION,
        "Engine revision unavailable",
    )
    return revision


def _read_upload_journal(stack, data, name):
    """Journal optionnel : absent = None ; present = lecture stricte.

    Un journal existant illisible ou incompatible est refuse, jamais
    ignore silencieusement. Aucune ecriture.
    """
    if not (data / name).exists():
        return None
    try:
        db = _open_source(stack, data, name)
        _check_schema(
            db, {"uploads": UPLOAD_COLUMNS}, SOURCE_INCONSISTENT
        )
        require(
            not db.execute("""
                SELECT 1 FROM uploads
                WHERE md5 IS NULL OR length(md5) != 32
                   OR lower(md5) GLOB '*[^0-9a-f]*'
                   OR typeof(size) != 'integer' OR size < 0
                   OR status IS NULL OR status = ''
            """).fetchone(),
            SOURCE_INCONSISTENT,
            "Invalid upload journal identity",
        )
        # Identites ambiguces apres normalisation : refus, jamais
        # d'ecrasement silencieux d'une entree du journal.
        require(
            not db.execute("""
                SELECT 1 FROM uploads
                GROUP BY lower(md5), size HAVING COUNT(*) > 1
            """).fetchone(),
            SOURCE_INCONSISTENT,
            "Ambiguous normalized journal identity",
        )
        journals = {}
        for md5, size, status, amazon_id in db.execute(
            "SELECT md5, size, status, amazon_id FROM uploads"
        ):
            journals[(md5.lower(), size)] = {
                "md5": md5.lower(),
                "size": size,
                "status": status,
                "amazon_id": amazon_id,
            }
    except sqlite3.Error:
        # Journal existant illisible : jamais ignore silencieusement.
        raise ConsoleFailure(
            SOURCE_INCONSISTENT, "Upload journal unreadable"
        ) from None
    return journals


def _validate_refresh_stats(stats):
    """Projection stricte de stats_json ; toute anomalie = preuve
    non probante (None), jamais une valeur inventee."""
    if type(stats) is not dict:
        return None
    result = {}
    for field in _REFRESH_COUNTERS:
        value = stats.get(field)
        if type(value) is not int or value < 0:
            return None
        result[field] = value
    outcome = stats.get("outcome")
    if (
        type(outcome) is not str
        or outcome not in _REFRESH_OUTCOMES
    ):
        return None
    result["outcome"] = outcome
    for field in ("local_finished_at", "amazon_published_at"):
        if type(stats.get(field)) is not str:
            return None
        result[field] = stats[field]
    return result


def _qualify_plan_heritage(stack, data, local, remote):
    """Patrimoine V2 : derniere preuve refresh_history strictement
    validee et observations patrimoniales coherentes avec les
    sources qualifiees."""
    db = _open_source(stack, data, "heritage.db")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    require(
        version in HeritageStore.SUPPORTED_SCHEMA_VERSIONS
        and version >= 2,
        HERITAGE_INCONSISTENT,
        "Heritage V2 schema required",
    )
    _check_schema(db, {
        "contents": (
            "content_id", "md5", "size", "desired_state",
            "reference_filename", "capture_date",
        ),
        "locations": (
            "location_id", "content_id", "backend", "locator",
            "observed_state",
        ),
        "deletion_requests": (
            "request_id", "content_id", "status",
        ),
        "refresh_history": (
            "refresh_id", "local_scan_id",
            "amazon_publication_id", "finished_at", "stats_json",
        ),
    }, HERITAGE_INCONSISTENT)
    require(
        db.execute("SELECT COUNT(*) FROM contents").fetchone()[0] > 0,
        HERITAGE_INCONSISTENT,
        "Heritage database empty",
    )
    # Integrite referentielle du patrimoine sous snapshot.
    try:
        require(
            not db.execute("PRAGMA foreign_key_check").fetchone(),
            HERITAGE_INCONSISTENT,
            "Heritage referential integrity failure",
        )
    except sqlite3.Error:
        raise ConsoleFailure(
            HERITAGE_INCONSISTENT, "Heritage referential check failed"
        ) from None
    # Identites patrimoniales valides et non ambigues une fois
    # normalisees.
    require(
        not db.execute("""
            SELECT 1 FROM contents
            WHERE md5 IS NULL OR length(md5) != 32
               OR lower(md5) GLOB '*[^0-9a-f]*'
               OR typeof(size) != 'integer' OR size < 0
        """).fetchone(),
        HERITAGE_INCONSISTENT,
        "Invalid heritage identity",
    )
    require(
        not db.execute("""
            SELECT 1 FROM contents
            GROUP BY lower(md5), size HAVING COUNT(*) > 1
        """).fetchone(),
        HERITAGE_INCONSISTENT,
        "Ambiguous heritage identity",
    )
    proof = db.execute("""
        SELECT refresh_id, local_scan_id, amazon_publication_id,
               finished_at, stats_json
        FROM refresh_history ORDER BY refresh_id DESC LIMIT 1
    """).fetchone()
    require(
        proof is not None,
        HERITAGE_INCONSISTENT,
        "Valid refresh proof required",
    )
    require(
        all(type(value) is int and value >= 1
            for value in (proof[0], proof[1], proof[2])),
        HERITAGE_INCONSISTENT,
        "Invalid refresh proof identifiers",
    )
    require(
        proof[1] == local["scan_id"]
        and proof[2] == remote["publication_id"],
        HERITAGE_INCONSISTENT,
        "Refresh proof identifiers mismatch",
    )
    finished = parse_timestamp(proof[3])
    require(
        finished is not None,
        HERITAGE_INCONSISTENT,
        "Refresh proof timestamp invalid",
    )
    try:
        stats = _validate_refresh_stats(
            json.loads(proof[4]) if proof[4] else None
        )
    except ValueError:
        raise ConsoleFailure(
            HERITAGE_INCONSISTENT, "Unreadable refresh proof"
        ) from None
    require(
        stats is not None,
        HERITAGE_INCONSISTENT,
        "Incomplete or invalid refresh proof",
    )
    instant_local = parse_timestamp(stats["local_finished_at"])
    instant_published = parse_timestamp(stats["amazon_published_at"])
    require(
        instant_local is not None and instant_published is not None,
        HERITAGE_INCONSISTENT,
        "Refresh proof source timestamps invalid",
    )
    now = datetime.now(timezone.utc)
    require(
        finished <= now
        and instant_local <= now
        and instant_published <= now,
        HERITAGE_INCONSISTENT,
        "Future publication date in refresh proof",
    )
    # Dates sources de la preuve exactement egales aux instants des
    # generations qualifiees.
    require(
        stats["local_finished_at"] == local["finished_at"]
        and stats["amazon_published_at"] == remote["published_at"],
        HERITAGE_INCONSISTENT,
        "Refresh proof source dates mismatch",
    )
    # Fraicheur <= 24 h des sources lors de la publication
    # patrimoniale, sans publication anterieure aux sources.
    limit = finished - timedelta(seconds=MAX_SOURCE_AGE_SECONDS)
    require(
        limit <= instant_local <= finished
        and limit <= instant_published <= finished,
        HERITAGE_INCONSISTENT,
        "Refresh proof source freshness failed",
    )
    # Coherence arithmetique et regle NO_CHANGE. Les compteurs
    # historiques ne sont pas compares aux compteurs courants :
    # separe la preuve de publication des evolutions metier
    # ulterieures.
    require(
        stats["contents_after"]
        == stats["contents_before"] + stats["contents_added"]
        and stats["locations_after"]
        == stats["locations_before"] + stats["locations_added"],
        HERITAGE_INCONSISTENT,
        "Refresh proof counters inconsistent",
    )
    if stats["outcome"] == "NO_CHANGE":
        require(
            stats["contents_added"] == 0
            and stats["locations_added"] == 0
            and stats["events_added"] == 0,
            HERITAGE_INCONSISTENT,
            "NO_CHANGE proof carries additions",
        )
    # Chaque contenu observe localement ou sur Amazon est present
    # au patrimoine, avec une localisation positive observee a
    # l'etat PRESENT. Les localisations historiques non observees
    # sont conservees telles quelles, sans absence certain.
    heritage_pairs = {
        (md5.lower(), size) for md5, size in db.execute(
            "SELECT md5, size FROM contents"
        )
    }
    require(
        local["pairs"] | remote["pairs"] <= heritage_pairs,
        HERITAGE_INCONSISTENT,
        "Heritage inconsistent with observed content",
    )
    expected = {
        (md5, size, "LOCAL", path)
        for md5, size, path, _, _ in local["rows"]
    } | {
        (md5, size, "AMAZON", amazon_id)
        for md5, size, amazon_id, _, _ in remote["rows"]
    }
    present = {
        (md5.lower(), size, backend, locator)
        for md5, size, backend, locator in db.execute("""
            SELECT c.md5, c.size, l.backend, l.locator
            FROM locations l JOIN contents c
                ON c.content_id = l.content_id
            WHERE l.observed_state = 'PRESENT'
        """)
    }
    require(
        expected <= present,
        HERITAGE_INCONSISTENT,
        "Expected positive location missing from heritage",
    )
    return {"refresh_id": proof[0], "finished_at": proof[3]}


def _check_generation_qualifications(stack, data):
    """qualified_for_absence=false des generations sources ; la
    qualification du scan local est deja verifye par
    _qualify_local."""
    db = _open_source(stack, data, "amazon.db")
    _check_schema(
        db,
        {"publication_history": ("qualified_for_absence",)},
        SOURCE_INCONSISTENT,
    )
    row = db.execute("""
        SELECT qualified_for_absence FROM publication_history
        ORDER BY publication_id DESC LIMIT 1
    """).fetchone()
    require(
        row is not None and row[0] == 0,
        SOURCE_INCONSISTENT,
        "Source generation qualification inconsistent",
    )


def _load_observations(stack, data, config_path):
    """Lignes en lecture seule pour le rapprochement, sous verrous."""
    try:
        config = json.loads(Path(config_path).read_text())
    except (OSError, ValueError):
        raise ConsoleFailure(
            PRECONDITION, "Invalid scope configuration"
        ) from None
    mount = Path(config["root"])
    photos = mount / "Photos totales"
    extensions = {
        extension.lower() for extension in config["photo_extensions"]
    }
    require(
        photos.is_dir(),
        DISK,
        "Photo scope directory missing",
    )

    def is_photo(name):
        return Path(name or "").suffix.lower() in extensions

    # Perimetre photographique configure, normalise pour
    # l'empreinte metier.
    scope = {
        "root": str(config["root"]),
        "directories": sorted(config.get("include_directories") or []),
        "extensions": sorted(extensions),
    }

    local_db = _open_source(stack, data, "local.db")
    local_db.row_factory = sqlite3.Row
    local = {}
    local_other = set()
    for row in local_db.execute(
        "SELECT md5, size, path, filename, kind, capture_date "
        "FROM assets ORDER BY path"
    ):
        identity = identity_key(row)
        if (
            row["kind"] == "PHOTO"
            and is_photo(row["filename"])
            and Path(row["path"]).is_relative_to(photos)
        ):
            local.setdefault(identity, row)
        else:
            local_other.add(identity)

    remote_db = _open_source(stack, data, "amazon.db")
    remote_db.row_factory = sqlite3.Row
    remote = {}
    remote_other = set()
    for row in remote_db.execute(
        "SELECT md5, size, amazon_id, filename, mime_type, "
        "capture_date FROM assets ORDER BY amazon_id"
    ):
        identity = identity_key(row)
        if (
            is_photo(row["filename"])
            and not (row["mime_type"] or "")
                .lower().startswith("video/")
        ):
            remote.setdefault(identity, row)
        else:
            remote_other.add(identity)

    heritage_db = _open_source(stack, data, "heritage.db")
    heritage_db.row_factory = sqlite3.Row
    history = {}
    protected = []
    for row in heritage_db.execute("""
        SELECT c.md5, c.size, c.desired_state,
               c.reference_filename, c.capture_date,
               EXISTS (
                   SELECT 1 FROM locations l
                   WHERE l.content_id = c.content_id
                     AND l.backend = 'LOCAL'
               ) AS known_local,
               EXISTS (
                   SELECT 1 FROM locations l
                   WHERE l.content_id = c.content_id
                     AND l.backend = 'AMAZON'
               ) AS known_amazon,
               EXISTS (
                   SELECT 1
                   FROM deletion_requests d
                   WHERE d.content_id = c.content_id
                     AND d.status NOT IN (
                         'REJECTED', 'CANCELLED', 'DONE'
                     )
               ) AS pending_deletion
        FROM contents c
    """):
        md5 = row["md5"].lower()
        identity = (md5, row["size"])
        history[identity] = row
        if row["desired_state"] == "DELETE":
            protected.append((md5, row["size"], "DELETE_STATE"))
        if row["pending_deletion"]:
            protected.append((md5, row["size"], "DELETION_REQUEST"))

    locations = [
        (
            content_md5.lower(), size, backend, locator, observed_state
        )
        for content_md5, size, backend, locator, observed_state
        in heritage_db.execute("""
            SELECT c.md5, c.size, l.backend, l.locator,
                   l.observed_state
            FROM locations l JOIN contents c
                ON c.content_id = l.content_id
        """)
    ]

    # Cotes patrimoniaux incertains : emplacement UNKNOWN sans copie
    # presente. La situation patrimoniale n'est pas qualifiee ; une
    # decision unilaterale conservee n'y est pas appliquee. UNKNOWN
    # n'est jamais assimile a ABSENT.
    uncertain_sides = set()
    observed_states = {}
    for content_md5, size, backend, locator, observed in locations:
        observed_states.setdefault(
            (content_md5, size, backend), set()
        ).add(observed)
    for (content_md5, size, backend), bucket in (
        observed_states.items()
    ):
        if "PRESENT" not in bucket and "UNKNOWN" in bucket:
            uncertain_sides.add((content_md5, size, backend))

    # Arbitrages patrimoniaux decides (L6-05-M01). Une decision
    # n'est applicable que si le cote disparu enregistre concorde
    # avec l'observation courante ; la ligne la plus recente par
    # identite fait foi. Les decisions REQUEST_DELETION ne sont
    # jamais transmises : le circuit de suppression existant
    # (REVIEW_DELETION) reste seul competent.
    arbitrations = {}
    if heritage_db.execute(
        "SELECT 1 FROM sqlite_master"
        " WHERE type='table' AND name='arbitrations'"
    ).fetchone() is not None:
        try:
            arbitration_rows = heritage_db.execute("""
                SELECT c.md5, c.size, a.decision, a.situation
                FROM arbitrations a JOIN contents c
                    ON c.content_id = a.content_id
                WHERE a.status = 'DECIDED'
                  AND a.decision IN (
                      'RESTORE', 'ACCEPT_GAP',
                      'ACCEPT_DISAPPEARANCE'
                  )
                ORDER BY a.arbitration_id
            """).fetchall()
        except sqlite3.Error:
            raise ConsoleFailure(
                HERITAGE_INCONSISTENT,
                "Arbitration table unreadable",
            ) from None
        for row in arbitration_rows:
            identity = (row["md5"].lower(), row["size"])
            in_local = identity in local
            in_remote = identity in remote
            decision = row["decision"]
            situation = row["situation"]
            if decision == "ACCEPT_DISAPPEARANCE":
                # Disparition bilaterale qualifiee uniquement :
                # situation enregistree BOTH_ABSENT et aucun cote
                # present (acceptation automatique, D41=B).
                if (
                    situation != "BOTH_ABSENT"
                    or in_local
                    or in_remote
                ):
                    continue
            elif decision in ("RESTORE", "ACCEPT_GAP"):
                # Disparition unilaterale : la decision n'est
                # applicable que du cote ou elle a ete enregistree,
                # jamais reinterpretee pour le cote oppose.
                # LOCAL_ABSENT exige local absent et Amazon
                # present ; AMAZON_ABSENT exige Amazon absent et
                # local present. Le schema contraint situation aux
                # seules disparitions qualifiees : UNKNOWN n'y
                # figure jamais et n'est jamais assimile a ABSENT.
                if situation == "LOCAL_ABSENT":
                    applicable = not in_local and in_remote
                elif situation == "AMAZON_ABSENT":
                    applicable = in_local and not in_remote
                else:
                    applicable = False
                if not applicable:
                    continue
                if (
                    (identity[0], identity[1], "LOCAL")
                    in uncertain_sides
                    or (identity[0], identity[1], "AMAZON")
                    in uncertain_sides
                ):
                    # Incertitude patrimoniale sur un cote : la
                    # decision conservee n'est appliquee qu'a une
                    # situation qualifiee.
                    continue
            else:
                # Decision transmissible inconnue : jamais appliquee.
                continue
            arbitrations[identity] = decision

    return {
        "is_photo": is_photo,
        "scope": scope,
        "local": local,
        "local_other": local_other,
        "remote": remote,
        "remote_other": remote_other,
        "history": history,
        "heritage": [
            (identity[0], identity[1],
             row["reference_filename"], row["capture_date"])
            for identity, row in history.items()
        ],
        "protected": protected,
        "locations": locations,
        "arbitrations": arbitrations,
        # Empreinte metier : une entree par identite, derivee du
        # mapping final des decisions retenues (meme donnees que
        # build_plan).
        "arbitration_entries": sorted(
            (identity[0], identity[1], decision)
            for identity, decision in arbitrations.items()
        ),
        "main_uploads": _read_upload_journal(stack, data, "uploads.db"),
        "pilot_uploads": _read_upload_journal(
            stack, data, "uploads-pilot.db"
        ),
    }


def _journal_uploads(journals):
    if journals is None:
        return []
    return [
        (row["md5"], row["size"], row["status"],
         row["amazon_id"] or "")
        for row in journals.values()
    ]


def _prepare(local, remote, heritage, observations):
    """Generation complete, avant toute ecriture."""
    result = build_plan(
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
    csv_text = render_csv(result["entries"])
    csv_bytes = csv_text.encode("utf-8")
    digest = plan_digest(csv_bytes)
    fingerprint = business_fingerprint(
        observations["protected"],
        observations["locations"],
        _journal_uploads(observations["main_uploads"]),
        _journal_uploads(observations["pilot_uploads"]),
        heritage=observations["heritage"],
        scope=observations["scope"],
        arbitrations=observations["arbitration_entries"],
    )

    generated_at = datetime.now(timezone.utc)
    oldest = min(
        parse_timestamp(local["finished_at"]),
        parse_timestamp(remote["published_at"]),
    )
    expires_at = oldest + timedelta(seconds=MAX_SOURCE_AGE_SECONDS)
    plan_id = (
        generated_at.strftime("%Y%m%dT%H%M%S%fZ")
        + "-" + digest[:16]
    )

    manifest = {
        "contract_version": VERSION,
        "plan_id": plan_id,
        "generated_at": generated_at.isoformat(),
        "engine_revision": _engine_revision(),
        "local_scan_id": local["scan_id"],
        "local_finished_at": local["finished_at"],
        "amazon_publication_id": remote["publication_id"],
        "amazon_published_at": remote["published_at"],
        "heritage_refresh_id": heritage["refresh_id"],
        "heritage_finished_at": heritage["finished_at"],
        "qualified": True,
        "qualified_for_absence": False,
        "plan_digest": digest,
        "row_count": len(result["entries"]),
        "actions": dict(sorted(result["counts"].items())),
        "volumes_octets": dict(sorted(result["volumes"].items())),
        "business_fingerprint": fingerprint,
        "expires_at": expires_at.isoformat(),
    }

    _validate_plan(csv_bytes, result, manifest)
    return result, csv_bytes, manifest


def _validate_plan(csv_bytes, result, manifest):
    """Controles avant publication : CSV, identites, compteurs,
    volumes et manifest."""
    csv_text = csv_bytes.decode("utf-8")
    rows = list(csv.reader(
        io.StringIO(csv_text, newline=""), delimiter=CSV_DELIMITER
    ))
    require(
        rows and tuple(rows[0]) == PLAN_COLUMNS,
        PUBLICATION_FAILED,
        "Plan CSV header invalid",
    )
    require(
        len(rows) - 1 == len(result["entries"]),
        PUBLICATION_FAILED,
        "Plan CSV row count invalid",
    )
    identities = set()
    recount = {}
    volumes = {}
    for row in rows[1:]:
        require(
            len(row) == len(PLAN_COLUMNS),
            PUBLICATION_FAILED,
            "Plan CSV column count invalid",
        )
        action, md5, size = row[0], row[1], row[2]
        require(
            action in CSV_ACTIONS,
            PUBLICATION_FAILED,
            "Plan CSV action not authorized",
        )
        require(
            len(md5) == 32 and md5 == md5.lower()
            and md5.isascii()
            and all(char in "0123456789abcdef" for char in md5),
            PUBLICATION_FAILED,
            "Plan CSV identity invalid",
        )
        require(
            size.isdigit(),
            PUBLICATION_FAILED,
            "Plan CSV size invalid",
        )
        identity = (md5, int(size))
        require(
            identity not in identities,
            PUBLICATION_FAILED,
            "Plan CSV identity duplicated",
        )
        identities.add(identity)
        recount[action] = recount.get(action, 0) + 1
        volumes[action] = volumes.get(action, 0) + int(size)
    for action, count in result["counts"].items():
        if action not in CSV_EXCLUDED:
            require(
                recount.get(action, 0) == count,
                PUBLICATION_FAILED,
                "Plan CSV counters inconsistent",
            )
    require(
        sum(result["counts"].values()) == result["total"],
        PUBLICATION_FAILED,
        "Plan counters inconsistent",
    )
    # Volumes recalcules depuis les lignes CSV : COMMON, ACCEPTED_GAP
    # et ACCEPTED_DISAPPEARANCE sont comptabilises mais jamais ecrits,
    # donc jamais presents ici.
    require(
        not (set(recount) & CSV_EXCLUDED),
        PUBLICATION_FAILED,
        "CSV-excluded actions must not be written to the plan CSV",
    )
    for action, volume in result["volumes"].items():
        if action not in CSV_EXCLUDED:
            require(
                volumes.get(action, 0) == volume,
                PUBLICATION_FAILED,
                "Plan CSV volumes inconsistent",
            )
    require(
        manifest["row_count"] == len(result["entries"]),
        PUBLICATION_FAILED,
        "Manifest row count inconsistent",
    )
    require(
        manifest["actions"] == dict(sorted(result["counts"].items())),
        PUBLICATION_FAILED,
        "Manifest actions inconsistent",
    )
    require(
        manifest["volumes_octets"]
        == dict(sorted(result["volumes"].items())),
        PUBLICATION_FAILED,
        "Manifest volumes inconsistent",
    )
    try:
        payload = json.dumps(
            manifest,
            ensure_ascii=True, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        )
    except (TypeError, ValueError):
        raise ConsoleFailure(
            PUBLICATION_FAILED, "Manifest not serializable"
        ) from None
    require(
        len(payload.encode("utf-8")) <= MANIFEST_LIMIT_BYTES,
        PUBLICATION_FAILED,
        "Manifest too large",
    )
    require(
        manifest["plan_digest"] == plan_digest(csv_bytes),
        PUBLICATION_FAILED,
        "Manifest digest inconsistent",
    )


def _write_private(path, payload):
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    try:
        # Ecriture complete : os.write peut n'etre que partiel,
        # on boucle jusqu'au dernier octet avant fsync.
        view = memoryview(payload)
        while len(view):
            written = os.write(descriptor, view)
            if written <= 0:
                # Un retour nul ne fait pas progresser l'ecriture :
                # erreur plutot que boucle infinie.
                raise OSError("Zero-byte write on private file")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sources_fresh(local, remote):
    """Fraicheur <= 24 h des deux generations sources, verifiable
    immediatement avant la publication du pointeur."""
    now = datetime.now(timezone.utc)
    for value in (local["finished_at"], remote["published_at"]):
        instant = parse_timestamp(value)
        if instant is None:
            return False
        age = (now - instant).total_seconds()
        if not 0 <= age <= MAX_SOURCE_AGE_SECONDS:
            return False
    return True


def _fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _discard_tree(path):
    try:
        for child in path.iterdir():
            child.unlink()
        path.rmdir()
    except OSError:
        pass


def _publish(data, plan_id, csv_bytes, manifest, local, remote):
    """Publication atomique ; pointeur courant en dernier."""
    plans_root = data / "sync-plans"
    try:
        created_root = not plans_root.exists()
        plans_root.mkdir(mode=0o700, exist_ok=True)
        if created_root:
            # Persistance du repertoire nouvellement cree.
            _fsync_directory(data)
        os.chmod(plans_root, 0o700)
        target = plans_root / plan_id
        require(
            not target.exists(),
            PUBLICATION_FAILED,
            "Plan already published",
        )
    except OSError:
        raise ConsoleFailure(
            PUBLICATION_FAILED, "Publication directory refused"
        ) from None
    temp = plans_root / f".tmp-{uuid.uuid4().hex}"
    try:
        temp.mkdir(mode=0o700)
    except OSError:
        raise ConsoleFailure(
            PUBLICATION_FAILED, "Temporary directory refused"
        ) from None

    manifest_bytes = json.dumps(
        manifest,
        ensure_ascii=True, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    pointer_bytes = json.dumps(
        {
            "plan_id": plan_id,
            "plan_digest": manifest["plan_digest"],
            "generated_at": manifest["generated_at"],
        },
        ensure_ascii=True, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")

    renamed = False
    pointer_replaced = False
    pointer_temp = None
    try:
        _write_private(temp / "plan.csv", csv_bytes)
        _write_private(temp / "manifest.json", manifest_bytes)
        _fsync_directory(temp)
        os.rename(temp, target)
        renamed = True
        _fsync_directory(plans_root)
        pointer_temp = plans_root / f".current-{uuid.uuid4().hex}.tmp"
        _write_private(pointer_temp, pointer_bytes)
        # Fraicheur revérifiée au dernier instant, apres l'ecriture
        # complete et synchronisee du pointeur temporaire et
        # immediatement avant os.replace().
        require(
            _sources_fresh(local, remote),
            STALE,
            "Sources expired before pointer publication",
        )
        os.replace(pointer_temp, plans_root / "current.json")
        pointer_replaced = True
        _fsync_directory(plans_root)
    except BaseException as exc:
        if pointer_temp is not None and not pointer_replaced:
            # Pointeur temporaire orphelin : jamais laisse sur disque.
            try:
                pointer_temp.unlink()
            except OSError:
                pass
        if (
            renamed
            and not pointer_replaced
            and isinstance(exc, ConsoleFailure)
            and exc.code == STALE
        ):
            # Expiration certaine avant le pointeur : le plan
            # orphelin n'est pas publie, le pointeur precedent est
            # conserve, aucune relance automatique.
            raise
        if renamed:
            # Publication potentiellement effectuee mais non
            # confirmee : aucune relance automatique.
            raise ConsoleFailure(
                UNKNOWN, "Publication outcome uncertain"
            ) from None
        _discard_tree(temp)
        if isinstance(exc, ConsoleFailure):
            raise
        raise ConsoleFailure(
            PUBLICATION_FAILED, "Publication failure"
        ) from None


def plan_sync(data, config_path, emit):
    """Orchestration complete ; leve ConsoleFailure ou erreur moteur."""
    os.umask(0o077)
    data = Path(data).resolve()
    with ExitStack() as stack:
        for name in ENGINE_LOCKS:
            stack.enter_context(execution_lock(data / name))

        emit("qualification", "started")
        # Snapshots SQLite en lecture seule conserves ouverts
        # jusqu'a la fin de la publication, sous les verrous.
        local = _qualify_local(stack, data, config_path)
        remote = _qualify_remote(stack, data)
        _check_generation_qualifications(stack, data)
        heritage = _qualify_plan_heritage(stack, data, local, remote)
        observations = _load_observations(stack, data, config_path)
        emit("qualification", "ok",
             local_assets=local["count"],
             amazon_assets=remote["count"])

        emit("generation", "started")
        result, csv_bytes, manifest = _prepare(
            local, remote, heritage, observations
        )
        emit("generation", "ok",
             row_count=manifest["row_count"],
             actions_total=sum(result["counts"].values()))

        emit("publication", "started")
        _publish(
            data, manifest["plan_id"], csv_bytes, manifest,
            local, remote,
        )
        emit("publication", "ok",
             plan_id=manifest["plan_id"], published=True)

    counts = result["counts"]
    return {
        "version": VERSION,
        "operation": OPERATION,
        "status": "OK",
        "qualified": True,
        "published": True,
        "qualified_for_absence": False,
        "plan_id": manifest["plan_id"],
        "plan_digest": manifest["plan_digest"],
        "local_scan_id": local["scan_id"],
        "amazon_publication_id": remote["publication_id"],
        "heritage_refresh_id": heritage["refresh_id"],
        "generated_at": manifest["generated_at"],
        "expires_at": manifest["expires_at"],
        "row_count": manifest["row_count"],
        "actions": dict(sorted(counts.items())),
        "volumes_octets": dict(sorted(result["volumes"].items())),
        "error_code": None,
    }


def _failure_report(code, known=None):
    known = known or {}
    report = {
        "version": VERSION,
        "operation": OPERATION,
        "status": "FAIL",
        "qualified": False,
        "published": None if code == UNKNOWN else False,
        "qualified_for_absence": False,
        "plan_id": None,
        "plan_digest": None,
        "local_scan_id": None,
        "amazon_publication_id": None,
        "heritage_refresh_id": None,
        "generated_at": None,
        "expires_at": None,
        "row_count": None,
        "actions": None,
        "volumes_octets": None,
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

    progress = _Progress()

    if argv:
        # Arguments inattendus (dont --help) : aucune generation.
        _write_report(_failure_report(PRECONDITION))
        return 1

    try:
        with redirect_stdout(_Sink()), redirect_stderr(_Sink()):
            report = plan_sync(DATA, CONFIG, progress.emit)
    except Exception as exc:
        progress.fail_open_phase()
        _write_report(_failure_report(error_code(exc)))
        return 1

    return 0 if _write_report(report)["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
