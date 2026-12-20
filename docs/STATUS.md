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
