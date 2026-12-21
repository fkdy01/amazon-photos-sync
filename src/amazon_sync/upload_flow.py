"""Helpers partages de l'execution UPLOAD du moteur (L6-07-M01).

Collecte distante temporaire, controle de propagation apres
televersement et resolution deterministe du nom distant. Aucun
rejeu automatique, aucune assimilation d'une reponse vide a une
absence certaine : la deduplication repose sur l'inventaire
distant complet (D58=B).
"""

import time

from .full_inventory import FullInventoryManager
from .inventory_qualification import IdentityBoundClient
from .exceptions import ProtocolError, TransientError

# Cadence existante des controles de propagation (historique
# upload_photos.py) : attes bornees, jamais au-dela.
PROPAGATION_DELAYS = (0, 1, 2, 4, 8, 15, 30)

# Reprise bornee des incidents transitoires des GET de collecte
# distante (FIX06) : budget total par offset, dans le sillage de
# la boucle de pages dupliquees de FullInventoryManager.
COLLECTION_MAX_ATTEMPTS = 3

# Delai Retry-After maximum accepte avant suspension prudente :
# au-dela, l'interruption depasse le cadre transitoire autorise.
COLLECTION_RETRY_MAX_DELAY_SECONDS = 60

# Politique stricte de Retry-After partagee avec REMOTE_REFRESH.
RETRY_AFTER_MAX_SECONDS = 2147483647


def _retry_after_value(exc):

    """Delai strictement valide transporte par TransientError
    (politique REMOTE_REFRESH)."""

    value = getattr(exc, "retry_after_seconds", None)

    if type(value) is int and 0 <= value <= RETRY_AFTER_MAX_SECONDS:
        return value

    return None


class TransientCollectionClient:

    """Reprise bornee des GET de collecte distante (UPLOAD_SYNC).

    Seules les requetes search() paginees sont rejouees, au meme
    offset, sans reprise de zero. Les erreurs d'authentification et
    de coherentie (ProtocolError) sont propagees telles quelles,
    jamais rejouees ; aucune requete de creation (POST) ne passe
    par ce wrapper. Retry-After strictement valide et borne : au-
    dela, suspension propre. A l'epuisement, l'erreur transitoire
    porte le dernier offset et le nombre de tentatives pour la
    tracabilite de suspension.
    """

    def __init__(self, client, *, sleep=time.sleep):

        self.client = client
        self.sleep = sleep

    def __getattr__(self, name):

        # Delégation simple (authentification, _get, get_node...) :
        # seule search() porte une logique de reprise bornee.
        return getattr(self.client, name)

    def search(self, offset=0, limit=200):

        attempts = 0

        while True:

            attempts += 1

            try:

                return self.client.search(
                    offset=offset,
                    limit=limit,
                )

            except TransientError as exc:

                delay = _retry_after_value(exc)
                imposed = (
                    delay is None
                    and getattr(
                        exc, "retry_after_present", None
                    ) is True
                )

                if (
                    attempts >= COLLECTION_MAX_ATTEMPTS
                    or imposed
                    or (
                        delay is not None
                        and delay
                        > COLLECTION_RETRY_MAX_DELAY_SECONDS
                    )
                ):
                    # Budget de tentatives ou delai autorise
                    # depasse : suspension propre, cause originale
                    # conservee, progression de collecte tracee.
                    exc.collection_offset = offset
                    exc.collection_attempts = attempts
                    raise

                if delay is not None:
                    # Retry-After exploite et dans le cadre autorise.
                    self.sleep(delay)


def collect_remote(client, identity, staging_path, *, delay=1,
                   on_progress=None, sleep=time.sleep):
    """Collecte distante complete et temporaire (une seule par
    execution normale). Retourne les maps deduplication :
    (ids, remote, remote_names, remote_by_id). Une collecte
    incomplete est une erreur, jamais une autorisation.
    on_progress (facultatif) suit la collecte des objets Amazon
    distants ; elle reste distincte de la progression des
    televersements (F04). Les GET de collecte beneficient d'une
    reprise bornee des incidents transitoires au meme offset ;
    aucune requete de creation n'est jamais rejouee."""

    with FullInventoryManager(
        IdentityBoundClient(
            TransientCollectionClient(client, sleep=sleep),
            identity,
        ),
        staging_path,
        delay=delay,
    ) as inventory:

        state = inventory.run(on_progress=on_progress)

        if state["completed"] != 1:
            raise ProtocolError("Incomplete remote inventory")

        ids = set()
        remote = {}
        remote_names = set()
        remote_by_id = {}

        for aid, name, md5, size in inventory.db.execute(
            "SELECT amazon_id, filename, md5, size FROM assets"
        ):
            ids.add(aid)
            remote[(md5.lower(), size)] = aid
            if name:
                remote_names.add(name.casefold())
            remote_by_id[aid] = (md5.lower(), size)

    return ids, remote, remote_names, remote_by_id


def check_propagation(client, owner, ids, *, sleep=time.sleep):
    """Propagation Amazon : le compte global observe converge vers
    les objets attendus, sans objet inattendu. Reponse vide jamais
    assimilee a une preuve d'absence ; timeout = erreur transitoire."""

    for delay in PROPAGATION_DELAYS:

        if delay:
            sleep(delay)

        current = client.search(offset=0, limit=20)

        observed = current["count"]
        expected = len(ids)

        unexpected = sum(
            item.get("ownerId") != owner
            or item.get("id") not in ids
            for item in current["data"]
        )

        if unexpected:
            raise ProtocolError("Unexpected remote objects")

        if observed == expected:
            return observed

        if observed > expected:
            raise ProtocolError("Unexpected remote count")

    raise TransientError("Amazon index propagation timeout")


def resolve_remote_name(path, md5, size, remote, remote_names):
    """Nom distant utilise, avec renommage deterministe en cas de
    collision (D59=A). Retourne (nom, renommage). Jamais d'ecrasement
    d'un contenu distant."""

    name = path.name

    if name.casefold() not in remote_names:
        return name, False

    if (md5, size) in remote:
        # Le contenu est deja distant : ALREADY_PRESENT, le nom n'a
        # pas a etre cree.
        return name, False

    renamed = f"{path.stem}_{md5}{path.suffix}"

    if renamed.casefold() in remote_names:
        raise ProtocolError("Deterministic filename already occupied")

    return renamed, True
