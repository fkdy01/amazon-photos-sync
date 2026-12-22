"""L8-01 — Planification moteur en lecture seule de la premiere
tranche metier de suppression bilaterale (portee BOTH) demandee
explicitement par l'utilisateur.

Fonctions minimales, sans CLI, sans ecriture de base, sans
transfert, sans suppression et sans aucun connecteur distant :

- build_deletion_plan(data, config_path, content_ids) collecte les
  sources qualifiees par les mechanisms moteur existants
  (qualification locale et distante, qualifications de generation,
  coherentie du patrimoine V2), puis enumere pour chaque
  content_id explicite toutes les copies observees : copies LOCAL
  en chemins relatifs et identifiants AMAZON correspondant a
  l'identite MD5 normalise + taille. Toute absence d'observation,
  identite douteuse, localisation patrimoniale non prouvee (UNKNOWN
  ou desalignee avec les observations), inventaire perime, non
  qualifie ou incomplet est refuse (ConsoleFailure a code ferme).
- revalidate_deletion_plan(data, config_path, plan) reconstruit le
  plan courant depuis les memes content_ids et l'exige strictement
  identique au plan presente : generation, identite, copies,
  desired_state patrimonial (KEEP/DELETE) ou digest changes
  entrainent un refus ; un plan mal forme est refuse par code
  ferme, jamais par erreur Python brute. Aucune confirmation ni
  execution n'est possible sans cette revalidation reussie.

Le plan est canonique et stable : payload JSON canonique
(tri de cles, separateurs compacts), digest SHA-256 calcule sur
le payload hors champs derives, identifiant de plan derive du
digest. Aucune horloge murale dans le payload : deux collectes
sur des sources inchangees produisent le meme plan et le meme
digest. Les bases ne sont ouvertes qu'en lecture seule sous les
verrous moteur existants.
"""

from contextlib import ExitStack
from pathlib import Path
import sqlite3

from amazon_sync.download_manager import execution_lock
from amazon_sync.inventory_qualification import fingerprint
from amazon_sync.physical_inventory import PhysicalInventoryAdapter
from plan_sync_console import (
    ENGINE_LOCKS,
    _check_generation_qualifications,
    _qualify_plan_heritage,
)
from refresh_heritage_console import (
    ConsoleFailure,
    _check_schema,
    _open_source,
    _qualify_local,
    _qualify_remote,
    require,
)

VERSION = 1
OPERATION = "DELETION_PLAN"
SCOPE_BOTH = "BOTH"
MAX_SELECTION = 100

SELECTION_INVALID = "DELETION_PLAN_SELECTION_INVALID"
CONTENT_REFUSED = "DELETION_PLAN_CONTENT_REFUSED"
PLAN_STALE = "DELETION_PLAN_STALE"
SOURCE_INCONSISTENT = "PLAN_SOURCE_INCONSISTENT"


def _validate_selection(content_ids):
    """Selection explicite : 1 a MAX_SELECTION identifiants entiers
    strictement positifs, sans doublon."""
    require(
        type(content_ids) is list
        and 1 <= len(content_ids) <= MAX_SELECTION,
        SELECTION_INVALID,
        "Selection must hold 1 to 100 identifiers",
    )
    require(
        all(
            type(value) is int and value >= 1
            for value in content_ids
        ),
        SELECTION_INVALID,
        "Identifiers must be positive integers",
    )
    require(
        len(set(content_ids)) == len(content_ids),
        SELECTION_INVALID,
        "Duplicate identifiers in selection",
    )


def entries_for(stack, data, content_ids, local, remote, root):
    """Enumeration verifiee des copies pour la selection demandee."""
    db = _open_source(stack, data, "heritage.db")
    _check_schema(db, {
        "contents": ("content_id", "md5", "size"),
        "locations": (
            "content_id", "backend", "locator", "observed_state",
        ),
    }, SOURCE_INCONSISTENT)
    entries = []
    for content_id in sorted(content_ids):
        row = db.execute(
            "SELECT md5, size, desired_state "
            "FROM contents WHERE content_id = ?",
            (content_id,),
        ).fetchone()
        require(
            row is not None,
            CONTENT_REFUSED,
            "Unknown heritage content",
        )
        md5, size, desired_state = row
        require(
            type(md5) is str and len(md5) == 32
            and md5.lower() == md5
            and type(size) is int and size >= 0,
            CONTENT_REFUSED,
            "Doubtful heritage identity",
        )
        require(
            desired_state in ("KEEP", "DELETE"),
            CONTENT_REFUSED,
            "Doubtful heritage desired state",
        )
        identity = (md5.lower(), size)
        local_paths = [
            path
            for stored_md5, stored_size, path, _, _ in local["rows"]
            if (stored_md5, stored_size) == identity
        ]
        amazon_ids = [
            amazon_id
            for stored_md5, stored_size, amazon_id, _, _
            in remote["rows"]
            if (stored_md5, stored_size) == identity
        ]
        require(
            local_paths or amazon_ids,
            CONTENT_REFUSED,
            "Content not observed on either side",
        )
        # Localisations patrimoniales : toute localisation non
        # prouvee (UNKNOWN) est refusee ; les localisations PRESENT
        # doivent correspondre exactement aux copies observees.
        proven = set()
        for backend, locator, observed in db.execute(
            "SELECT backend, locator, observed_state "
            "FROM locations WHERE content_id = ?",
            (content_id,),
        ):
            require(
                observed != "UNKNOWN",
                CONTENT_REFUSED,
                "Unproven heritage location",
            )
            if observed == "PRESENT":
                proven.add((backend, locator))
        expected = {("LOCAL", path) for path in local_paths} | {
            ("AMAZON", amazon_id) for amazon_id in amazon_ids
        }
        require(
            proven == expected,
            CONTENT_REFUSED,
            "Heritage locations inconsistent with observations",
        )
        entries.append({
            "content_id": content_id,
            "md5": md5.lower(),
            "size": size,
            "desired_state": desired_state,
            "scope": SCOPE_BOTH,
            "local_copies": sorted(
                str(Path(path).relative_to(root))
                for path in local_paths
            ),
            "amazon_ids": sorted(amazon_ids),
        })
    return entries


