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
- DOWNLOAD_SYNC_PLAN_REFUSED lors de la recette R01 (2026-12-20) : le
  contrôle des volumes du manifeste itérait sur les comptages
  (`recount.items()`) au lieu des volumes (`volumes.items()`) ;
  corrigé dans 441aac9 avec deux tests de non-régression.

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

## L6-06-M01 — Moteur de téléchargement qualifié (2026-12-20)

- download_flow.py : extraction du parcours de téléchargement de
  `download_photos.py` sans changement de comportement (vérification
  du montage, contrôle de nom de fichier, cache MD5 obligatoire,
  scan, classement chronologique D52, publication avec détection
  `already_present`, contrôle des objets distants) ;
  `download_photos.py` importe ce module, comportement préservé.
- download_sync_console.py : console `DOWNLOAD_SYNC` (contrat
  version 1, `uv run python -u src/download_sync_console.py` sans
  argument) n'exécutant que les actions DOWNLOAD d'un plan de
  synchronisation immuable qualifié.
  - Contrat : stdin JSON strict ≤ 64 Kio, champs exacts
    {plan_id, plan_digest, mode, confirmed_count, confirmed_bytes,
    confirm} (+ content{md5, size} en mode unit) ; stdout JSON
    unique ≤ 4 Kio à 15 champs ; stderr JSONL ≤ 64 Kio (phases
    qualification/download/summary, progression cadencée
    ProgressGate, réserve de 2048 octets pour la fin de phase).
  - Qualification : pointeur ≤ 4 Kio, manifeste ≤ 64 Kio, CSV ≤
    64 Mio ; digests et fraîcheur vérifiés ; qualifications PLAN_SYNC
    réutilisées (générations, empreinte métier version 3 avec
    arbitrages et protections, périmètre photo confirmé) ; toute
    divergence -> refus qualifié, jamais de téléchargement partiel
    non qualifié.
  - Verrous : ordre fixe inventory -> local -> heritage -> upload ->
    download (`.lock` dans data/) ; occupation -> ENGINE_BUSY.
  - D52=A : classement chronologique, nommage et gestion des
    collisions existants conservés (download_flow).
  - D53=A : modes unit (contenu confirmé unique) et batch (toutes
    les actions DOWNLOAD sélectionnées).
  - D54=A : seuls les échecs isolés autorisés permettent la
    poursuite du lot (objet introuvable -> item failed, nom de
    fichier invalide -> item refused) ; toute incohérence des
    métadonnées ou de l'intégrité suspend le lot
    (DOWNLOAD_SYNC_SUSPENDED), de même qu'un incident de session,
    d'identité, de stockage ou technique non qualifié ; aucun rejeu
    automatique.
  - D55=A : aucune actualisation locale/patrimoniale ni régénération
    de plan ; les inventaires et le patrimoine ne sont pas mutés.
  - Liste fermée d'erreurs : ENGINE_BUSY,
    ENGINE_PRECONDITION_FAILED, LOCAL_DISK_UNAVAILABLE,
    DOWNLOAD_SYNC_REQUEST_INVALID,
    DOWNLOAD_SYNC_CONFIRMATION_REQUIRED,
    DOWNLOAD_SYNC_PLAN_REFUSED, PLAN_SOURCE_STALE,
    PLAN_SOURCE_INCONSISTENT, PLAN_HERITAGE_INCONSISTENT,
    DOWNLOAD_SYNC_SUSPENDED, DOWNLOAD_SYNC_INCOMPLETE,
    ENGINE_RESULT_UNKNOWN.
  - Traçabilité : journal privé `data/download-sync.log` (JSONL,
    0600, ajout seul) ; authentification navigateurs réels
    headless=False ; empreinte de compte confrontée à l'ancre
    `data/account-identity.json` (0600 exigé).
- interface_contracts.json : `DOWNLOAD_SYNC: 1` déclaré.
- Tests : tests/test_download_sync_console.py (25 cas, bases
  synthétiques temporaires uniquement) ; suite complète 706 PASS.

## L6-06-M01-V2 — Corrections de revue indépendante (2026-12-20)

- B1 — Qualification effective du plan : sous les verrous, le
  résultat métier attendu est recalculé en mémoire avec les
  fonctions communes de PLAN_SYNC (`build_plan` + `render_csv` +
  `plan_digest`) et comparé au plan publié : digest CSV attendu,
  compteurs d'actions et volumes (stricts), références des
  generations sourcees, cohérence de l'identifiant du plan avec son
  digest. Les éléments variables d'une nouvelle génération
  (generated_at, expires_at, identifiant complet) ne sont jamais
  comparés ; aucun nouveau plan n'est publié ; divergence ->
  DOWNLOAD_SYNC_PLAN_REFUSED avant toute ouverture de session
  Amazon. Test 002b réécrit (2 mutations paramétrées, digests
  100 % cohérents : DOWNLOAD->UPLOAD et
  REVIEW_MISSING_BOTH->DOWNLOAD) : refus attendu, aucune instance
  client, aucune publication.
