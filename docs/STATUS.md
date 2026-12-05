# Amazon Photos Sync

## Objectif

Synchronisation bidirectionnelle entre Amazon Photos
et le patrimoine photographique local organisé par
diskoptim.

Les deux projets restent indépendants.

## Environnement

- Ubuntu
- Python 3.12.16
- uv
- httpx 0.29.0
- SQLite
- Amazon Photos France
- API Amazon non officielle

## Inventaire du 05/12/2026

- Nombre de fichiers : 74771
- Contenus MD5 distincts : 72128
- Doublons supplémentaires : 2643
- Groupes de doublons : 2640
- Volume total : 157.891 Go
- Volume unique : 150.292 Go
- Volume des doublons : 7.599 Go
- MD5 disponibles : 100 %
- Dates EXIF disponibles : 65189
- Base SQLite : 148 Mio

## Lots valides

- Lot 1 : authentification Amazon France
- Lot 2a : pagination
- Lot 2b : inventaire exhaustif
- Lot 2c : qualification des metadonnees
- Lot 2d : telechargement de neuf formats
- Lot 2e : test reproductible de 100 fichiers
- Reprise sur incident : validee sur echantillon
- Controle MD5 et taille : valide sur echantillon

## Incidents rencontres

- HTTP 401 pendant inventaire : reprise reussie.
  Cause exacte non determinee.
- HTTP 302 supplementaire pour les images :
  correction du suivi des redirections HTTPS.
- HTTP 404 sur un fichier : seconde tentative OK.

## Scripts disponibles

- src/connection_test.py
- src/inventory.py
- src/analyze_inventory.py
- src/validate_download.py
- src/validate_download100.py

## Regles de securite

- Aucune suppression automatique.
- Ne jamais afficher ou versionner les cookies.
- Verifier taille et MD5 apres transfert.
- Ne jamais transmettre les cookies au CDN.
- Ne pas modifier directement la base diskoptim.
- Privilegier les operations idempotentes.
- Simuler les operations de synchronisation
  avant execution.

## Prochaines etapes

1. Qualification upload Amazon.
2. Industrialisation du client Python.
3. Gestion des sessions et des erreurs.
4. Inventaire incremental.
5. Tests automatises reproductibles.
6. Contrat interface diskoptim.
7. Reconciliation des patrimoines.
8. Synchronisation bidirectionnelle.
9. Automatisation systemd.

## Cloture du POC - 05/12/2026

### Telechargement
- 9 formats valides.
- Echantillon reproductible de 100 fichiers.
- 99/100 au premier passage.
- 100/100 apres reprise.
- Aucune erreur d'integrite.

### Upload
- Endpoint europeen valide.
- HTTP 201 Created.
- JPEG de test de 13153 octets.
- Indexation asynchrone Amazon.
- Taille et MD5 conformes.

### Roundtrip
- Upload puis download.
- Egalite binaire stricte validee.

### Idempotence
- Detection du fichier deja present.
- Aucun second POST necessaire.
- Validation limitee au fichier temoin.

### Conclusion
Faisabilite technique bidirectionnelle demontree.

### Risques residuels
- API Amazon non officielle.
- Expiration des sessions et erreurs HTTP 401.
- Erreurs HTTP 404 transitoires.
- Coherence de la pagination sur inventaire actif.
- Upload massif non encore qualifie.
- Inventaire incremental non implemente.
- Absence de garantie de service de l'API.

### Prochaine version
V0.1 : industrialisation du connecteur Amazon.