def acquire_locks(stack, data):
    """Acquisition unique des verrous moteur, dans l'ordre global.

    Les verrous doivent rester acquis jusqu'a la fin de
    l'operation ; une seconde acquisition dans le meme processus
    est un refus ENGINE_BUSY, jamais une attente.
    """
    for name in ENGINE_LOCKS:
        stack.enter_context(execution_lock(data / name))


def collect_sources(stack, data, config_path):
    """Sources qualifiees ; verrous supposes deja acquis."""
    local = _qualify_local(stack, data, config_path)
    remote = _qualify_remote(stack, data)
    _check_generation_qualifications(stack, data)
    heritage = _qualify_plan_heritage(stack, data, local, remote)
    root = PhysicalInventoryAdapter(config_path).root
    return {
        "local": local,
        "remote": remote,
        "heritage": heritage,
        "root": root,
    }


def generations_of(sources):
    local = sources["local"]
    remote = sources["remote"]
    heritage = sources["heritage"]
    return {
        "local_scan_id": local["scan_id"],
        "local_finished_at": local["finished_at"],
        "amazon_publication_id": remote["publication_id"],
        "amazon_published_at": remote["published_at"],
        "heritage_refresh_id": heritage["refresh_id"],
        "heritage_finished_at": heritage["finished_at"],
    }


def assemble_plan(generations, entries):
    """Payload canonique, digest et identifiant derives."""
    plan = {
        "contract_version": VERSION,
        "operation": OPERATION,
        "scope": SCOPE_BOTH,
        "generations": generations,
        "entries": entries,
    }
    plan["plan_digest"] = fingerprint(plan)
    plan["plan_id"] = "{}-{}-{}".format(
        generations["local_scan_id"],
        generations["amazon_publication_id"],
        plan["plan_digest"][:16],
    )
    return plan


def build_deletion_plan(data, config_path, content_ids):
    """Plan canonique lecture seule pour la selection demandee.

    Le digest couvre le payload hors champs derives ; le plan_id
    est derive du digest et des generations, sans horloge murale.
    """
    _validate_selection(content_ids)
    data = Path(data)
    try:
        with ExitStack() as stack:
            acquire_locks(stack, data)
            sources = collect_sources(stack, data, config_path)
            entries = entries_for(
                stack, data, content_ids,
                sources["local"], sources["remote"],
                sources["root"],
            )
    except sqlite3.Error:
        # Source SQLite illisible ou corrompue : jamais d'erreur
        # moteur brute, refus a code ferme.
        raise ConsoleFailure(
            SOURCE_INCONSISTENT, "Source database unreadable",
        ) from None
    return assemble_plan(generations_of(sources), entries)


def revalidate_deletion_plan(data, config_path, plan):
    """Revalide strictement le meme plan avant future confirmation
    ou execution ; tout changement de generation, d'identite, de
    copie, de desired_state ou de digest est refuse. Un plan mal
    forme est refuse par ConsoleFailure, jamais par KeyError ou
    TypeError."""
    require(type(plan) is dict, PLAN_STALE, "Plan must be an object")
    entries = plan.get("entries")
    require(
        type(entries) is list and entries,
        PLAN_STALE,
        "Plan revalidation requires plan entries",
    )
    content_ids = []
    for entry in entries:
        require(
            type(entry) is dict,
            PLAN_STALE,
            "Malformed plan entry",
        )
        identifier = entry.get("content_id")
        require(
            type(identifier) is int and identifier >= 1,
            PLAN_STALE,
            "Malformed plan entry identifier",
        )
        content_ids.append(identifier)
    current = build_deletion_plan(data, config_path, content_ids)
    require(
        current == plan,
        PLAN_STALE,
        "Plan changed since generation",
    )
    return current
