"""Gestion patrimoniale des disparitions qualifiees.

L6-05-P02-M02 : consomme les preuves persistantes produites par
P02-M01 (absence_history cote local, absence_evidence cote Amazon),
transpose transactionnellement les emplacements patrimoniaux
concernes vers l'etat ABSENT, et cree les arbitrages persistants
par identite de contenu (MD5 normalise + taille), jamais par
fichier.

Invariants :
- aucune inference d'absence : seule une preuve qualifiee, coherente
  avec l'inventaire actuellement publie, transite un emplacement vers
  ABSENT ; l'historique (contenus, localisations, premieres/dernieres
  observations, evenements) est integralement preserve ;
- disparition bilaterale qualifiee (BOTH_ABSENT) : acceptation
  automatique sans sollicitation utilisateur, enregistree comme
  decision DECIDED / ACCEPT_DISAPPEARANCE identifiee comme
  automatique ; aucun arbitrage en attente, aucune intention de
  restauration ni demande de suppression pour cette situation ;
- idempotence : chaque preuve est traitee une seule fois
  (absence_processing), y compris lorsque plusieurs generations
  d'inventaire precedent l'actualisation patrimoniale ;
- integrite des preuves consommees : chaque generation referencee
  doit etre effectivement qualifiee selon le contrat P02-M01 et
  toute mutation ou disparition inexpliquee d'une preuve historique
  refuse la publication (rollback) ;
- coherent avec sa generation : les horodatages des preuves
  distantes sont nes dans l'intervalle de leur publication ; pour
  chaque generation locale qui porte les compteurs M01,
  qualified_removals correspond exactement a ses preuves
  PATH_ABSENT_* et qualified_replacements a ses preuves
  CONTENT_REPLACED_* ; une generation a compteurs non nuls sans
  preuve, meme sans table des preuves, est refusee ; les
  generations historiques sans ces compteurs restent valides ;
- etat incertain (emplacement UNKNOWN) : jamais d'acceptation
  automatique, jamais d'intention de restauration ni de suppression ;
- identite preservee : une preuve qualifiee portant sur un contenu
  inconnu du patrimoine enregistre durablement son identite, sans
  inventer de presence actuelle ni de date d'observation physique ;
- seule une demande de suppression liee (auteur
  HERITAGE_ARBITRATION, meme contenu, identifiant d'arbitrage
  entier strict hors booleen) a une decision REQUEST_DELETION
  devenue obsolete est annulee transactionnellement et auditee ;
  les demandes independantes sont intactes ;
- aucun appel reseau, aucune suppression physique : une demande de
  suppression reste PENDING_REVIEW et n'est jamais une autorisation
  d'execution ; une decision de restauration n'est qu'une intention ;
- une decision memorisee n'est reutilisee que si la situation est
  inchangee ; tout changement de situation (reapparition, nouvelles
  preuves) la declare obsolete sans jamais la reutiliser ;
- seuls les contenus concernes par une preuve ou un arbitrage sont
  traites ; les autres contenus ne sont jamais bloques ni modifies.
"""

import hashlib
import json
import re
from contextlib import nullcontext
from datetime import datetime, timezone

from .qualified_publisher import ABSENCE_REASON


MD5_PATTERN = re.compile(r"[a-f0-9]{32}")

LOCAL_REASONS = frozenset({
    "PATH_ABSENT_CONTENT_GONE",
    "PATH_ABSENT_CONTENT_STILL_PRESENT",
    "CONTENT_REPLACED_GONE",
    "CONTENT_REPLACED_STILL_PRESENT",
})

REMOTE_REASONS = frozenset({ABSENCE_REASON})

SITUATION_DECISIONS = {
    "LOCAL_ABSENT": frozenset({
        "RESTORE", "ACCEPT_GAP", "REQUEST_DELETION",
    }),
    "AMAZON_ABSENT": frozenset({
        "RESTORE", "ACCEPT_GAP", "REQUEST_DELETION",
    }),
    "BOTH_ABSENT": frozenset({"ACCEPT_DISAPPEARANCE"}),
}

# Identification explicite de la decision automatique enregistree
# pour une disparition bilaterale qualifiee (L6-05-P02-M02-V2).
AUTO_DECIDED_BY = "AUTOMATIC"

# Auteur exclusif des demandes de suppression liees a un arbitrage ;
# seule une demande de cet auteur peut etre annulee a l'obsolescence.
DELETION_REQUEST_BY = "HERITAGE_ARBITRATION"

ALL_DECISIONS = frozenset({
    "RESTORE", "ACCEPT_GAP", "REQUEST_DELETION",
    "ACCEPT_DISAPPEARANCE",
})

OUTCOME_KEYS = {
    "ABSENT_APPLIED": "applied",
    "ALREADY_ABSENT": "already_absent",
    "SUPERSEDED_PRESENT": "superseded",
    "NO_HISTORICAL_LOCATION": "no_location",
}

# Tables additives creees dans la transaction d'actualisation ;
# le schema heritage reste en version 2 (aucune promotion).

