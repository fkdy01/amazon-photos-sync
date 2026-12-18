"""Logique de generation de plan de synchronisation.

Extraite de src/plan_sync.py (L6-05-M01-01) : ce module est
importable et testable sans effet de bord. Il n'effectue aucune
entree/sortie, ne lit aucune configuration, aucune base de donnees
et ne cree aucun fichier. Les regles de rapprochement, le périmètre
photographique, l'identite MD5 normalise + taille, la
deduplication et la priorite absolue des protections DELETE et des
demandes actives sont conserves a l'identique.

Regles de classification (priorite decroissante) :

1. REVIEW_DELETION : contenu protege (desired_state DELETE ou
   demande de suppression active). Jamais candidat a un transfert.
2. REVIEW_INVALID_CONTENT : contenu photographique de taille nulle.
   Jamais UPLOAD ni DOWNLOAD ; le patrimoine n'est pas modifie.
3. COMMON : observe localement et sur Amazon. Comptabilise mais
   jamais ecrit dans le CSV.
4. Journal d'uploads principal : entree confirmee (DONE ou
   ALREADY_PRESENT) et journal pilote absent ou egalement confirme
   -> REINDEX_UPLOAD (reconciliation, pas un nouvel upload) ; tout
   etat incertain, interrompu, en cours, non terminal ou
   contradictoire -> REVIEW_UPLOAD (revue conservatrice).
5. Journal pilote : entree confirmee -> REINDEX_UPLOAD_PILOT ; sinon
   REVIEW_UPLOAD_PILOT.
6. REVIEW_FORMAT : identite presente hors perimetre photographique
   sur au moins un support.
7. REVIEW_MISSING_BOTH : contenu historiquement connu, observe sur
   aucun support.
8. UPLOAD / REVIEW_MISSING_AMAZON selon la connaissance historique
   du support Amazon ; DOWNLOAD / REVIEW_MISSING_LOCAL selon la
   connaissance historique du support local.

Une seule action par identite ; en cas d'etats contradictoires, la
revue la plus conservatrice est choisie.

Mode qualifie (qualified_journals=True, L6-05-M01-V2 B3) : deux
journaux confirmes portant des identifiants Amazon non vides et
differents -> REVIEW_UPLOAD ; un contenu deja observe sur Amazon et
absent du local n'est jamais reindexes : un journal confirme
(principal ou pilote, symetrie) attestant un historique local ->
REVIEW_MISSING_LOCAL, journal incertain -> REVIEW_UPLOAD. Sans
journal, la classification rejoint les regles historiques (conflit
de format REVIEW_FORMAT inclus). Le mode historique
(qualified_journals=False) conserve strictement le comportement de
src/plan_sync.py.

Mode historique : review_invalid_content=False reproduit
exactement le comportement de src/plan_sync.py (le contenu de taille
nulle y reste UPLOAD/DOWNLOAD/... selon la regle historique).

Arbitrage patrimonial (L6-05-M01, decisions D40/D41/D42) : les
decisions applicable (mapping identite -> decision fourni par
l'appelant) intervenant apres les protections absolues :

- RESTORE (D42=A) : la revue de disparition unilaterale devient un
  transfert (LOCAL_ABSENT -> DOWNLOAD, AMAZON_ABSENT -> UPLOAD). Le
  RESTORE ne contourne jamais REVIEW_DELETION, REVIEW_INVALID_CONTENT
  ni une contradiction de journaux (REVIEW_UPLOAD).
- ACCEPT_GAP (D40=A) : l'ecart unilaterale est acte (ACCEPTED_GAP) ;
  comptabilise, jamais ecrit dans le CSV.
- ACCEPT_DISAPPEARANCE (D41=B) : la disparition bilaterale est
  acceptee (ACCEPTED_DISAPPEARANCE), sans restauration ni revue.

Les actions ACCEPTED_GAP et ACCEPTED_DISAPPEARANCE rejoignent COMMON
au-dela du CSV (CSV_EXCLUDED) : elles alimentent compteurs et volumes
de la synthese uniquement.
"""

import csv
import hashlib
import io
import json

from collections import Counter


PLAN_COLUMNS = (
    "action", "md5", "size",
    "filename", "capture_date",
    "local_path", "amazon_id",
)
CSV_DELIMITER = ";"

