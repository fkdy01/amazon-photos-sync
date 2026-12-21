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


def collect_remote(client, identity, staging_path, *, delay=1,
                   on_progress=None):
    """Collecte distante complete et temporaire (une seule par
    execution normale). Retourne les maps deduplication :
    (ids, remote, remote_names, remote_by_id). Une collecte
    incomplete est une erreur, jamais une autorisation.
    on_progress (facultatif) suit la collecte des objets Amazon
    distants ; elle reste distincte de la progression des
    televersements (F04)."""

    with FullInventoryManager(
        IdentityBoundClient(client, identity),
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