ABSENCE_PROCESSING_DDL = """
CREATE TABLE IF NOT EXISTS absence_processing (
    processing_id INTEGER PRIMARY KEY,
    source TEXT NOT NULL CHECK (source IN ('LOCAL', 'AMAZON')),
    evidence_pk INTEGER NOT NULL,
    evidence_digest TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN (
        'ABSENT_APPLIED',
        'ALREADY_ABSENT',
        'SUPERSEDED_PRESENT',
        'NO_HISTORICAL_LOCATION'
    )),
    content_id INTEGER REFERENCES contents(content_id),
    processed_at TEXT NOT NULL,
    UNIQUE (source, evidence_pk)
)
"""

ARBITRATION_DDL = """
CREATE TABLE IF NOT EXISTS arbitrations (
    arbitration_id INTEGER PRIMARY KEY,
    content_id INTEGER NOT NULL
        REFERENCES contents(content_id),
    situation TEXT NOT NULL CHECK (situation IN (
        'LOCAL_ABSENT', 'AMAZON_ABSENT', 'BOTH_ABSENT'
    )),
    situation_key TEXT NOT NULL,
    situation_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'PENDING', 'DECIDED', 'OBSOLETE'
    )),
    decision TEXT CHECK (decision IN (
        'RESTORE', 'ACCEPT_GAP', 'REQUEST_DELETION',
        'ACCEPT_DISAPPEARANCE'
    )),
    opened_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    details_json TEXT
)
"""

PROCESSING_COLUMNS = (
    "processing_id", "source", "evidence_pk", "evidence_digest",
    "outcome", "content_id", "processed_at",
)

ARBITRATION_COLUMNS = (
    "arbitration_id", "content_id", "situation", "situation_key",
    "situation_json", "status", "decision", "opened_at",
    "decided_at", "decided_by", "details_json",
)


def ensure_schema(db):
    """Cree les tables additives dans la transaction courante."""
    db.execute(ABSENCE_PROCESSING_DDL)
    db.execute(ARBITRATION_DDL)