CONFIRMED_UPLOAD_STATUSES = frozenset({"DONE", "ALREADY_PRESENT"})

REVIEW_DELETION = "REVIEW_DELETION"
REVIEW_INVALID_CONTENT = "REVIEW_INVALID_CONTENT"
COMMON = "COMMON"
REINDEX_UPLOAD = "REINDEX_UPLOAD"
REVIEW_UPLOAD = "REVIEW_UPLOAD"
REINDEX_UPLOAD_PILOT = "REINDEX_UPLOAD_PILOT"
REVIEW_UPLOAD_PILOT = "REVIEW_UPLOAD_PILOT"
REVIEW_FORMAT = "REVIEW_FORMAT"
REVIEW_MISSING_BOTH = "REVIEW_MISSING_BOTH"
UPLOAD = "UPLOAD"
REVIEW_MISSING_AMAZON = "REVIEW_MISSING_AMAZON"
DOWNLOAD = "DOWNLOAD"
REVIEW_MISSING_LOCAL = "REVIEW_MISSING_LOCAL"
ACCEPTED_GAP = "ACCEPTED_GAP"
ACCEPTED_DISAPPEARANCE = "ACCEPTED_DISAPPEARANCE"

ACTIONS = frozenset({
    REVIEW_DELETION, REVIEW_INVALID_CONTENT, COMMON,
    REINDEX_UPLOAD, REVIEW_UPLOAD,
    REINDEX_UPLOAD_PILOT, REVIEW_UPLOAD_PILOT,
    REVIEW_FORMAT, REVIEW_MISSING_BOTH,
    UPLOAD, REVIEW_MISSING_AMAZON,
    DOWNLOAD, REVIEW_MISSING_LOCAL,
    ACCEPTED_GAP, ACCEPTED_DISAPPEARANCE,
})

# Actions comptabilisees dans la synthese mais jamais ecrites dans
# le CSV : COMMON (deja present des deux cotes) et les ecarts
# acceptes par arbitrage patrimonial (D40=A).
CSV_EXCLUDED = frozenset({
    COMMON, ACCEPTED_GAP, ACCEPTED_DISAPPEARANCE,
})

CSV_ACTIONS = ACTIONS - CSV_EXCLUDED

BUSINESS_FINGERPRINT_VERSION = 3


def identity_key(row):
    """Identite metier : MD5 normalise en minuscules + taille."""
    return row["md5"].lower(), row["size"]


def _confirmed(upload):
    return (
        upload is not None
        and upload["status"] in CONFIRMED_UPLOAD_STATUSES
    )


def _arbitrated(arbitration, situation):
    """Action decoulant d'une decision d'arbitrage applicable.

    Seules des decisions deja filtrees par l'appelant (statut
    DECIDED, non obsoletes, situation concordant avec l'observation
    courante) sont transmises. RESTORE transforme la revue de
    disparition unilaterale en transfert (D42=A) ; ACCEPT_GAP
    acte l'ecart accepte (D40=A) ; toute autre valeur (dont
    REQUEST_DELETION, geree par REVIEW_DELETION) laisse la regle
    historique s'appliquer.
    """
    if arbitration == "ACCEPT_GAP":
        return ACCEPTED_GAP
    if arbitration == "RESTORE":
        return DOWNLOAD if situation == "LOCAL_ABSENT" else UPLOAD
    return None


