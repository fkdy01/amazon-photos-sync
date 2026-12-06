# Politique de protection du patrimoine photographique

## Principes non negociables

1. Aucune suppression physique automatique.
2. Aucune propagation automatique des suppressions.
3. Conservation permanente des contenus connus.
4. Validation humaine obligatoire pour toute
   disparition simultanee des copies locales et Amazon.
5. Application de cette regle des le premier
   contenu disparu, sans seuil minimal.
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
Aucune acceptation automatique d'une perte.
