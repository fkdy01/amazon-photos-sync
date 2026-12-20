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

## L6-05-P02-M03 - Console d'enregistrement des arbitrages

- src/decide_arbitrations_console.py : CLI sans argument,
  entree JSON stricte sur stdin (<= 64 Kio), un document JSON
  sur stdout (<= 4 Kio), progression JSONL bornee sur stderr.
- Enregistre des decisions individuelles ou groupees (1 a 100
  arbitrages) via la logique metier M02 existante
  (heritage_absence.decide_arbitration, HeritageStore) ;
  decided_by jamais fourni par le client.
- Decisions humaines autorisées : RESTORE (intention seule),
  ACCEPT_GAP, REQUEST_DELETION (demande PENDING_REVIEW seule,
  confirmation explicite exigee) pour LOCAL_ABSENT et
  AMAZON_ABSENT ; BOTH_ABSENT refuse (acceptation automatique
  conservee). Aucune operation physique, aucun appel reseau.
- Transaction unique BEGIN IMMEDIATE pour le groupe entier,
  rollback integral au moindre echec ; sauvegarde coherence
  via l'API Backup precedant toute ecriture ; base heritage
  absente jamais initialisee silencieusement ; schema heritage
  reste en version 2 (table additive arbitration_idempotency).
- Idempotence : meme cle et meme requete (empreinte canonique
  sha256) -> resultat enregistre restitue (outcome REPLAYED)
  sans nouvelle ecriture ; le resultat enregistre est valide
  strictement avant restitution (structure, nombre, selection,
  decisions, statuts DECIDED, aucun champ inattendu), toute
  incoherence -> HERITAGE_INCONSISTENT ; meme cle et requete
  differente -> refus IDEMPOTENCY_CONFLICT.
  La selection est independante de l'ordre. Le rejeu restitue
  les identifiants dans l'ordre de la premiere execution.
- Fraicheur du patrimoine : sous les verrous et avant toute
  nouvelle decision, la derniere actualisation (refresh_history)
  doit correspondre aux dernieres generations qualifiees de
  local.db et amazon.db (local_scan_id, amazon_publication_id,
  statistiques locales, erreurs et identites controlees selon
  refresh_heritage_console) ; horodatages invalides ou perimes
  ou patrimoine plus ancien -> HERITAGE_SOURCE_STALE ; sources
  absentes, illisibles ou incompatibles ->
  ENGINE_PRECONDITION_FAILED ; aucune actualisation automatique
  des inventaires ; un rejeu authentique reste possible meme
  apres evolution des inventaires.
- Sauvegardes : consultation d'idempotence en lecture seule
  sous les verrous avant toute sauvegarde ; un rejeu authentique
  ou une collision de cle ne produit aucune sauvegarde ; toute
  nouvelle decision dispose d'une sauvegarde coherence verifiee
  prealable ; backup_verified est vrai uniquement lorsqu'une
  sauvegarde verifiee precede la reponse (faux pour REPLAYED).
- Codes retour : 0 si OK, 1 si FAIL ; codes d'erreur fermes :
  ENGINE_BUSY, ENGINE_PRECONDITION_FAILED,
  HERITAGE_SOURCE_STALE,
  ARBITRATION_REQUEST_INVALID, ARBITRATION_CONFIRMATION_REQUIRED,
  ARBITRATION_STATE_CONFLICT, ARBITRATION_SITUATION_FORBIDDEN,
  IDEMPOTENCY_CONFLICT, HERITAGE_BACKUP_FAILED,
  HERITAGE_INCONSISTENT, ENGINE_RESULT_UNKNOWN.
- Entrees : decision chainee strictement, identifiants bornes
  1..2^63-1 (capacite SQLite), imbrication JSON limitee a une
  profondeur de 8, protections existantes conservees.
- Tests : tests/test_decide_arbitrations_console.py (bases
  synthetiques temporaires uniquement).

## L6-05-M01 - Arbitrages patrimoniaux au plan de synchronisation