def classify(
    identity,
    local,
    remote,
    history,
    local_other,
    remote_other,
    main_upload=None,
    pilot_upload=None,
    review_invalid_content=True,
    qualified_journals=False,
    arbitration=None,
):
    """Action unique pour une identite donnee ; None si absente."""
    if history is not None and (
        history["desired_state"] == "DELETE"
        or history["pending_deletion"]
    ):
        return REVIEW_DELETION
    if review_invalid_content and identity[1] == 0:
        return REVIEW_INVALID_CONTENT
    if local is not None and remote is not None:
        return COMMON
    if qualified_journals:
        # Deux journaux confirmes avec identifiants Amazon differs :
        # contradiction, revue conservatrice.
        if (
            _confirmed(main_upload)
            and _confirmed(pilot_upload)
            and main_upload["amazon_id"]
            and pilot_upload["amazon_id"]
            and main_upload["amazon_id"] != pilot_upload["amazon_id"]
        ):
            return REVIEW_UPLOAD
        if remote is not None and (
            main_upload is not None or pilot_upload is not None
        ):
            # Contenu deja observe sur Amazon et absent du local :
            # jamais de reindexation d'un upload deja observe.
            confirmed_main = _confirmed(main_upload)
            confirmed_pilot = _confirmed(pilot_upload)
            if confirmed_main or confirmed_pilot:
                # Journal confirme (principal ou pilote) attestant
                # un historique local ; un journal incertain en face
                # reste une contradiction.
                if (
                    main_upload is None or confirmed_main
                ) and (pilot_upload is None or confirmed_pilot):
                    # D42=A / D40=A : une decision applicable ne
                    # contourne jamais une contradiction de journaux
                    # (REVIEW_UPLOAD ci-dessus), mais resout la
                    # revue REVIEW_MISSING_LOCAL quand la
                    # disparition locale est confirmee par le
                    # journal. Une identite hors perimetre
                    # photographique ne recoit aucune action
                    # d'arbitrage : REVIEW_FORMAT n'est jamais
                    # contourne.
                    if (
                        identity in local_other
                        or identity in remote_other
                    ):
                        return REVIEW_MISSING_LOCAL
                    return (
                        _arbitrated(arbitration, "LOCAL_ABSENT")
                        or REVIEW_MISSING_LOCAL
                    )
                return REVIEW_UPLOAD
            # Journaux incertains : revue conservatrice.
            return REVIEW_UPLOAD
        # Sans journal, la classification rejoint les regles
        # historiques : conflit de format (REVIEW_FORMAT) puis
        # connaissance patrimoniale (REVIEW_MISSING_LOCAL /
        # DOWNLOAD).
    if main_upload is not None:
        if _confirmed(main_upload) and (
            pilot_upload is None or _confirmed(pilot_upload)
        ):
            return REINDEX_UPLOAD
        return REVIEW_UPLOAD
    if pilot_upload is not None:
        return (
            REINDEX_UPLOAD_PILOT
            if _confirmed(pilot_upload)
            else REVIEW_UPLOAD_PILOT
        )
    if identity in local_other or identity in remote_other:
        return REVIEW_FORMAT
    if local is None and remote is None:
        if arbitration == "ACCEPT_DISAPPEARANCE":
            # Disparition bilaterale qualifiee acceptee
            # automatiquement (D41=B) : aucune restauration, aucune
            # revue, comptabilisee seulement.
            return ACCEPTED_DISAPPEARANCE
        return REVIEW_MISSING_BOTH
    if local is not None:
        arbitrated = _arbitrated(arbitration, "AMAZON_ABSENT")
        if arbitrated is not None:
            return arbitrated
        return (
            REVIEW_MISSING_AMAZON
            if history is not None and history["known_amazon"]
            else UPLOAD
        )
    arbitrated = _arbitrated(arbitration, "LOCAL_ABSENT")
    if arbitrated is not None:
        return arbitrated
    return (
        REVIEW_MISSING_LOCAL
        if history is not None and history["known_local"]
        else DOWNLOAD
    )


