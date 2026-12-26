# Politique de protection du patrimoine photographique

## Principes non negociables

1. Aucune suppression physique automatique.
2. Aucune propagation automatique des suppressions.
3. Conservation permanente des contenus connus.
4. Revue humaine obligatoire pour toute disparition
   unilaterale (copie locale ou copie Amazon absente) ou
   non qualifiee ; application des le premier contenu
   disparu concerne, sans seuil minimal.
5. La disparition bilaterale qualifiee (copies locales et
   Amazon absentes, preuves d'absence persistantes et
   inventaires qualifies) est actee par une decision
   humaine explicite et tracee (ACCEPT_DISAPPEARANCE),
   ensuite appliquee et comptabilisee (ACCEPTED_DISAPPEARANCE)
   sans restauration ni revue ulterieure ; cette actation
   ne supprime jamais physiquement aucun contenu.
6. Conservation des decisions humaines et de leur historique.
7. Une absence dans un inventaire incomplet ne constitue
   jamais une preuve de suppression.
8. Une erreur technique ne constitue jamais une suppression.
9. Verification des autres copies locales avant de
   conclure a une disparition.
10. Initialisation et sauvegarde du referentiel patrimonial
    avant toute purge des inventaires techniques.

## Referentiel patrimonial

Base SQLite : data/heritage.db

Identification des contenus : MD5 + taille.

Les entrees patrimoniales ne sont jamais supprimees,
meme apres validation humaine d'une disparition.

## Etats patrimoniaux

- PRESENT
- SUSPECTED_MISSING
- MISSING_PENDING_REVIEW
- RECOVERED
- LOSS_ACCEPTED

## Mode de fonctionnement

Dry-run par defaut.
Blocage des operations sur les contenus non qualifies.
Validation humaine tracee et persistante.
Aucune acceptation silencieuse d'une perte : seule une
decision humaine explicite peut acter une disparition
bilaterale qualifiee ; aucune suppression physique
automatique n'est jamais autorisee.