- B2 — Cohérence des résultats partiels : `AuthenticationError`
  interceptée pendant `client.download` ; erreurs d'ouverture et de
  fermeture du contexte `BrowserDownloadClient` qualifiées
  (`_suspension_reason`) ; compteurs des opérations déjà réalisées
  conservés en cas d'incident ; issue `already_present` de
  `publish_photo` comptée ; invariante
  selected = downloaded + already_present + refused + failed +
  unprocessed garantie ; `transferred_bytes` = octets
  effectivement téléchargés et vérifiés (téléchargements du lot et
  publications déjà présentes après vérification réelle), jamais
  les octets du pré-scan local ; événement terminal de la phase
  download portant les compteurs finaux du rapport (y compris
  après suspension ou échec partiel). Tests 017 (authentification
  interrompue après un premier téléchargement réussi), 018
  (erreur d'intégrité pendant le téléchargement), 019
  (already_present à la publication), 020/021 (ouverture/fermeture
  du contexte client).
- B3 — Protection du stockage : avant tout appel Amazon nécessitant
  un transfert, `_check_storage` vérifie le montage attendu en
  lecture-écriture (sonde d'écriture dans le périmètre photo),
  réutilise `PhysicalInventoryAdapter` (identité physique du
  disque, répertoires, montages imbriqués) et refuse par erreur
  normalisée LOCAL_DISK_UNAVAILABLE ; `_check_scope` confronte le
  périmètre réellement utilisé au périmètre qualifié ; contrôles
  préservés avant publication (download_flow inchangé). Test 022
  (périmètre non inscriptible : aucune session Amazon ouverte).
- B4 — Journal de transfert : chaque contenu déjà présent est
  tracé individuellement (item already_present /
  physically_present) même sans session Amazon ; `_append_log`
  refuse par OSError un journal existant non régulier, symbolique
  (O_NOFOLLOW) ou insuffisamment protégé (fstat : fichier régulier,
  permissions 0600 exigées, y compris sur fichier préexistant) ;
  échec de traçabilité -> suspension prudente avec conservation du
  bilan (run_start/run_end/item) ; aucune base de données ajoutée.
  Test 023 paramétré (0644, lien symbolique, répertoire) ; test 005
  étendu (entrées de journal).
- Qualification : tests ciblés et suite complète Pytest moteur,
  `git diff --check` propre ; aucune modification de
  browser_upload.py / upload_photos.py ; aucun appel Amazon, aucun
  téléchargement réel, aucun commit.

## L6-06 — Qualification réelle et clôture de DOWNLOAD_SYNC (2026-12-20)

Révision de référence : `441aac9` ; console associée : `bad2a90`.

- Qualification automatisée : 718 tests Pytest PASS ;
  `git diff --check` propre.
- Qualification réelle du 2026-12-20 :
  - R01 (job `b2523abe4e8c40a38aa4dddc5b8626d2`) : SUCCEEDED ;
    1 téléchargement, 1 855 073 octets, 20,2 secondes ; MD5 et taille
    vérifiés indépendamment sur disque ; classement 2026-12, source
    EXIF ; journal moteur conforme.
  - FIX01 : incident initial `DOWNLOAD_SYNC_PLAN_REFUSED`
    (Manifest volumes inconsistent) sur R01 ; cause : itération sur
    `recount.items()` au lieu de `volumes.items()` dans
    `download_sync_console.py::_qualify_manifest` pour le contrôle des
    volumes du manifeste (un contenu compté à 1 pour un volume de
    0 octet : REVIEW_INVALID_CONTENT) ; correction d'une ligne publiée
    dans `441aac9` avec deux tests de non-régression (plan valide
    mixte DOWNLOAD + REVIEW_INVALID_CONTENT de 0 octet ; refus
    conservé d'un volume manifeste sous-évalué) ; correctif validé sur
    données réelles.
  - R02 (job `c5a76db0351b4ed28e07aafba382ef15`) : SUCCEEDED ;
    55 sélectionnés, 54 téléchargés, 1 déjà présent ; 70 165 076
    octets transférés ; 82,3 secondes ; aucun refus, échec ou contenu
    non traité ; progression réelle, débit, ETA et exclusivité observés
    dans l'IHM console.
  - R03 : plan
    `20261220T210258301198Z-223b2b086358ebef`
    (digest `223b2b086358ebef9e5f466a74b285919c2fa90b1d51baca47580559dcf2a2c6`)
    avec DOWNLOAD 0 ; état final : local unique 75 359, Amazon unique
    75 358, commun 75 358, Amazon only 0, local only 1 (contenu
    invalide de zéro octet) ; volumes local et Amazon
    148 369 813 463 octets chacun ; patrimoine 75 366 contenus ;
    ACCEPTED_DISAPPEARANCE 7, REVIEW_INVALID_CONTENT 1 ; convergence
    affichée 100 %, valeur exacte 99,99867 % ; aucune suppression
    réalisée ; inventaires non qualifiés pour les absences.
- Arbitrages D52=A, D53=A, D54=A et D55=A appliqués et inchangés ;
  aucune suppression réelle (interdite hors L8 qualifié).
- Point non bloquant côté moteur : précision des diagnostics de refus.
- Reprise suivante : synchronisation montante réelle (L6-07) — contrat
  à définir par revue humaine avant tout développement ; non engagé.

## L6-07-M01 — Moteur d'upload synchronisation montante (2026-12-21)

Révision de référence : `c045252` ; travaux non commités, patch
cumulatif attendu hors dépôt.

- Périmètre D56=B (qualifications A01/A02) : formats
  photographiques `.jpg`, `.jpeg`, `.png`, `.gif`, `.heic` ;
  plafond 25 000 000 octets ; aucune vidéo. Constantes uniques
  `SUPPORTED_UPLOAD_EXTENSIONS` et `MAX_UPLOAD_BYTES` dans
  `browser_upload.py`, partagées par le moteur et la console ;
  signatures PNG/GIF/HEIC vérifiées avant envoi ; le traitement
  ponctuel `--resolve-409` de l'historique n'est pas réintroduit.
- upload_flow.py (nouveau) : helpers partagés — collecte distante
  complète temporaire (une seule par exécution normale, D58=B),
  contrôles de propagation existants après chaque téléversement
  effectif (D61=A, cadence 0/1/2/4/8/15/30 s), résolution
  déterministe du nom distant avec renommage `stem_md5.ext` en cas
  de collision, jamais d'écrasement (D59=A).
- upload_store.py : migration additive `remote_name` (colonne
  TEXT, bases existantes préservées) ; `finish(..., remote_name)`.
- upload_manager.py : `process(task, *, remote_name=None)` ; sans
  remote_name, appel client compatible historique. Checkpoint
  avant POST, vérification distante `get_node` après POST, état
  UNCERTAIN jamais rejoué automatiquement conservés.
- upload_photos.py (historique) : `--resolve-409` et bloc codé en
  dur supprimés ; intégration propre des modifications historiques
  (D57=A) ; garde incertaine `store.uncertain()` conservée.
- upload_sync_console.py (nouveau) : console `UPLOAD_SYNC`
  (contrat version 1, sans argument) n'exécutant que les actions
  UPLOAD de taille strictement positive d'un plan immuable
  qualifié.
  - Contrat : stdin JSON strict ≤ 64 Kio, champs exacts
    {plan_id, plan_digest, mode, confirmed_count, confirmed_bytes,
    confirm} (+ content{md5, size} en mode unit, D60=A) ; stdout
    JSON unique ≤ 4 Kio à 16 champs (dont uncertain_count) ;
    stderr JSONL ≤ 64 Kio (phases qualification/upload/summary).
    status OK uniquement si refused, failed, uncertain et
    unprocessed valent tous zéro.
  - Qualification : réutilisation intégrale de PLAN_SYNC
    (pointeur, manifeste, CSV, générations, empreinte métier,
    journaux d'uploads en lecture seule) ; recalcul en mémoire du
    résultat métier attendu ; l'empreinte est calculée une seule
    fois sous verrous avant toute écriture — les écritures dans
    uploads.db ne invalident pas le lot en cours mais rendent tout
    plan antérieur non réutilisable.
  - Intégrité locale : taille et MD5 revérifiés avant tout enqueue
    et avant tout POST ; fichier modifié entre qualification et
    lecture = échec isolé tracé, jamais un autre contenu envoyé.
  - Contrôle distant : inventaire complet temporaire (D58=B),
    identité du compte confrontée à l'ancre, objets déjà publiés
    devant rester présents, collecte insuffisante = suspension ;
    contenu déjà distant revifié par `get_node`, jamais re-envoyé.
  - Verrous : inventory -> local -> heritage -> upload (pas de
    download.lock).
  - Liste fermée d'erreurs : ENGINE_BUSY,
    ENGINE_PRECONDITION_FAILED, LOCAL_DISK_UNAVAILABLE,
    UPLOAD_SYNC_REQUEST_INVALID,
    UPLOAD_SYNC_CONFIRMATION_REQUIRED, UPLOAD_SYNC_PLAN_REFUSED,
    PLAN_SOURCE_STALE, PLAN_SOURCE_INCONSISTENT,
    PLAN_HERITAGE_INCONSISTENT, UPLOAD_SYNC_SUSPENDED,
    UPLOAD_SYNC_INCOMPLETE, ENGINE_RESULT_UNKNOWN.
  - Traçabilité : journal privé `data/upload-sync.log` (JSONL,
    0600, ajout seul), une entrée par exécution et par contenu ;
    aucun chemin absolu journalisé.
- download_sync_console.py : `_SyncProgress.report` accepte un
  paramètre `phase` rétrocompatible (aucun changement de
  comportement DOWNLOAD_SYNC).
- interface_contracts.json : `UPLOAD_SYNC: 1` déclaré.
- Tests : tests/test_upload_sync_console.py (17 cas),
  tests/test_browser_upload.py (14 cas), 3 cas ajoutés dans
  tests/test_upload_manager.py ; suites 100 % synthétiques
  temporaires, aucun appel Amazon. Suite complète 752 PASS ;
  `git diff --check` propre.
- Non fait (volontaire) : aucun upload réel, aucune recette réelle
  (proposition à valider par revue humaine), aucune modification
  des bases operationnelles, aucun commit.

## L6-07-M01-FIX01 — Corrections de revue indépendante (2026-12-21)

Corrections ciblées des anomalies F01 à F04 ; aucun refactoring,
aucun appel Amazon, aucune base opérationnelle modifiée.

- F01 — Intégrité avant POST (bloquant) : l'identité confirmée est
  transmise explicitement au client
  (`BrowserUploadClient.upload(..., expected_md5, expected_size)`) ;
  les octets réellement lus sont comparés à cette identité avant
  tout POST, divergence = `IntegrityError` sans emission.
  `UploadStore.enqueue(..., expected_md5, expected_size)` refuse
  toute insertion d'une identité divergente. `UploadManager`
  transmet l'identité de la tâche et qualifie le refus pré-POST en
  FAILED (aucune création distante possible) ; contrôles de montage
  et de chemin préservés. Tests : véritable client navigateur avec
  HTTP simulé (tests 46-49 niveau moteur, deux cas navigateur),
  reproduction indépendante modification pendant lookup = ZERO POST.
- F02 — Cohérence du bilan (bloquant) : dans `_execute`, un état
  non concluant (PENDING) suspend sans être compté comme terminé
  (il reste `unprocessed`) ; l'écriture établie DONE est
  comptabilisée et tracée avant les vérifications post-DONE
  (get_node, propagation), une suspension ultérieure ne masque
  plus le bilan ; `AuthenticationError` après le checkpoint
  UPLOADING relit le journal et compte la création potentielle non
  confirmée comme incertaine avant suspension. Invariante
  selected = uploaded + already_present + refused + failed +
  uncertain + unprocessed garantie sur chaque chemin. Tests 015
  (PENDING), 016 (erreur post-DONE), 017 (authentification après
  checkpoint).
- F03 — Protections historiques : `validate_match(task, item,
  owner=None)` vérifie le propriétaire du nœud distant avant toute
  conclusion DONE/ALREADY_PRESENT (owner absent = compatibilité
  historique) ; garde `store.uncertain()` réintroduite dans la
  console après `recover()` (blocage historique des nouvelles
  écritures, test 018) ; les états UNCERTAIN conservent le nom
  distant prévu (`finish(..., remote_name)`, test 47).
- F04 — Progression collecte distante : `upload_flow.collect_remote`
  réutilise le callback `on_progress` de
  `FullInventoryManager.run()` ; la console émet une phase
  `remote_inventory` distincte de la phase `upload`, sans mélange
  des objets Amazon collectés avec les fichiers à transférer
  (test 019).
- Tests : 11 cas ajoutés (5 console, 4 moteur, 2 navigateur) ;
  suite complète 763 PASS ; `git diff --check` propre.

## L6-07-M01-FIX02 — Corrections finales ciblées (2026-12-21)

Corrections finales validées par revue indépendante ; FIX01
préserve tel quel. Aucun appel Amazon, aucun transfert réel,
aucune base opérationnelle modifiée.

1. Protection du fichier source (bloquant) : la validation du
   chemin est rapprochée de la lecture effective, avant tout POST.
   `BrowserUploadClient.upload` lit la source via
   `os.open(..., O_NOFOLLOW)` + `fstat` : liens symboliques et
   fichiers non réguliers refusés (`IntegrityError`, qualifiée en
   FAILED sans POST par `UploadManager`) ; lecture bornée à
   `MAX_UPLOAD_BYTES + 1` (aucune surallocation pour les fichiers
   volumineux, le contrôle de taille existant rejette tout
   dépassement). `UploadManager` revalide la source (régulier, non
   lien) après le lookup distant et avant le checkpoint durable.
   `local_file_matches` de la console refuse les liens symboliques.
   Contrôles de montage et de périmètre physique (répertoires
   parents, `check_mount`, `PhysicalInventoryAdapter`) préservés.
   Tests : reproduction indépendante fichier remplacé par lien
   symbolique à contenu identique pendant le lookup = ZERO POST
   (véritable client navigateur avec HTTP simulé, plus cas moteur
   test 50, cas fichier non régulier).
2. Vérifications complémentaires : `lookup()` de la console
   vérifie que l'identifiant retourné par `get_node` correspond
   exactement à celui demandé (sinon `ProtocolError` → REVIEW_
   REQUIRED, jamais de conclusion sur un nœud non confirmé) ;
   `UploadStore.start_upload(tid, remote_name=None)` persiste le
   nom distant prévu au checkpoint durable avant le POST (test 51 :
   survie à un crash, `recover()` → UNCERTAIN avec traçabilité).
   Compatibilité historique conservée : appel antérieur
   `start_upload(tid)` inchangé ; appelants réels d'`UploadManager`
   (`upload_photos.py`, `upload_photo_pilot.py`, console) vérifiés,
   aucune modification nécessaire.
- Tests : 4 cas ajoutés (2 navigateur, 2 moteur) ; suite complète
  767 PASS ; `git diff --check` propre.

## L6-07-M01-FIX03 — Finalisation de la protection du chemin (2026-12-21)

FIX02 validé sauf un scénario reproduit indépendamment :
`O_NOFOLLOW` ne protège que le dernier composant ; un répertoire
parent remplacé par un lien symbolique (cible à mêmes MD5 et
taille) laissait passer 1 POST et DONE. Correction minimale,
aucun autre comportement modifié ; aucun appel Amazon, aucun
commit/push.

- `browser_upload._open_source(path)` : ouverture sécurisée sans
  suivre aucun lien symbolique — chaque composant est ouvert par
  openat depuis le descripteur du précédent (`O_DIRECTORY` pour les
  répertoires parents, `O_NOFOLLOW` partout), avant tout POST.
  Toute divergence (lien, disparition, droit refusé) est un refus
  (`IntegrityError` → FAILED sans création distante possible).
- Qualification du montage préservée (`check_mount`, périmètre
  physique) ; lecture bornée à `MAX_UPLOAD_BYTES + 1` et contrôles
  MD5/taille conservés tels quels.
- Tests : reproduction indépendante — remplacement du répertoire
  parent pendant le lookup distant avec le véritable
  `BrowserUploadClient` et HTTP simulé = ZERO POST (moteur test 52,
  cas navigateur `test_upload_parent_symlink_refuse_zero_post`) ;
  cas nominal préservé (`test_upload_chemin_nominal_preserve`).
- Tests : 3 cas ajoutés (1 moteur, 2 navigateur) ; suite complète
  770 PASS ; `git diff --check` propre.

## L6-07-M01-FIX03-B — Correction de fuite de descripteurs (2026-12-21)

FIX03 validé fonctionnellement ; correction strictement limitée à
`_open_source()` dans `browser_upload.py`, aucun autre comportement
modifié. Fuite reproduite indépendamment : 100
ouvertures/fermetures de fichiers laissaient des descripteurs de
répertoires ouverts.

- `_open_source(path)` : chaque descripteur de répertoire est fermé
  dès que le suivant est ouvert ; le dernier descripteur de
  répertoire est fermé via `finally`, en cas de succès comme
  d'erreur. Seul le descripteur du fichier final revient à
  l'appelant.
- Tests de non-fuite sur 100 ouvertures via `/proc/self/fd` : cas
  nominal et cas d'erreur (parent devenu lien symbolique) ; les
  deux tests échouent sur le code pré-correction (fuite démontrée)
  et PASS sur le code corrigé.
- Tests ciblés (browser + moteur) : 44 PASS ; suite complète
  772 PASS ; `git diff --check` propre. Aucun commit ni push.

## L8-01 — Planification lecture seule, tranche suppression BOTH (2026-12-22)

Premiere tranche metier de suppression bilaterale demandee
explicitement : preparation et revalidation d'une selection exacte
sur fixtures uniquement. Aucune suppression (même opérationnelle),
aucun test reel, aucun accès production, aucune nouvelle
rétention, aucun commit/push.

- Nouveau module moteur minimal `src/deletion_plan.py`, sans CLI :
  `build_deletion_plan(data, config_path, content_ids)` et
  `revalidate_deletion_plan(data, config_path, plan)`.
- Reutilisation des mécanismes existants : qualification locale et
  distante (`refresh_heritage_console`), qualifications de
  génération et cohérence patrimoine V2 (`plan_sync_console`),
  digest canonique (`inventory_qualification`), verrous moteur.
  Seule une erreur SQLite brute sur base corrompue est encadrée
  localement (refus à code fermé), l'existant n'est pas modifié.
- Sélection explicite : 1 à 100 content_id entiers positifs, sans
  doublon. Plan canonique stable (sans horloge murale) avec
  générations, contenu/copies toutes (LOCAL en chemins relatifs,
  AMAZON par identifiant), portée BOTH et digest ; revalidation
  stricte avant future confirmation/exécution.
- Refus : contenu inconnu ou non observé, identité douteuse,
  localisation UNKNOWN ou non corroborée par les observations,
  inventaire périmé, non qualifié, incomplet ou non publié, base
  illisible.
- Tests `tests/test_deletion_plan.py` (fixtures synthétiques,
  réutilisation des helpers de `test_plan_sync_console`) :
  20 PASS avec `timeout --kill-after=5s 45s .venv/bin/python
  -m pytest -q -p no:cacheprovider tests/test_deletion_plan.py`.
  Hash des trois bases inchangé après planification.
- Limites : pas d'exécution ni de confirmation (lots suivants),
  pas de circuit de connecteur distant, pas de copie/quarantaine/
  rétention (décision utilisateur attendue), revalidation à faire
  relire par Desktop avant toute qualification de jalon.

Prochaine action unique : faire examiner et relancer les tests par
Desktop pour qualification du jalon L8-01.

## L8-01-FIX01/02 — Revue Desktop : desired_state et plan mal formé (2026-12-22)

Deux corrections bornées sur `src/deletion_plan.py`, sans périmètre
supplémentaire, sans commit.

- F1 : chaque entrée du plan porte désormais le `desired_state`
  patrimonial (KEEP/DELETE) du contenu, inclus dans le payload et
  le digest canonique ; un changement d'état après aperçu fait
  refuser la revalidation (PLAN_STALE). Aucune mutation de
  `desired_state` et aucune nouvelle politique de suppression.
  Un `desired_state` hors KEEP/DELETE est refusé (identité
  patrimoniale douteuse).
- F2 : `revalidate_deletion_plan` refuse un plan mal formé
  (plan non dict, entries non liste ou vide, entrée non dict,
  content_id manquant/invalide/booléen) par ConsoleFailure
  PLAN_STALE, jamais par KeyError/TypeError.
- Tests : 31 PASS (dont 1 nouveau test de changement
  d'`desired_state` et 10 cas de plan mal formé) via
  `timeout --kill-after=5s 45s .venv/bin/python -m pytest -q -p
  no:cacheprovider tests/test_deletion_plan.py`.
- Décision utilisateur consignée : aucune copie de récupération,
  de quarantaine ni de rétention supplémentaire n'est demandée
  pour cette tranche ; la suppression effective BOTH, avec
  confirmation, vérification, traçabilité et anti-restauration,
  reste soumise à autorisation explicite-specificque et n'est pas
  opérationnelle dans L8-01.

Prochaine action unique : qualification Desktop du jalon L8-01
corrigé.

Qualification Desktop L8-01 (2026-12-22) : 31 tests ciblés PASS,
suite moteur hors ligne 814 PASS en 9,56 s, diff propre. Deux tours Qwen4
avec routage vérifié (session `01a29de5-03ca-7522-b1dc-468dac6fffd9`).
La suppression physique n’est pas implémentée. Aucune opération réelle.
Prêt pour validation humaine ; suite : arbitrage sur la suppression Amazon
(corbeille native ou effacement définitif), puis exécution et vérification BOTH.

## L8-02 — Moteur d'exécution BOTH hors ligne (2026-12-22)

Direction retenue par l'utilisateur : corbeille native Amazon et
suppression locale effective. Cette tranche ne met en oeuvre que le
flux d'exécution testable hors ligne, sans aucune invocation réelle.

- `src/deletion_execution.py` : `execute_deletion(data, config_path,
  plan, confirmed, confirmed_digest, trash)`. Confirmation stricte
  (booléen réel + digest exact) avant toute mutation ; revalidation du
  plan L8-01 sous verrous moteur conservés jusqu'à la fin (factorisation
  minimale de `deletion_plan` : `acquire_locks`, `collect_sources`,
  `generations_of`, `assemble_plan`, `entries_for` — comportement L8-01
  inchangé) ; plan consommé (demande EXECUTING/DONE pour ce digest)
  refusé PLAN_STALE, sans rejeu automatique.
- Avant toute suppression : sauvegarde patrimoine vérifiée à l'image
  des opérations moteur existantes, puis intention DELETE
  (`desired_state`) et demande `deletion_requests` EXECUTING avec digest
  du plan, en transaction commise. HeritageStore V2 réutilisé, aucune
  migration ; bases d'inventaire jamais modifiées.
- Amazon d'abord via l'interface corbeille injectée (aucune route HTTP
  inventée, aucune erreur d'adaptateur jamais brute) : identité distante
  exacte vérifiée avant chaque appel, retrait de galerie confirmé après
  corbeille. Local ensuite : montage et périmètre canoniques, lstat
  fichier régulier (symlinks refusés), MD5+taille recalculés
  immédiatement avant suppression via `dir_fd` du parent protégé
  (`O_DIRECTORY|O_NOFOLLOW`, identité vérifiée près de l'unlink),
  absence confirmée. Aucune suppression locale tant que les copies
  distantes visées ne sont pas prouvées retirées.
- Résultat DONE seulement si toutes copies vérifiées ; premier échec ou
  ambiguïté : reste suspendu, demandes EXECUTING clôturées FAILED avec
  events (`DELETION_INTENT_RECORDED`, `DELETION_AMAZON_TRASHED`,
  `DELETION_LOCAL_REMOVED`, `DELETION_SUSPENDED`, `DELETION_FAILED`,
  `DELETION_COMPLETED`), tombstones conservés, pas de rollback, pas de
  purge, pas de remise en galerie, pas de rejeu. Rapports sans chemins
  absolus.
- Tests : 42 PASS (31 L8-01 + 11 L8-02) avec `timeout --kill-after=5s
  45s .venv/bin/python -m pytest -q -p no:cacheprovider
  tests/test_deletion_plan.py tests/test_deletion_execution.py`.
  Couverture : DONE toutes copies vérifiées (hash inventaires inchangés,
  sauvegarde présente, anti-restauration), confirmation incorrecte =
  zéro appel/effacement, plan périmé et plan consommé refusés, échec
  distant conserve le local, galerie non confirmée, identité changée
  entre qualification et suppression refusée, partiel multi-copies
  traçable (symlink refusé, cible intacte, suspension tracée).
- Limites : pas de connecteur distant réel (protocole corbeille non
  prouvé), pas de CLI tant que le connecteur n'est pas qualifié, aucune
  copie/quarantaine/rétention supplémentaire, aucune suppression réelle
  autorisée dans cette tranche ; pas de commit/push.

Prochaine action unique : qualification Desktop du jalon L8-02.

## L8-02-FIX01 — Revue ciblée F1/F2/F3, aucun ajout hors lot (2026-12-22)

Corrections bornées de la revue Desktop, dans `src/deletion_execution.py`
et ses tests uniquement ; aucun ajout fonctionnel hors lot, pas de CLI,
pas d'appel réseau ni de données réelles (fixtures seules).

- F1 — `_trash_remote` : le contrat corbeille injecté expose désormais
  `identity(amazon_id)` (identité distante fraîche normalisée
  (md5 minuscule, taille) ou None). Vérification ID exact + MD5 +
  taille juste avant chaque `move_to_trash` ; divergence, identité
  inconnue ou erreur de lecture : zéro action (aucune corbeille, aucun
  local), échec normalisé phase AMAZON. Preuve de sortie de galerie
  conservée via `in_gallery` strictement False. `FakeTrash` et tests
  actualisés (helper `make_trash`), nouveau test paramétré divergence /
  erreur / identité absente.
- F2 — `_remove_local` : plus aucun symlink suivi dans aucun composant,
  au modèle `_open_source` de `browser_upload.py` (`_openat_chain` :
  chaque composant parent ouvert par `dir_fd` avec
  `O_DIRECTORY|O_NOFOLLOW`, fichier via `os.open` `dir_fd`
  `O_NOFOLLOW`) ; hash MD5 et taille par descripteur (`_fd_digest`) ;
  stat final non suivie et comparaison dev/inode/taille/mtime juste
  avant l'unlink `dir_fd` ; absence vérifiée dans ce même parent ;
  erreurs `OSError` et montage (`check_mount`) normalisées
  `ConsoleFailure`, aucun chemin absolu dans le rapport. Tests ajoutés :
  parent symlink vers cible synthétique même contenu (cible protégée),
  fichier remplacé proche unlink (cible protégée, phase LOCAL).
- F3 — Rejeu refusé pour un digest déjà FAILED (pas seulement
  EXECUTING/DONE) ; `plan.get("entries")` sans KeyError (plan mal formé
  ou entries absents : refus PLAN_STALE, testé) ; `HeritageStore`
  ouvert `migrate=False` ; statut DONE enregistré par contenu dès que
  toutes ses copies sont vérifiées (event `DELETION_COMPLETED` par
  contenu), les suivants suspendus puis FAILED seulement ; résultat
  partiel exact par copie (`amazon_trashed` incrémenté copie à copie,
  phase explicite) ; tombstones et événements conservés. Test ajouté :
  deux contenus premier DONE second FAILED puis rejeu FAILED refusé
  avec zéro action.
- Tests : 52 PASS (31 L8-01 + 21 L8-02) avec `timeout --kill-after=5s
  45s .venv/bin/python -m pytest -q -p no:cacheprovider
  tests/test_deletion_plan.py tests/test_deletion_execution.py`.
  Aucun timeout, aucune erreur.
- Limites inchangées : pas de connecteur distant réel, pas de CLI,
  aucune suppression réelle autorisée dans cette tranche ; pas de
  commit/push.

Prochaine action unique : qualification Desktop du jalon L8-02-FIX01.

Qualification Desktop L8-02-FIX01 : 835 tests moteur PASS en 9,71 s
(52 nouveaux tests plan/exécution inclus), diff propre. Arbitrage utilisateur :
corbeille native Amazon et suppression locale effective. Moteur testable
avec adaptateur corbeille simulé ; pas de connecteur Amazon réel validé.
Aucun effacement de photo utilisateur et aucune publication. La prochaine
étape indispensable est la qualification de l'opération corbeille distante
sur un témoin synthétique explicitement autorisé, puis vérification BOTH.
Témoin candidat R01 : MD5 9e27f20b3e122d07cf47a70e7ad0169a, 36228 octets,
content_id 75648 ; lecture seule des bases publiées : une copie locale et
une Amazon, état KEEP. Confirmation spécifique et revalidation avant action.

## L8-03 — Connecteur corbeille native BrowserTrashClient (2026-12-22)

Preuve Desktop sur le seul temoin 75648 deja autorise : PATCH
https://www.amazon.fr/drive/v1/trash, corps exact
{recurse:"true",op:"add",conflictResolution:"RENAME",value:[ID],
resourceVersion:"V2",ContentType:"JSON"}, HTTP 202 ; puis GET
/nodes/{ID} avec meme id, MD5, taille, kind FILE, status TRASH.
Tranche moteur hors ligne : adaptateur sur protocole observe,
aucun test reel, aucune suppression, aucun reseau, aucun commit.

- Nouveau module `src/amazon_sync/browser_trash.py` :
  `BrowserTrashClient(BrowserDownloadClient)` sur la session
  browser existante (headers, GET /nodes/{ID} reutilisees).
  Reutilise `load_anchor`, `read_identity`, `fingerprint`.
- `identity(amazon_id)` : controle compte/owner via ancre puis
  GET du noeud ; tuple (md5 minuscule, taille) uniquement si id,
  ownerId, kind FILE et status AVAILABLE exacts ; None si deja
  TRASH ; erreur sur identite/kind/statut inattendu. L'ID
  qualifie (id, owner, md5, taille) est memorise.
- `move_to_trash(amazon_id)` : n'accepte que l'ID fraichement
  qualifie (sinon erreur, zero PATCH) ; un seul PATCH fetch meme
  origin, corps observe exact, headers session existants,
  max_redirects=0 ; 202 accepte comme attente de preuve (200/204
  si cohérent) ; 401/403, 404, 429/5xx, tout autre code : erreur
  normalisee, jamais de retry POST/PATCH ; second PATCH refuse.
- `in_gallery(amazon_id)` : GET /nodes/{ID} avec id/owner/md5/
  taille identiques au qualifie ; False uniquement sur status
  TRASH exact ; si AVAILABLE, lectures de confirmation bornees
  (3 lectures) puis erreur ; statut inattendu, 404, auth, 429 :
  erreur, local conserve. Le 202 seul ne donne jamais False.
- Tests `tests/test_browser_trash.py` (28 mocks, aucun reseau) :
  202 suivi TRASH => False ; 202 sans TRASH jamais False ;
  identite/owner divergents => zero PATCH ; codes d'erreur =>
  un seul appel, aucun retry ; payload a un seul ID exact ;
  refus sans qualification fraiche.
- Test cible : 49 PASS (28 L8-03 + 21 L8-02) avec
  `timeout --kill-after=5s 45s .venv/bin/python -m pytest -q
  -p no:cacheprovider tests/test_browser_trash.py
  tests/test_deletion_execution.py`. Aucun timeout.
- Limites : connecteur non encore qualifie en reel (aucune
  session, aucun compte, aucune suppression) ; pas de CLI, pas
  d'integration dans une console tant que Desktop n'a pas
  qualify le jalon ; polling borne sans backoff exponentiel.

Prochaine action unique : qualification Desktop du jalon L8-03.

## L8-03-FIX01 — Corrections liees a la preuve réelle (2026-12-22)

Deux corrections strictement liees a la capture Reelle Desktop,
sans refactoring ni nouveau comportement.

- PATCH : envoi `data=body` (objet JSON dict, ce que Playwright
  propage avec content-type application/json, comme la capture
  de l'interface) au lieu de `json.dumps` (chaine sans
  content-type) ; headers session existants inchanges, aucun
  header explicite ajoute. Tests adaptees : payload verifie
  comme objet dict exact, un seul ID dans `value`.
- Tentative consommee AVANT envoi : `patched` marque des la
  validation de qualification, avant le fetch ; exception
  transport, code non 2xx (429, auth, 404, autre) ou succes
  consomment la meme qualification. Un second move_to_trash sur
  la meme qualification refuse sans aucune requête. Tests :
  exception Playwright -> TransientError puis refus sans
  fetch additionnel ; 429 idem ; second PATCH apres 202 refuse
  (deja couvre).
- identity : type MIME image exige (le temoin 75648 etait
  FILE image/jpeg) ; contentType absent ou non image/* :
  ProtocolError, aucune qualification. MD5 : validation
  existante conservée (hex minuscule 32 caractere), aucune
  normalisation supplementaire introduite.
- Tests : 52 PASS (31 L8-03 + 21 L8-02) avec
  `timeout --kill-after=5s 45s .venv/bin/python -m pytest -q
  -p no:cacheprovider tests/test_browser_trash.py
  tests/test_deletion_execution.py`. Aucun timeout. Aucun acces
  production, aucune connexion, aucune mutation reelle.
- Limites inchangees : connecteur non qualifie en reel, pas de
  CLI, pas d'integration console.

Prochaine action unique : qualification Desktop du jalon
L8-03-FIX01.

## L8 — Recette réelle R01 témoin 75648 — 2026-12-22

Autorisation explicite utilisateur : seul JPEG synthétique content_id 75648,
MD5 `9e27f20b3e122d07cf47a70e7ad0169a`, 36228 octets, corbeille Amazon et
suppression locale effective. Plan `0c85874771de045cb67ca098d1f6c9db5be9c8470a115b57a6274e95e80fb96d`
qualifié : scan 13, publication 8, patrimoine refresh 10, exactement une
copie de chaque côté, compte Amazon ancré, fichier local MD5/ taille vérifiés.

- Protocole natif observé lors de requêtes mutantes interceptées et bloquées :
  PATCH `/drive/v1/trash` avec value contenant uniquement l'identifiant du
  témoin, op add, recurse true, resourceVersion V2, conflictResolution RENAME.
- Une seule requête PATCH réelle, réponse 202 ; l'exécuteur a suspendu car
  l'adaptateur de recette attendait 200/204. Aucun rejeu. Local conservé.
- Vérification indépendante GET : même ID, MD5, taille, status TRASH.
  Reprise manuelle ciblée de la phase locale déjà explicitement autorisée,
  sous verrous et après revalidation du plan, identité, montage, état DELETE :
  suppression locale effective et absence vérifiée. Aucune seconde mutation
  distante. Patrimoine : demande DONE, desired_state DELETE, une demande pour
  le digest, historique intention/échec/retiré Amazon/retiré local/terminé.
  quick_check patrimoine et sauvegarde OK ; sauvegarde antérieure KEEP.
- Connecteur L8-03 finalisé par Qwen4 : 202 accepté puis lecture TRASH exacte
  obligatoire ; JSON natif, compte/identité, aucun retry même ambigu. Suite
  moteur offline finale 866 PASS en 9,46 s. Le connecteur final n'a pas été
  rejoué sur un autre témoin. Pas encore de CLI/console pour ce flux.
- Verdict : résultat métier réel du témoin PASS, parcours initial de bout en
  bout interrompu puis achevé avec reprise explicite. Inventaires publiés
  non actualisés à cette étape. Aucune autre suppression autorisée ou exécutée.
  Aucun commit/push. Prochaine action : validation du résultat réel puis
  intégration du connecteur au parcours normal de la console.

## L8-04-M01 — CLI DELETION_SYNC, preview/execute (2026-12-22)

Recette temoin 75648 validée par l'utilisateur ; aucune nouvelle
suppression réelle n'est autorisée ni exécutée dans cette tranche.
Intégration CLI minimaliste, sans commit/push.

- Nouveau `src/deletion_sync_console.py`, operation DELETION_SYNC,
  contrat version 1, deux modes dans un seul script :
  - `preview` : `{mode, content_ids}` (1..100 IDs, validation fine
    par le moteur L8-01) ; renvoie le plan qualifie, canonique et
    immuable (sans horloge murale) dans le rapport stdout.
  - `execute` : `{mode, plan, plan_digest, scope, confirm}` ; plan
    exactement le plan du preview, digest SHA-256 exact, scope
    strictement BOTH, confirmation booléenne strictement vraie.
    Toute confirmation absente ou non conforme : refus avant toute
    action (DELETION_REQUEST_INVALID /
    DELETION_CONFIRMATION_REQUIRED), aucune session ouverte.
- Réutilisation existante sans modification des moteurs :
  `deletion_plan.build_deletion_plan`, `deletion_execution
  .execute_deletion` (revalidation fraîche sous verrous moteur,
  sauvegarde patrimoine, pas de retry), `BrowserTrashClient`
  (connecteur L8-03, `headless=False`, ancre de compte
  `data/account-identity.json` exigée avant ouverture de session,
  sinon ENGINE_PRECONDITION_FAILED). Conventions CLI lues sur
  `download_sync_console.py` et `decide_arbitrations_console.py` :
  stdin JSON strict borné 64 Kio, rapport stdout JSON unique typé
  borné 64 Kio (le plan tenu en stdout dépasse la limite 4 Kio des
  autres consoles), progression stderr JSONL `_Progress` bornée,
  code retour 0 OK / 1 FAIL, arguments inattendus refusés.
- Rapport typé : version, operation, status, mode, plan_id,
  plan_digest, selected_count, trashed_count, removed_count,
  failed_count, plan (preview seulement), results (execute
  seulement), finished_at, error_code. Liste fermée d'erreurs :
  ENGINE_BUSY, ENGINE_PRECONDITION_FAILED,
  DELETION_REQUEST_INVALID,
  DELETION_CONFIRMATION_REQUIRED, DELETION_PLAN_SELECTION_INVALID,
  DELETION_PLAN_CONTENT_REFUSED, DELETION_PLAN_STALE,
  DELETION_CONFIRMATION_INVALID, PLAN_SOURCE_INCONSISTENT,
  DELETION_EXECUTION_FAILED, ENGINE_RESULT_UNKNOWN. Aucun chemin
  absolu ni secret dans les rapports ; résultat partiel = FAIL.
- `interface_contracts.json` : `DELETION_SYNC: 1` ajouté, aucune
  autre version modifiée. Le test d'égalité stricte de
  `tests/test_download_sync_console.py` (test_download_sync_013)
  a été aligné d'une ligne sur ce mapping élargi.
- Tests `tests/test_deletion_console.py` : 30 PASS
  (`timeout --kill-after=5s 45s .venv/bin/python -m pytest -q -p
  no:cacheprovider tests/test_deletion_console.py`), corbeille
  fake injectée, fixtures synthétiques uniquement : preview ->
  execute DONE, refus de confirmation (absente/fausse/non bool),
  scope et digest inexacts, plan périmé (generation changee),
  plan déjà consommé (refus sans rejeu), échec partiel Amazon
  (FAIL, aucune suppression locale), ancre manquante, sélection et
  requêtes invalides, absence de chemins absolus, ouverture
  corbeille headless=False vérifiée. Suites voisines relancées :
  120 PASS (download_sync_console, deletion_plan,
  deletion_execution, browser_trash). `git diff --check` propre.
- Limite observée : pour un plan déjà consommé, la session
  corbeille est ouverte avant que le moteur ne refuse sous ses
  verrous (le contrôle définitif reste còté moteur) ; aucune
  mutation distante n'est produite.

Prochaine action unique : Desktop relit, relance les tests ciblés
et qualifie le jalon L8-04-M01 ; toute première utilisation sur
données réelles reste soumise à autorisation explicite
spécifique de l'utilisateur.

Qualification Desktop L8-04-M01 : suite moteur offline 896 PASS en 10,02 s.
CLI DELETION_SYNC:1 et intégration console qualifiées sur fixtures ; aucune
nouvelle suppression réelle. En attente de validation humaine et publication.

Décision utilisateur : publication GitHub et déploiement L8 autorisés.
Activation de la capacité console autorisée ; toute nouvelle suppression réelle
reste soumise à une autorisation explicite et spécifique.

## F1 — Fiabilisation des données (2026-12-23)

Phase de finalisation (stratégie F1→F4, voir `docs/PROGRESS.md` de la
console) ;
consolidé avec les corrections L8-FIX02 non commitées
(`deletion_sync_console.py`, `tests/test_deletion_console.py`, conservées
intégralement). Aucune suppression réelle, aucune mutation des bases
opérationnelles, aucun commit.

- État effectif des copies dérivé des preuves qualifiées de suppression
  (événements `DELETION_COMPLETED`, demandes `DONE`, intentions `DELETE`) :
  `_instant`, `suppressions_etablies` et `_effet_suppression` dans
  `heritage_absence.py`. Une observation qualifiée antérieure à la
  suppression devient absente ; une observation postérieure prime (la
  réapparition reste détectable) ; une intention `DELETE` seule, une
  suppression partielle ou un échec ne sont jamais des preuves. Les
  inventaires publiés ne sont pas modifiés et leur fraîcheur n'est pas
  falsifiée (état effectif dérivé).
- Réconciliation (`_reconcile_arbitrations`) : preuve de suppression
  appliquée aux observations qualifiées avec horodatage ; l'absence
  bilatérale devient un arbitrage automatique
  (`SUPPRESSION_VOLONTAIRE_QUALIFIEE`) ; les arbitrages `LOCAL_ABSENT`
  ouverts à tort (contenus 75661/75662) se régularisent via les mécanismes
  existants (OBSOLETE puis DECIDED automatique), historique conservé ;
  arbitrages légitimes et protections sur inventaires incomplets préservés.
- `decide_arbitration` : `RESTORE` refusé si une intention `DELETE` active
  existe (aucune restauration incompatible).
- `refresh_heritage_console.py` : horodatages des observations passés à
  `process_absences` (`finished_at` local, `published_at` Amazon).
- Tests : `tests/test_heritage_absence.py` (tests 334 à 338 : absence de
  faux arbitrage, régularisation, protection intention seule/échec, refus
  de restauration, réapparition) ; suite offline moteur complète
  `903 passed`.
- Recette réelle (2026-12-23) : `HERITAGE_REFRESH` réussi, publication
  17 émise ; scan local 18 et publication Amazon 11 inchangés ; 75662
  contenus patrimoniaux conservés ; 4 événements ajoutés ; aucun
  arbitrage humain en attente ; photos volontairement supprimées
  masquées par défaut. Qualification offline acceptée : `903 passed`.
- Clôture : F1 clos côté moteur ; publication consolidée L8-FIX02 + F1
  préparée (commandes consignées dans `/tmp/F1-rapport.md` §7) ;
  `src/qualify_remote_search.py` (non suivi, hors périmètre) exclu de
  toute publication. Rien n'est commité ni poussé à ce stade.

## F3 — Corrections de la revue indépendante côté moteur (2026-12-23)

Corrections B01/B04/B09 de la fiche « F3 — Corrections suite à la
qualification indépendante » ; aucune réimplémentation, aucun transfert
réel, aucune suppression, aucun commit/push.

- B01 : `_publier_presences_verifiees()` (`upload_sync_console.py`)
  publie désormais les métadonnées réelles du nœud distant vérifié via
  `InventoryManager.normalize()` (contrôle identifiant, propriétaire,
  MD5, taille et cohérence des métadonnées) ; la traçabilité
  (`verified_by`, `cycle_id`) reste dans les structures prévues, jamais
  dans le `raw_json` métier ; `inspect_snapshot()` passe ensuite.
  Tests : qualification de référence véritable après publication
  INCREMENTAL, puis publication FULL ultérieure traitant correctement
  une éventuelle disparition du nouvel objet
  (`tests/test_upload_sync_console_f3.py`).
- B04 : ancrage de la dernière qualification exhaustive FULL sur
  `_qualify_remote` ; une publication INCREMENTAL ne renouvelle jamais
  la fraîcheur exhaustive ni celle de copies non vérifiées ; chronologie
  F1 et conditions de preuve d'absence préservées ; contrôles de
  propagation conservés (`tests/test_download_sync_console.py`,
  `tests/test_refresh_heritage_console.py`).
- B09 : contradiction D41=B corrigée dans
  `docs/data-protection-policy.md` ; contrat `UPLOAD_SYNC` v2 documenté
  dans `interface_contracts.json` et la documentation existante.
- Tests d'intégration offline (`tests/test_f3_integration.py`) :
  véritables orchestrateurs/qualifications sur bases synthétiques,
  réseau Amazon simulé — premier cycle avec transfert, réconciliation,
  deuxième cycle exhaustif, convergence sans transfert supplémentaire
  ni erreur de qualification.
- Preuve : suite offline moteur complète
  `.venv/bin/python -m pytest tests/ -q` → `925 passed` (2026-12-23).
- `src/qualify_remote_search.py` (non suivi, hors périmètre) exclu de
  toute publication.