def build_plan(
    local,
    remote,
    history,
    local_other=(),
    remote_other=(),
    main_uploads=None,
    pilot_uploads=None,
    is_photo=None,
    review_invalid_content=True,
    qualified_journals=False,
    arbitrations=None,
):
    """Rapprochement complet ; entrees CSV, compteurs et volumes.

    local / remote / history : mapping identite -> ligne source.
    local_other / remote_other : ensembles d'identites hors
    perimetre photographique. main_uploads / pilot_uploads :
    mapping identite -> ligne de journal d'uploads (absent = None).
    is_photo : predicat optionnel sur reference_filename pour le
    perimetre des identites purement historiques. qualified_journals
    active les regles de contradiction des journaux du mode qualifie.
    arbitrations : mapping identite -> decision applicable
    (RESTORE, ACCEPT_GAP ou ACCEPT_DISAPPEARANCE), deja filtree par
    l'appelant ; absent = comportement strictement historique.
    """
    local_other = set(local_other)
    remote_other = set(remote_other)
    main_uploads = main_uploads or {}
    pilot_uploads = pilot_uploads or {}

    keys = set(local) | set(remote)
    for identity, row in history.items():
        if is_photo is not None and not is_photo(
            row["reference_filename"]
        ):
            continue
        if (
            identity not in local_other
            and identity not in remote_other
        ):
            keys.add(identity)

    counts = Counter()
    volumes = Counter()
    entries = []

    for identity in sorted(keys):
        local_row = local.get(identity)
        remote_row = remote.get(identity)
        history_row = history.get(identity)
        main_row = main_uploads.get(identity)
        pilot_row = pilot_uploads.get(identity)

        action = classify(
            identity,
            local_row,
            remote_row,
            history_row,
            local_other,
            remote_other,
            main_row,
            pilot_row,
            review_invalid_content=review_invalid_content,
            qualified_journals=qualified_journals,
            arbitration=(
                arbitrations.get(identity)
                if arbitrations else None
            ),
        )
        counts[action] += 1
        volumes[action] += identity[1]
        if action in CSV_EXCLUDED:
            continue

        source = local_row or remote_row
        amazon_id = (
            remote_row["amazon_id"] if remote_row
            else main_row["amazon_id"] if main_row
            else pilot_row["amazon_id"] if pilot_row
            else ""
        )
        entries.append({
            "action": action,
            "md5": identity[0],
            "size": identity[1],
            "filename": (
                source["filename"] if source
                else history_row["reference_filename"]
            ),
            "capture_date": (
                source["capture_date"] if source
                else history_row["capture_date"]
            ),
            "local_path": local_row["path"] if local_row else "",
            "amazon_id": amazon_id or "",
        })

    return {
        "entries": entries,
        "counts": counts,
        "volumes": volumes,
        "total": len(keys),
    }


def render_csv(entries):
    """CSV integral : en-tete, sept colonnes, point-virgule, CRLF."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=CSV_DELIMITER)
    writer.writerow(PLAN_COLUMNS)
    for entry in entries:
        writer.writerow([entry[column] for column in PLAN_COLUMNS])
    return buffer.getvalue()


def plan_digest(csv_bytes):
    """SHA-256 des octets exacts du CSV publicie."""
    return hashlib.sha256(csv_bytes).hexdigest()


def business_fingerprint(
    protected,
    locations,
    uploads_main,
    uploads_pilot,
    heritage=(),
    scope=None,
    arbitrations=(),
):
    """Empreinte SHA-256 des entrees metier independantes des
    generations de source.

    Calcul reproductible (verification cote console possible) :
    payload JSON canonique des collections triees, serialise
    avec json.dumps(payload, ensure_ascii=True, sort_keys=True,
    separators=(",", ":")), puis SHA-256 des octets UTF-8.

    - protected : (md5, size, kind), kind dans DELETE_STATE ou
      DELETION_REQUEST ;
    - locations : (md5, size, backend, locator, observed_state) ;
    - uploads_main / uploads_pilot : (md5, size, status, amazon_id) ;
    - heritage : (md5, size, reference_filename, capture_date), une
      entree par identite patrimoniale ;
    - scope : {"root": str|null, "directories": [...] trie,
      "extensions": [...] trie et normalisees en minuscules}.
    - arbitrations : (md5, size, decision), une entree par decision
      patrimoniale applicable au plan ; les preuves qualifiees ne
      font pas partie de l'empreinte.

    Une valeur absente est serializee null ; une chaine vide reste
    une chaine vide : les deux sont distincts.
    """
    scope = scope or {}
    payload = {
        "version": BUSINESS_FINGERPRINT_VERSION,
        "protected": sorted(
            [list(item) for item in protected]
        ),
        "locations": sorted(
            [list(item) for item in locations]
        ),
        "uploads_main": sorted(
            [list(item) for item in uploads_main]
        ),
        "uploads_pilot": sorted(
            [list(item) for item in uploads_pilot]
        ),
        "heritage": sorted(
            [list(item) for item in heritage]
        ),
        "scope": {
            "root": scope.get("root"),
            "directories": sorted(scope.get("directories") or []),
            "extensions": sorted(scope.get("extensions") or []),
        },
        "arbitrations": sorted(
            [list(item) for item in arbitrations]
        ),
    }
    blob = json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()