def evidence_digest(evidence):
    """Empreinte canonique d'une preuve normalisee."""
    canonical = json.dumps(
        evidence,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require_text(value):
    if not isinstance(value, str) or not value:
        raise ValueError("Invalid evidence text field")


def _require_identity(md5, size):
    if (
        not isinstance(md5, str)
        or not MD5_PATTERN.fullmatch(md5.lower())
    ):
        raise ValueError("Invalid evidence MD5")
    if type(size) is not int or size < 0:
        raise ValueError("Invalid evidence size")


def _require_timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Invalid evidence timestamp")
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid evidence timestamp") from None
    if timestamp.utcoffset() is None:
        raise ValueError("Evidence timestamp without timezone")


def _require_timestamp_order(before, after):
    if datetime.fromisoformat(before) > datetime.fromisoformat(after):
        raise ValueError("Incoherent generation timestamps")


def _table_names(db):
    return {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _require_columns(db, table, required):
    present = {
        row[1] for row in db.execute(f"PRAGMA table_info({table})")
    }
    if not set(required) <= present:
        raise ValueError(f"Incompatible {table} schema")


def _qualified_generation(
    db, cache, scan_id, removal_counts, replacement_counts
):
    """Qualification effective de la generation locale referencee.

    Contrat P02-M01 : seule une generation complete, sans limite,
    sans demande de nettoyage, sans erreur, a compteurs residuels
    nuls peut fonder une preuve qualifiee. La convention
    qualified_for_absence=false est preservee : ce drapeau n'est
    jamais eleve par la publication, une generation qui l'aurait
    eleve est refusee. Une generation qui porte les compteurs
    qualified_removals/qualified_replacements doit exposer
    exactement autant de preuves PATH_ABSENT_* que de
    qualified_removals et autant de preuves CONTENT_REPLACED_*
    que de qualified_replacements ; les generations historiques
    sans ces compteurs restent valides.
    Renvoie (started_at, finished_at).
    """
    if scan_id in cache:
        return cache[scan_id]
    row = db.execute(
        "SELECT started_at, finished_at, status, scan_limit,"
        " cleanup_requested, qualified_for_absence, stats_json,"
        " error_message FROM scan_history WHERE scan_id=?",
        (scan_id,),
    ).fetchone()
    if row is None:
        raise ValueError(
            "Absence evidence references unknown scan generation"
        )
    if row[2] != "COMPLETE" or row[3] is not None or row[4] != 0:
        raise ValueError(
            "Absence evidence references unqualified scan generation"
        )
    if row[5] != 0:
        raise ValueError(
            "Qualified-for-absence convention violated"
        )
    if row[7] is not None:
        raise ValueError(
            "Absence evidence references failed scan generation"
        )
    _require_timestamp(row[0])
    _require_timestamp(row[1])
    _require_timestamp_order(row[0], row[1])
    try:
        stats = json.loads(row[6]) if row[6] else None
    except ValueError:
        raise ValueError("Invalid scan statistics") from None
    if not isinstance(stats, dict):
        raise ValueError("Invalid scan statistics")
    if (
        stats.get("unseen_assets") != 0
        or stats.get("errors") != 0
        or stats.get("cache_errors") != 0
    ):
        raise ValueError(
            "Scan generation carries errors or unseen assets"
        )
    processed = stats.get("processed")
    if type(processed) is not int or processed < 0:
        raise ValueError("Invalid scan counters")
    removals = stats.get("qualified_removals")
    replacements = stats.get("qualified_replacements")
    if removals is not None or replacements is not None:
        if (
            type(removals) is not int
            or type(replacements) is not int
            or removals < 0
            or replacements < 0
        ):
            raise ValueError("Invalid qualified counters")
        if removals != removal_counts.get(scan_id, 0):
            raise ValueError(
                "Qualified counters inconsistent with evidence"
            )
        if replacements != replacement_counts.get(scan_id, 0):
            raise ValueError(
                "Qualified counters inconsistent with evidence"
            )
    cache[scan_id] = (row[0], row[1])
    return cache[scan_id]


def _orphan_qualified_counters(db, validated):
    """Refuse les generations porteuses de compteurs qualifies
    non nuls sans preuve, meme si la table des preuves est absente.
    Les generations historiques sans compteurs sont preservees ;
    des compteurs a zero sans preuve restent valides."""
    if "scan_history" not in _table_names(db):
        return
    for scan_id, stats_json in db.execute(
        "SELECT scan_id, stats_json FROM scan_history"
        " WHERE stats_json LIKE '%qualified_removals%'"
        " OR stats_json LIKE '%qualified_replacements%'"
    ):
        if scan_id in validated:
            continue
        try:
            stats = json.loads(stats_json) if stats_json else None
        except ValueError:
            raise ValueError("Invalid scan statistics") from None
        if not isinstance(stats, dict):
            raise ValueError("Invalid scan statistics")
        removals = stats.get("qualified_removals")
        replacements = stats.get("qualified_replacements")
        if removals is None and replacements is None:
            continue
        if (
            type(removals) is not int
            or type(replacements) is not int
            or removals < 0
            or replacements < 0
        ):
            raise ValueError("Invalid qualified counters")
        if removals or replacements:
            raise ValueError(
                "Qualified counters inconsistent with evidence"
            )


def load_local_evidence(db):
    """Lit et valide absence_history ; liste vide si table absente.

    Chaque preuve est normalisee et validee avant toute utilisation :
    identite MD5 + taille, raison connue, generation d'inventaire
    effectivement qualifiee (contrat P02-M01), horodatages de la
    preuve strictement lies a la generation referencee
    (scan_started_at == started_at, qualified_at == finished_at) et
    compteurs qualifies coherents par classe avec les preuves de la
    generation. Les generations porteuses de compteurs non nuls sans
    preuve sont refusees, meme lorsque la table des preuves est
    absente.
    """
    if "absence_history" not in _table_names(db):
        _orphan_qualified_counters(db, ())
        return []
    _require_columns(db, "absence_history", {
        "absence_id", "scan_id", "path", "md5", "size", "reason",
        "qualified_at", "scan_started_at",
    })
    removal_counts = {}
    replacement_counts = {}
    for scan_id, reason, total in db.execute(
        "SELECT scan_id, reason, COUNT(*) FROM absence_history"
        " GROUP BY scan_id, reason"
    ):
        if reason not in LOCAL_REASONS:
            continue
        bucket = (
            removal_counts if reason.startswith("PATH_ABSENT")
            else replacement_counts
        )
        bucket[scan_id] = bucket.get(scan_id, 0) + total
    generations = {}
    evidence = []
    for row in db.execute("""
        SELECT absence_id, scan_id, path, md5, size, reason,
               qualified_at, scan_started_at
        FROM absence_history ORDER BY absence_id
    """):
        _require_identity(row[3], row[4])
        _require_text(row[2])
        if row[5] not in LOCAL_REASONS:
            raise ValueError("Unknown local absence reason")
        if type(row[1]) is not int:
            raise ValueError("Invalid evidence scan reference")
        started_at, finished_at = _qualified_generation(
            db, generations, row[1], removal_counts,
            replacement_counts,
        )
        if row[7] != started_at:
            raise ValueError(
                "Incoherent evidence scan timestamp"
            )
        if row[6] != finished_at:
            raise ValueError(
                "Incoherent evidence qualification timestamp"
            )
        evidence.append({
            "source": "LOCAL",
            "backend": "LOCAL",
            "source_pk": row[0],
            "generator_id": row[1],
            "locator": row[2],
            "md5": row[3].lower(),
            "size": row[4],
            "reason": row[5],
            "qualified_at": row[6],
            "generation_started_at": row[7],
        })
    _orphan_qualified_counters(db, set(generations))
    return evidence


def _qualified_publication(db, cache, publication_id):
    """Qualification effective de la publication distante referencee.

    Contrat P02-M01 : seule une publication de type complet FULL,
    dont le drapeau qualified_for_absence n'est jamais eleve
    (convention false preservee), a horodatages coherents, peut
    fonder une preuve qualifiee. Renvoie (finished_at, published_at).
    """
    if publication_id in cache:
        return cache[publication_id]
    row = db.execute(
        "SELECT kind, started_at, finished_at, published_at,"
        " qualified_for_absence FROM publication_history"
        " WHERE publication_id=?",
        (publication_id,),
    ).fetchone()
    if row is None:
        raise ValueError(
            "Absence evidence references unknown publication"
        )
    if row[0] != "FULL" or row[4] != 0:
        raise ValueError(
            "Absence evidence references unqualified publication"
        )
    _require_timestamp(row[1])
    _require_timestamp(row[2])
    _require_timestamp(row[3])
    _require_timestamp_order(row[1], row[2])
    _require_timestamp_order(row[2], row[3])
    cache[publication_id] = (row[2], row[3])
    return cache[publication_id]


def load_remote_evidence(db):
    """Lit et valide absence_evidence ; liste vide si table absente.

    Chaque preuve est liee a une publication effectivement qualifiee
    (type FULL, convention qualified_for_absence=false preservee) et
    dont l'horodatage est nes dans l'intervalle de sa generation,
    conformement au producteur : finished_at de la publication
    (fin du scan de staging valide) <= qualified_at (fin de la
    preuve) <= published_at.
    """
    if "absence_evidence" not in _table_names(db):
        return []
    _require_columns(db, "absence_evidence", {
        "absence_id", "publication_id", "amazon_id", "filename",
        "md5", "size", "reason", "qualified_at", "evidence_id",
    })
    generations = {}
    evidence = []
    for row in db.execute("""
        SELECT absence_id, publication_id, amazon_id, filename,
               md5, size, reason, qualified_at, evidence_id
        FROM absence_evidence ORDER BY absence_id
    """):
        _require_identity(row[4], row[5])
        _require_text(row[2])
        if not isinstance(row[3], str):
            raise ValueError("Invalid evidence filename")
        if row[6] not in REMOTE_REASONS:
            raise ValueError("Unknown remote absence reason")
        if type(row[1]) is not int:
            raise ValueError(
                "Invalid evidence publication reference"
            )
        finished_at, published_at = _qualified_publication(
            db, generations, row[1]
        )
        _require_timestamp(row[7])
        qualified_at = datetime.fromisoformat(row[7])
        if qualified_at < datetime.fromisoformat(finished_at):
            raise ValueError(
                "Evidence qualified before its generation"
            )
        if qualified_at > datetime.fromisoformat(published_at):
            raise ValueError(
                "Evidence qualified after publication"
            )
        _require_text(row[8])
        evidence.append({
            "source": "AMAZON",
            "backend": "AMAZON",
            "source_pk": row[0],
            "generator_id": row[1],
            "locator": row[2],
            "md5": row[4].lower(),
            "size": row[5],
            "reason": row[6],
            "qualified_at": row[7],
            "evidence_id": row[8],
        })
    return evidence


def _content_id(db, cache, md5, size):
    key = (md5, size)
    if key not in cache:
        row = db.execute(
            "SELECT content_id FROM contents WHERE md5=? AND size=?",
            key,
        ).fetchone()
        cache[key] = row[0] if row is not None else None
    return cache[key]


def _presence_state(db, content_id, evidence_sides):
    """Presence actuelle / absence qualifiee / etat incertain.

    present : cotes ou une copie est observee PRESENT ;
    absent : cotes dont la disparition est qualifiee (ligne ABSENT
    ou preuve qualifiee) sans copie presente, etats incertains
    exclus ;
    uncertain : cotes dont l'etat est UNKNOWN sans copie presente.
    Un etat incertain n'est jamais une absence qualifiee.
    """
    states = {}
    for backend, observed in db.execute(
        "SELECT backend, observed_state FROM locations"
        " WHERE content_id=?",
        (content_id,),
    ):
        states.setdefault(backend, set()).add(observed)
    present = {
        backend
        for backend, bucket in states.items()
        if "PRESENT" in bucket
    }
    uncertain = {
        backend
        for backend, bucket in states.items()
        if backend not in present and "UNKNOWN" in bucket
    }
    qualified = {
        backend
        for backend, bucket in states.items()
        if "ABSENT" in bucket
    } | set(evidence_sides)
    return present, qualified - present - uncertain, uncertain


def _situation(present, absent, uncertain):
    if {"LOCAL", "AMAZON"} <= present:
        return None
    if uncertain:
        # Etat incertain : jamais d'acceptation automatique, jamais
        # d'intention de restauration ou de suppression.
        return None
    if not present:
        return "BOTH_ABSENT" if absent else None
    if absent == {"LOCAL"}:
        return "LOCAL_ABSENT"
    if absent == {"AMAZON"}:
        return "AMAZON_ABSENT"
    return None


def _instant(value):
    """Horodatage ISO 8601 compare en UTC ; None si illisible."""
    if not isinstance(value, str):
        return None
    texte = value.strip()
    if texte.endswith("Z"):
        texte = texte[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(texte)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def suppressions_etablies(db):
    """Suppressions bilaterales volontaires etablies par preuves.

    Preuve qualifiee : une demande de suppression DONE associee a un
    evenement DELETION_COMPLETED (les deux phases Amazon et locale
    sont verifiees avant son enregistrement). Une intention DELETE
    seule, une suppression partielle, suspendue ou echouee n'est
    jamais une preuve bilaterale. Retourne
    {content_id: horodatage de la completion la plus recente}.
    """
    tables = _table_names(db)
    if not {"events", "deletion_requests"} <= tables:
        return {}
    rows = db.execute(
        "SELECT e.content_id, MAX(e.occurred_at)"
        " FROM events e WHERE e.event_type='DELETION_COMPLETED'"
        " AND EXISTS (SELECT 1 FROM deletion_requests r"
        " WHERE r.content_id=e.content_id AND r.status='DONE')"
        " GROUP BY e.content_id"
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def _effet_suppression(present, absent, uncertain,
                       completed_at, observations):
    """Etat effectif des copies apres une suppression qualifiee.

    La preuve DELETION_COMPLETED etablit la disparition reelle des
    copies meme si la derniere observation qualifiee (inventaire
    publie) est anterieure a la suppression : aucune falsification
    des inventaires ni des observations historiques. Une observation
    qualifiee posterieure a la suppression (reapparition reelle)
    prime toujours : la cote concernée reste presente. Retourne
    (present, absent, uncertain) ajustes, ou None si aucun ajustement
    ne s'applique.
    """
    instant = _instant(completed_at)
    if instant is None:
        return None
    effective = set()
    for backend in ("LOCAL", "AMAZON"):
        observed_at = _instant(observations.get(backend))
        if observed_at is not None and observed_at <= instant:
            effective.add(backend)
    if not effective:
        # Observations posterieures a la suppression : presence
        # reelle (reapparition) — jamais effacee par la preuve.
        return None
    present_eff = present - effective
    absent_eff = (absent | effective) - present_eff - uncertain
    return present_eff, absent_eff, uncertain


def _digest_json(payload):
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _evidence_by_content(db, cache, local_evidence, remote_evidence, targets):
    grouped = {}
    for evidence in (*local_evidence, *remote_evidence):
        content_id = _content_id(
            db, cache, evidence["md5"], evidence["size"]
        )
        if content_id is None or content_id not in targets:
            continue
        grouped.setdefault(content_id, {}).setdefault(
            evidence["source"], []
        ).append(evidence["source_pk"])
    return grouped


def process_absences(
    store,
    local_evidence,
    remote_evidence,
    local_identities,
    remote_identities,
    observations=None,
):
    """Traite les preuves dans la transaction ouverte du store.

    Appelee apres les observations positives. local_identities et
    remote_identities sont les ensembles (md5, size, locator) de
    l'inventaire actuellement publie : une preuve dont l'identite
    est encore publiee au meme emplacement est superseded (reapparition)
    et ne transite jamais vers ABSENT. L'integrite des preuves deja
    consommees est verifiee inconditionnellement (empreintes) : toute
    mutation ou disparition inexpliquee refuse la publication. Une
    preuve qualifiee portant sur un contenu inconnu du patrimoine
    enregistre durablement son identite, sans presence ni observation
    physique inventees. Retourne les compteurs, les localisations
    transisionnees et le detail des arbitrages.

    observations mappe chaque backend ("LOCAL"/"AMAZON") a l'horodatage
    ISO 8601 de sa derniere observation qualifiee publiee. Sert a
    determiner l'etat effectif des copies apres une suppression
    volontaire etablie ; une observation posterieure a la suppression
    (reapparition reelle) prime toujours.
    """
    db = store.db
    ensure_schema(db)

    processed = {
        (row[0], row[1]): row[2]
        for row in db.execute(
            "SELECT source, evidence_pk, evidence_digest"
            " FROM absence_processing"
        )
    }
    current = {
        (evidence["source"], evidence["source_pk"]):
        evidence_digest(evidence)
        for evidence in (*local_evidence, *remote_evidence)
    }
    # Integrite inconditionnelle des preuves deja consommees : une
    # preuve historique mutee ou disparue inexpliquee refuse la
    # publication (rollback integral).
    for pair, stored in processed.items():
        digest = current.get(pair)
        if digest is None:
            raise ValueError(
                "Historical absence evidence vanished"
            )
        if digest != stored:
            raise ValueError(
                "Historical absence evidence mutated"
            )
    cache = {}
    outcomes = {
        "processed": 0,
        "applied": 0,
        "already_absent": 0,
        "superseded": 0,
        "no_location": 0,
    }
    transitioned = set()
    affected = set()

    for source_evidence, identities in (
        (local_evidence, local_identities),
        (remote_evidence, remote_identities),
    ):
        for evidence in source_evidence:
            pair = (evidence["source"], evidence["source_pk"])
            if pair in processed:
                continue
            content_id = _content_id(
                db, cache, evidence["md5"], evidence["size"]
            )
            if content_id is None:
                # Conservation durable de l'identite pour une preuve
                # qualifiee sur un contenu inconnu du patrimoine :
                # aucune presence actuelle ni date d'observation
                # physique n'est inventee ; premieres et dernieres
                # observations valent la date de qualification de la
                # preuve. Aucune localisation n'est creee.
                cursor = db.execute("""
                    INSERT INTO contents (
                        md5, size, reference_filename, capture_date,
                        first_seen, last_seen, desired_state
                    ) VALUES (?, ?, NULL, NULL, ?, ?, 'KEEP')
                """, (
                    evidence["md5"], evidence["size"],
                    evidence["qualified_at"], evidence["qualified_at"],
                ))
                content_id = cursor.lastrowid
                cache[(evidence["md5"], evidence["size"])] = content_id
                store.record_event(
                    content_id,
                    "CONTENT_EVIDENCE_REGISTERED",
                    {
                        "source": evidence["source"],
                        "evidence_pk": evidence["source_pk"],
                        "reason": evidence["reason"],
                        "qualified_at": evidence["qualified_at"],
                    },
                )
            outcome = "NO_HISTORICAL_LOCATION"
            identity = (
                evidence["md5"], evidence["size"],
                evidence["locator"],
            )
            if identity in identities:
                outcome = "SUPERSEDED_PRESENT"
            else:
                location = db.execute(
                    "SELECT location_id, observed_state"
                    " FROM locations"
                    " WHERE content_id=? AND backend=? AND locator=?",
                    (
                        content_id,
                        evidence["backend"],
                        evidence["locator"],
                    ),
                ).fetchone()
                if location is None:
                    outcome = "NO_HISTORICAL_LOCATION"
                elif location[1] == "ABSENT":
                    outcome = "ALREADY_ABSENT"
                else:
                    cursor = db.execute(
                        "UPDATE locations"
                        " SET observed_state='ABSENT'"
                        " WHERE location_id=? AND observed_state='PRESENT'",
                        (location[0],),
                    )
                    if cursor.rowcount != 1:
                        raise ValueError(
                            "Absence transition refused"
                        )
                    store.record_event(
                        content_id,
                        "LOCATION_ABSENT",
                        {
                            "backend": evidence["backend"],
                            "locator": evidence["locator"],
                            "reason": evidence["reason"],
                            "source": evidence["source"],
                            "evidence_pk": evidence["source_pk"],
                        },
                    )
                    outcome = "ABSENT_APPLIED"
                    transitioned.add((
                        content_id,
                        evidence["backend"],
                        evidence["locator"],
                    ))
            db.execute("""
                INSERT INTO absence_processing (
                    source, evidence_pk, evidence_digest, outcome,
                    content_id, processed_at
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (
                evidence["source"],
                evidence["source_pk"],
                evidence_digest(evidence),
                outcome,
                content_id,
                store.now(),
            ))
            outcomes["processed"] += 1
            outcomes[OUTCOME_KEYS[outcome]] += 1
            affected.add(content_id)

    arbitration_detail = _reconcile_arbitrations(
        store,
        cache,
        local_evidence,
        remote_evidence,
        affected,
        observations,
    )
    return {
        "outcomes": outcomes,
        "arbitrations": arbitration_detail,
        "transitioned": transitioned,
    }


def _cancel_linked_requests(store, content_id, arbitration_id):
    """Annule les demandes liees a un arbitrage obsolete.

    Seules les demandes PENDING_REVIEW demandees par
    HERITAGE_ARBITRATION, portant le meme contenu et une raison
    dont l'arbitration_id est un entier strict (hors booleen)
    correspondant exactement a l'arbitrage obsolete sont annulees ;
    les demandes independantes sont intactes. L'annulation desactive
    la demande : elle ne peut plus etre approuvee ni executee, et
    n'autorise jamais une suppression physique.
    """
    db = store.db
    rows = db.execute(
        "SELECT request_id, requested_by, reason FROM deletion_requests"
        " WHERE content_id=? AND status='PENDING_REVIEW'",
        (content_id,),
    ).fetchall()
    for request_id, requested_by, reason in rows:
        if requested_by != DELETION_REQUEST_BY:
            continue
        try:
            parsed = json.loads(reason)
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        linked = parsed.get("arbitration_id")
        if type(linked) is not int or linked != arbitration_id:
            continue
        db.execute(
            "UPDATE deletion_requests SET status='CANCELLED'"
            " WHERE request_id=? AND status='PENDING_REVIEW'",
            (request_id,),
        )
        store.record_event(
            content_id,
            "DELETION_REQUEST_CANCELLED",
            {
                "request_id": request_id,
                "arbitration_id": arbitration_id,
                "reason": "arbitrage obsolete",
            },
        )


def _same_functional_situation(stored_json, situation, present, absent):
    """True si la situation fonctionnelle memorisee correspond.

    Comparaison de la situation et des cotes present/absent ; les
    preuves qualifiees ne participent pas (elles peuvent etre
    renouvelees sans changer la realite fonctionnelle).
    """
    try:
        stored = json.loads(stored_json)
    except (TypeError, ValueError):
        return False
    if not isinstance(stored, dict):
        return False
    return (
        stored.get("situation") == situation
        and sorted(stored.get("present") or []) == sorted(present)
        and sorted(stored.get("absent") or []) == sorted(absent)
    )


def _decision_sides(stored_json):
    """Cotes disparus enonces par la situation memorisee.

    Retourne l'ensemble des cotes ou la decision a ete enregistree
    (LOCAL_ABSENT -> LOCAL, AMAZON_ABSENT -> AMAZON, BOTH_ABSENT ->
    les deux cotes), ou None si la situation memorisee est
    illisible.
    """
    try:
        stored = json.loads(stored_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(stored, dict):
        return None
    situation = stored.get("situation")
    if situation == "LOCAL_ABSENT":
        return {"LOCAL"}
    if situation == "AMAZON_ABSENT":
        return {"AMAZON"}
    if situation == "BOTH_ABSENT":
        return {"LOCAL", "AMAZON"}
    return None


def _reconcile_arbitrations(
    store,
    cache,
    local_evidence,
    remote_evidence,
    affected,
    observations=None,
):
    """Ouvre, reuse ou obsolete les arbitrages des contenus concernes.

    Seuls les contenus concernes par une preuve fraichement traitee ou
    portant un arbitrage non obsolete sont touches ; les autres
    contenus ne sont jamais bloques ni modifies. Une decision
    memorisee n'est reutilisee que si la situation (presence +
    preuves) est strictement inchangee. Exception D41=B : une
    decision ACCEPT_GAP est reutilisee des que la situation
    fonctionnelle (situation + cotes present/absent) est identique,
    memes si les preuves qualifiees ont ete renouvelees.
    Une decision ACCEPT_GAP memorisee n'est pas obsoletsee par la
    seule incertitude (etat UNKNOWN) tant qu'aucun de ses cotes
    disparus enregistres n'est reapparu ; une reapparition
    confirmee l'obsolette toujours.

    Une suppression volontaire etablie par preuves (demande DONE +
    DELETION_COMPLETED) ajust l'etat effectif des copies : les cotes
    dont la derniere observation qualifiee est anterieure a la
    suppression deviennent absentes, sans falsification des
    inventaires. Une observation posterieure (reapparition) prime.
    """
    db = store.db
    observations = observations or {}
    suppressions = suppressions_etablies(db)
    targets = set(affected)
    targets |= {
        row[0]
        for row in db.execute(
            "SELECT content_id FROM arbitrations"
            " WHERE status != 'OBSOLETE'"
        )
    }
    grouped = _evidence_by_content(
        db, cache, local_evidence, remote_evidence, targets
    )
    detail = {"opened": 0, "reused": 0, "obsolete": 0}

    for content_id in sorted(targets):
        present, absent, uncertain = _presence_state(
            db, content_id, set(grouped.get(content_id, {}))
        )
        suppression_applied = False
        completed_at = suppressions.get(content_id)
        if completed_at is not None:
            ajustee = _effet_suppression(
                present, absent, uncertain,
                completed_at, observations,
            )
            if ajustee is not None:
                present, absent, uncertain = ajustee
                suppression_applied = True
        situation = _situation(present, absent, uncertain)
        rows = db.execute(
            "SELECT arbitration_id, situation_key, status,"
            " decision, decided_by, situation_json"
            " FROM arbitrations"
            " WHERE content_id=? AND status != 'OBSOLETE'"
            " ORDER BY arbitration_id",
            (content_id,),
        ).fetchall()

        def obsolete(row):
            db.execute(
                "UPDATE arbitrations SET status='OBSOLETE'"
                " WHERE arbitration_id=?",
                (row[0],),
            )
            store.record_event(
                content_id,
                "ARBITRATION_OBSOLETE",
                {
                    "arbitration_id": row[0],
                    "reason": (
                        "situation modifiee ou disparition non qualifiee"
                        if situation is None
                        else "situation modifiee"
                    ),
                },
            )
            if row[3] == "REQUEST_DELETION":
                _cancel_linked_requests(
                    store, content_id, row[0]
                )
            detail["obsolete"] += 1

        if situation is None:
            # Disparition non qualifiee ou etat incertain : les
            # decisions memorisees sont obsolettees, sauf une
            # decision ACCEPT_GAP dont aucun cote disparu
            # enregistre n'est reapparu (D41=B). L'incertitude
            # n'est jamais une reapparition confirmee ; la
            # decision conservee n'est reappliquee qu'au retour
            # d'une situation qualifiee.
            retained = set()
            for row in rows:
                if row[2] != "DECIDED" or row[3] != "ACCEPT_GAP":
                    continue
                sides = _decision_sides(row[5])
                if sides is not None and sides.isdisjoint(present):
                    retained.add(row[0])
            for row in rows:
                if row[0] not in retained:
                    obsolete(row)
            continue

        payload = {
            "situation": situation,
            "present": sorted(present),
            "absent": sorted(absent),
            "evidence": {
                "LOCAL": sorted(
                    grouped.get(content_id, {}).get("LOCAL", [])
                ),
                "AMAZON": sorted(
                    grouped.get(content_id, {}).get("AMAZON", [])
                ),
            },
        }
        key = _digest_json(payload)
        if situation == "BOTH_ABSENT":
            # Disparition bilaterale qualifiee : acceptation
            # automatique, sans sollicitation utilisateur. Aucun
            # arbitrage en attente, aucune intention de
            # restauration ni demande de suppression. La decision
            # automatique n'est recreee que si la situation
            # (presence + preuves) a changee.
            auto = next(
                (row for row in rows
                 if row[1] == key and row[2] == "DECIDED"
                 and row[3] == "ACCEPT_DISAPPEARANCE"),
                None,
            )
            if auto is not None:
                for row in rows:
                    if row[0] != auto[0]:
                        obsolete(row)
                detail["reused"] += 1
                continue
            for row in rows:
                obsolete(row)
            now = store.now()
            cursor = db.execute("""
                INSERT INTO arbitrations (
                    content_id, situation, situation_key,
                    situation_json, status, decision, opened_at,
                    decided_at, decided_by, details_json
                ) VALUES (?, ?, ?, ?, 'DECIDED',
                          'ACCEPT_DISAPPEARANCE', ?, ?, ?, ?)
            """, (
                content_id,
                situation,
                key,
                json.dumps(payload, sort_keys=True,
                           separators=(",", ":")),
                now, now, AUTO_DECIDED_BY,
                json.dumps({
                    "automatic": True,
                    "rule": (
                        "SUPPRESSION_VOLONTAIRE_QUALIFIEE"
                        if suppression_applied
                        else "BOTH_ABSENT_QUALIFIED"
                    ),
                }, sort_keys=True),
            ))
            store.record_event(
                content_id,
                "ARBITRATION_DECIDED",
                {
                    "arbitration_id": cursor.lastrowid,
                    "decision": "ACCEPT_DISAPPEARANCE",
                    "decided_by": AUTO_DECIDED_BY,
                    "automatic": True,
                    "situation": situation,
                },
            )
            detail["opened"] += 1
            continue
        match = next(
            (row for row in rows if row[1] == key), None
        )
        if match is not None:
            # Situation inchangee : arbitrage PENDING maintenu ou
            # decision memorisee reusee, aucune nouvelle sollicitation.
            for row in rows:
                if row[0] != match[0]:
                    obsolete(row)
            detail["reused"] += 1
            continue
        # D41=B : preuves renouvelees mais realite fonctionnelle
        # identique. Une decision ACCEPT_GAP deja prise reste en
        # vigueur ; aucune decision des autres types n'est reutilisee
        # sur la seule base de la situation fonctionnelle.
        functional = next(
            (row for row in rows
             if row[2] == "DECIDED" and row[3] == "ACCEPT_GAP"
             and _same_functional_situation(
                 row[5], situation, present, absent)),
            None,
        )
        if functional is not None:
            for row in rows:
                if row[0] != functional[0]:
                    obsolete(row)
            detail["reused"] += 1
            continue
        for row in rows:
            obsolete(row)
        cursor = db.execute("""
            INSERT INTO arbitrations (
                content_id, situation, situation_key, situation_json,
                status, opened_at
            ) VALUES (?, ?, ?, ?, 'PENDING', ?)
        """, (
            content_id,
            situation,
            key,
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
            store.now(),
        ))
        store.record_event(
            content_id,
            "ARBITRATION_OPENED",
            {
                "arbitration_id": cursor.lastrowid,
                "situation": situation,
            },
        )
        detail["opened"] += 1

    return detail


def decide_arbitration(
    store,
    arbitration_id,
    decision,
    decided_by="humain",
):
    """Enregistre une decision d'arbitrage persistante.

    Le caller doit detenir le verrou patrimoine. La decision est
    refusee si l'arbitrage n'est plus PENDING ou si la situation a
    changee depuis son ouverture. RESTORE n'est qu'une intention ;
    REQUEST_DELETION cree une demande PENDING_REVIEW, jamais une
    autorisation d'execution physique.
    """
    if decision not in ALL_DECISIONS:
        raise ValueError("Invalid arbitration decision")
    scope = (
        nullcontext()
        if store.db.in_transaction
        else store.transaction()
    )
    with scope:
        db = store.db
        if "arbitrations" not in _table_names(db):
            raise ValueError("Heritage absence schema missing")
        row = db.execute(
            "SELECT content_id, situation, situation_json, status"
            " FROM arbitrations WHERE arbitration_id=?",
            (arbitration_id,),
        ).fetchone()
        if row is None:
            raise ValueError("Unknown arbitration")
        if row[3] != "PENDING":
            raise ValueError("Arbitration not pending")
        if decision not in SITUATION_DECISIONS[row[1]]:
            raise ValueError("Decision incompatible with situation")
        if decision == "RESTORE":
            content = db.execute(
                "SELECT desired_state FROM contents"
                " WHERE content_id=?",
                (row[0],),
            ).fetchone()
            if content is not None and content[0] == "DELETE":
                # Une intention DELETE active exclut toute
                # restauration : la decision serait incompatible avec
                # la volonte de suppression etablie.
                raise ValueError(
                    "Restore refused: active DELETE intent"
                )

        memorised = json.loads(row[2])
        evidence_sides = {
            source
            for source, pks in memorised.get("evidence", {}).items()
            if pks
        }
        present, absent, uncertain = _presence_state(
            db, row[0], evidence_sides
        )
        if uncertain:
            raise ValueError(
                "Situation uncertain since arbitration opened"
            )
        if (
            sorted(present) != memorised["present"]
            or sorted(absent) != memorised["absent"]
        ):
            raise ValueError(
                "Situation changed since arbitration opened"
            )

        now = store.now()
        db.execute("""
            UPDATE arbitrations
            SET status='DECIDED', decision=?, decided_at=?, decided_by=?
            WHERE arbitration_id=? AND status='PENDING'
        """, (decision, now, decided_by, arbitration_id))
        details = {
            "arbitration_id": arbitration_id,
            "decision": decision,
            "decided_by": decided_by,
        }
        if decision == "REQUEST_DELETION":
            if not memorised["present"]:
                raise ValueError(
                    "No remaining copy to request deletion"
                )
            remaining = memorised["present"][0]
            cursor = db.execute("""
                INSERT INTO deletion_requests (
                    content_id, status, requested_at, requested_by,
                    reason
                ) VALUES (?, 'PENDING_REVIEW', ?, ?, ?)
            """, (
                row[0],
                now,
                DELETION_REQUEST_BY,
                json.dumps({
                    "arbitration_id": arbitration_id,
                    "remaining_backend": remaining,
                    "note": (
                        "Demande de suppression de la copie restante ;"
                        " aucune execution physique autorisee"
                    ),
                }, ensure_ascii=False, sort_keys=True),
            ))
            details["deletion_request_id"] = cursor.lastrowid
        store.record_event(row[0], "ARBITRATION_DECIDED", details)

    return {
        "arbitration_id": arbitration_id,
        "status": "DECIDED",
        "decision": decision,
    }