- plan_generator.py : le rapprochement accepte un mapping
  identite -> decision d'arbitrage deja filtre par l'appelant
  (build_plan arbitrations=None = comportement strictement
  historique). Priorites finales : protections absolues
  (REVIEW_DELETION, REVIEW_INVALID_CONTENT), COMMON, contradictions
  de journaux (REVIEW_UPLOAD), puis decisions applicables :
  RESTORE (D42=A) transforme la revue de disparition unilaterale en
  transfert (LOCAL_ABSENT -> DOWNLOAD, AMAZON_ABSENT -> UPLOAD) ;
  ACCEPT_GAP (D40=A) acte l'ecart (ACCEPTED_GAP) ;
  ACCEPT_DISAPPEARANCE (D41=B) acte la disparition bilaterale
  qualifiee (ACCEPTED_DISAPPEARANCE), sans restauration.
- Nouvelles actions ACCEPTED_GAP et ACCEPTED_DISAPPEARANCE :
  comptabilisees dans compteurs, volumes et total, exclues du CSV
  (CSV_EXCLUDED = COMMON + ces deux actions).
- heritage_absence.py (D41=B) : une decision DECIDED ACCEPT_GAP est
  reutilisee des que la situation fonctionnelle (situation + cotes
  present/absent) est identique, memes si les preuves qualifiees
  sont renouvelees ; reapparition -> obsolescence, inversion de
  cote -> nouvel arbitrage, passage en BOTH_ABSENT -> acceptation
  automatique. L'etat incertain (UNKNOWN) n'obsolete pas a lui seul
  une decision ACCEPT_GAP dont aucun cote disparu enregistre n'est
  reapparu ; la decision conservee n'est appliquee au plan qu'a une
  situation patrimoniale qualifiee. Les autres decisions ne sont
  jamais reutilisees sur la seule base de la situation fonctionnelle.
- plan_sync_console.py : charge les arbitrages DECIDED applicables
  (applicabilite determinee par le cote de la decision enregistree
  confronte a l'observation courante, ligne la plus recente par
  identite faisant foi) ; REQUEST_DELETION n'est
  jamais transmis (circuit REVIEW_DELETION seul competent) ;
  table arbitrations absente = aucun arbitrage ; base illisible =
  PLAN_HERITAGE_INCONSISTENT. Contrat terminal inchange (version
  1, commande uv run python -u src/plan_sync_console.py sans
  argument, meme liste fermee d'erreurs) ; interface_contracts.json
  declare PLAN_SYNC: 1.
- Empreinte metier version 3 : la collection triee "arbitrations"
  (md5, size, decision) rejoint le payload canonique, independante
  des preuves qualifiees ; verifiable cote console.
- Tests : tests/test_plan_sync_console.py (gen 037-039, console
  037-044) et tests/test_heritage_absence.py (328-332), fixtures
  synthetiques temporaires uniquement.

## M01 — Progression réelle des opérations moteur (2026-12-20)

- Canal JSONL stderr de REMOTE_REFRESH et LOCAL_REFRESH : nouveaux
  événements intermédiaires `{"phase", "status": "progress",
  "processed", "total"}` ; `total=null` lorsque le total est inconnu
  (scan local : aucun scan supplémentaire n'est lancé pour l'obtenir).
  Compteurs locaux additionnels : `cached`, `hashed`, `errors`.
- Compteurs réels réutilisés après traitement effectif des objets :
  collecte distante (`FullInventoryManager.run`, y compris la
  validation de reprise), qualification distante
  (`RemoteRevalidator.validate` via `qualify`, total connu) et scan
  local (`LocalInventoryManager.run`).
- Cadence : environ une émission toutes les 5 secondes
  (`amazon_sync/progress.py`, `ProgressGate`) ; la première
  progression observée ancre la fenêtre sans émission, donc un
  traitement rapide n'émet aucun événement intermédiaire.
- Budget : limite cumulée de 64 Kio toujours garantie ; une réserve
  de 2048 octets (`PROGRESS_RESERVE_BYTES`) est réservée aux
  événements de fin de phase (`started`/`ok`/`failed`).
- Non-régression : callbacks optionnels (`on_progress`) et non
  bloquants ; appelants historiques inchangés ; aucune progression
  n'est une preuve de qualification ou de réussite ; résultats
  terminaux et contrats (version 1) inchangés.
- B1 (post-revue) : isolation des exceptions des callbacks de
  progression via le helper mutualisé `notify_progress`
  (`amazon_sync/progress.py`) ; une exception levée par le callback
  facultatif est capturée et n'interrompt pas le traitement métier,
  sans jamais masquer une exception métier.
- Tests : `tests/test_progress.py` (données synthétiques
  uniquement ; 19 tests dont 6 pour l'isolation B1).
