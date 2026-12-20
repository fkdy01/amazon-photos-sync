"""Console structuree LOCAL_REFRESH.

CLI sans argument : actualisation non destructive et transactionnelle
de l'inventaire local (data/local.db), puis contrat terminal strict :

- stdout : un unique document JSON strict (<= 4 Kio), statut OK ou
  FAIL ; code retour 0 uniquement pour un OK coherent, 1 pour FAIL ;
- stderr : evenements JSON de phase bornes (cumul <= 64 Kio) et
  assainis (collection, qualification, publication), sans chemins,
  secrets ni logs bruts.

M01 : la progression reelle du scan est transmise par des
evenements intermediaires de statut "progress" (champs phase,
status, processed, total=null sans scan supplementaire, plus les
compteurs locaux cached, hashed, errors), cadences a environ
5 secondes et bornes par une reserve de budget garantie aux
evenements de fin de phase. La progression n'est jamais une preuve
de qualification et ne modifie aucun resultat terminal.

Flux : preconditions, verrou data/local.lock, sauvegarde coherent via
l'API SQLite Backup, scan complet sur une base de travail derivee de
cette sauvegarde (cleanup=False), qualification stricte, puis
publication dans la reference via une transaction SQLite unique
(BEGIN IMMEDIATE) protegee par un digest de reference. Aucun retry
automatique, aucune restauration automatique, aucune suppression
physique. Publication incertaine : ENGINE_RESULT_UNKNOWN,
published=null.

L6-05-P02-M01 : un scan integralement qualifie (montage verifie,
perimetre stable, zero erreur, scan complet) autorise la
publication des disparitions locales : retrait transactionnel des
lignes d'inventaire dont le chemin n'est plus retrouve, avec preuve
persistante (absence_history) distinguishant contenu disparu
(PATH_ABSENT_CONTENT_GONE) et deplacement eventuel
(PATH_ABSENT_CONTENT_STILL_PRESENT). Un disque demonte, un
repertoire inaccessible ou un scan incomplet ne produisent jamais
de disparition qualifiee. Aucune suppression de fichier physique ;
qualified_for_absence ne reste pas une autorisation de suppression.
Compteurs : observed_count = reference_count + added - removed.

L6-05-P02-M01-V2 :
- statistiques : les statistiques persistantes (scan_history) et
  terminales decrivent l'inventaire effectivement publie. Le
  compteur brut des lignes non observees est conserve pour audit
  (raw_unseen_assets) et les disparitions qualifiees sont exposees
  separement (qualified_removals, qualified_replacements) ;
  unseen_assets residuel n'est ramene a zero que lorsqu'il est
  demonstrate que toutes les lignes non observees ont ete traitees
  et qualifiees, jamais artificiellement.
- remplacement au meme chemin : lorsque MD5 ou taille change a
  chemin constant, une preuve CONTENT_REPLACED_GONE ou
  CONTENT_REPLACED_STILL_PRESENT est enregistree dans
  absence_history dans la meme transaction que la publication ;
  un changement de seules metadonnees ne produit aucune preuve.
  removed ne compte que les retraits de lignes d'inventaire.
- perimetre et support : preuve persistante (table scope_evidence)
  liee a la generation locale : racine, repertoire, extensions et
  identite fiable du volume (UUID du systeme de fichiers). Une base
  historique
  sans preuve n'autorise la qualification des disparitions que si
  une actualisation complete sans disparition l'etablit
  prealablement ; sinon refus (reprise : lancer d'abord une
  actualisation sans disparition). Le perimetre est verifie
  aussi pour les anciens chemins non observes. Disque, perimetre
  et observations d'absence sont recontroles avant COMMIT.

L6-05-P02-M01-V3 :
- identite du support : seul l'UUID du systeme de fichiers est une
  identite persistante fiable entre redemarrages. En son absence,
  aucune disparition ni remplacement n'est qualifie ; une
  actualisation sans disparition peut rester autorisee sous les
  protections existantes, avec un repli st_dev plus inode enregistre
  uniquement comme trace d'audit, jamais comme autorisation
  ulterieure.
- recontrôle final avant COMMIT : identite du volume, relecture de
  la configuration du perimetre et comparaison de sa signature avec
  celle du scan (extensions photo et video distinguees), chemins
  disparus et absence d'ambiguite sur leurs repertoires parents,
  empreintes physiques des contenus remplaces. Toute divergence
  entraine un rollback.

La publication d'un inventaire n'est jamais une decision
utilisateur ni une autorisation de suppression physique. La
console adaptatrice devra ulterieurement adapter ses validateurs
terminaux, ses evenements de progression, ses empreintes et ses
affichages a ce contrat ; ce CLI ne les modifie pas.
"""

import hashlib
import io
import json
import os
import sqlite3
import stat
import sys
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync.download_manager import execution_lock
from amazon_sync.local_inventory import LocalInventoryManager, fingerprint
from amazon_sync.physical_inventory import PhysicalInventoryAdapter
from amazon_sync.progress import PROGRESS_RESERVE_BYTES, ProgressGate


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CONFIG = ROOT / "config/local_scope.json"

VERSION = 1
OPERATION = "LOCAL_REFRESH"
STDOUT_LIMIT_BYTES = 4096
STDERR_LIMIT_BYTES = 65536

PRECONDITION = "ENGINE_PRECONDITION_FAILED"
BUSY = "ENGINE_BUSY"
DISK = "LOCAL_DISK_UNAVAILABLE"
INCONSISTENT = "LOCAL_INVENTORY_INCONSISTENT"
UNKNOWN = "ENGINE_RESULT_UNKNOWN"

LOCK_BUSY_MESSAGE = "Un autre gestionnaire est actif"
DISK_MESSAGES = frozenset({
    "Expected disk is not mounted",
    "Mounted disk changed during scan",
    "Invalid directory or nested mount in inventory",
    "Non-regular media or nested mount",
})

DATA_COLUMNS = (
    "relative_path", "filename", "kind", "extension",
    "size", "mtime_ns", "ctime_ns", "device", "inode",
    "md5", "capture_date",
)

ASSET_INSERT = """
INSERT INTO assets (
    path, relative_path, filename, kind, extension,
    size, mtime_ns, ctime_ns, device, inode, md5,
    capture_date, indexed_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

ASSET_UPDATE = """
UPDATE assets SET
    relative_path=?, filename=?, kind=?, extension=?,
    size=?, mtime_ns=?, ctime_ns=?, device=?, inode=?,
    md5=?, capture_date=?, indexed_at=?
WHERE path=?
"""


# Preuve persistante et transactionnelle des disparitions
# qualifiees ; conservee par les publications ulterieures.
# V2 : ajoute les raisons de remplacement de contenu au meme
# chemin (l'ancienne identite de contenu disparait).

ABSENCE_DDL = """
CREATE TABLE IF NOT EXISTS absence_history (
    absence_id INTEGER PRIMARY KEY,
    scan_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    md5 TEXT NOT NULL,
    size INTEGER NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN (
        'PATH_ABSENT_CONTENT_GONE',
        'PATH_ABSENT_CONTENT_STILL_PRESENT',
        'CONTENT_REPLACED_GONE',
        'CONTENT_REPLACED_STILL_PRESENT'
    )),
    qualified_at TEXT NOT NULL,
    scan_started_at TEXT NOT NULL
)
"""

# Preuve persistante du perimetre inventorie et de l'identite du
# support, liee a la generation locale qui l'etablit.

SCOPE_DDL = """
CREATE TABLE IF NOT EXISTS scope_evidence (
    evidence_id INTEGER PRIMARY KEY,
    root TEXT NOT NULL,
    directories TEXT NOT NULL,
    extensions TEXT NOT NULL,
    volume_id TEXT NOT NULL,
    established_at TEXT NOT NULL,
    scan_started_at TEXT NOT NULL
)
"""


def _ensure_absence_table(db):
    """Cree absence_history ou migre une table legacy (V1) vers
    les raisons V2, en preservant les preuves existantes, dans la
    transaction courante."""
    db.execute(ABSENCE_DDL)
    sql = db.execute(
        "SELECT sql FROM sqlite_master"
        " WHERE type='table' AND name='absence_history'"
    ).fetchone()[0]
    if "CONTENT_REPLACED" in sql:
        return
    db.execute(
        "ALTER TABLE absence_history RENAME TO absence_history_legacy"
    )
    db.execute(ABSENCE_DDL)
    db.execute("""
        INSERT INTO absence_history (
            absence_id, scan_id, path, md5, size, reason,
            qualified_at, scan_started_at
        )
        SELECT absence_id, scan_id, path, md5, size, reason,
               qualified_at, scan_started_at
        FROM absence_history_legacy
    """)
    db.execute("DROP TABLE absence_history_legacy")


def volume_identity(root):
    """Identite persistante fiable du support : UUID du systeme de
    fichiers, via le materiel major:minor du point de montage dans
    /dev/disk/by-uuid. Renvoie None en l'absence d'UUID fiable :
    aucune disparition ni remplacement de contenu ne peut alors etre
    qualifie ; une actualisation sans disparition reste autorisee
    sous les protections existantes."""
    info = root.stat()
    major, minor = os.major(info.st_dev), os.minor(info.st_dev)
    try:
        entries = sorted(Path("/dev/disk/by-uuid").iterdir())
    except OSError:
        entries = []
    for link in entries:
        try:
            device = link.stat()
        except OSError:
            continue
        if (
            os.major(device.st_rdev),
            os.minor(device.st_rdev),
        ) == (major, minor):
            return "uuid:" + link.name
    return None


def _fallback_volume_id(root):
    """Repli conservateur st_dev + inode de la racine : trace
    d'audit uniquement, jamais une identite persistante fiable
    entre redemarrages ; ne autorise aucune disparition."""
    info = root.stat()
    return "fallback:%d:%d" % (info.st_dev, info.st_ino)


def _require_plain_parent(path, root):
    """Chaque repertoire parent d'un chemin disparu, de son parent
    jusqu'a la racine du perimetre, doit rester un repertoire
    physique non ambigu ; toute divergence est refusee."""
    current = Path(path).parent
    while True:
        try:
            info = current.lstat()
        except OSError:
            raise ConsoleFailure(
                INCONSISTENT, "Ambiguous parent directory"
            ) from None
        require(
            stat.S_ISDIR(info.st_mode),
            INCONSISTENT,
            "Ambiguous parent directory",
        )
        if current == root:
            return
        current = current.parent


def _scope_signature(adapter):
    return (
        str(adapter.root),
        json.dumps(sorted(str(directory) for directory in adapter.directories)),
        json.dumps({
            "photo": sorted(adapter.photos),
            "video": sorted(adapter.videos),
        }, sort_keys=True),
    )


class ConsoleFailure(Exception):
    """Echec normalize porte son code d'erreur ferme."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def require(condition, code, message):
    if not condition:
        raise ConsoleFailure(code, message)


def error_code(exc):
    if isinstance(exc, ConsoleFailure):
        return exc.code
    if isinstance(exc, RuntimeError) and str(exc) == LOCK_BUSY_MESSAGE:
        return BUSY
    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return DISK
    if isinstance(exc, RuntimeError) and str(exc) in DISK_MESSAGES:
        return DISK
    return UNKNOWN


def reference_digest(db):
    """Empreinte de contenu complete de la reference.

    Parcours deterministe ordonne par cle primaire de toutes les
    colonnes des tables assets, errors et scan_history : detecte toute
    divergence entre la sauvegarde et la reference au moment de la
    transaction d'ecriture, y compris indexed_at (volontairement exclu
    du calcul des changements metier).
    """
    digest = hashlib.sha256()
    for table, key in (
        ("assets", "path"),
        ("errors", "path"),
        ("scan_history", "scan_id"),
    ):
        for row in db.execute(f"SELECT * FROM {table} ORDER BY {key}"):
            digest.update(repr(tuple(row)).encode())
    return digest.hexdigest()


class _Sink(io.StringIO):

    """Recolte et jette stdout/stderr : les logs bruts ne sont pas relays."""

    def write(self, data):
        return len(data)


class _Progress:

    """Evenements de phase JSON, bornes et assainis, sur stderr."""

    def __init__(self, stream=None, gate=None):
        self.stream = sys.stderr if stream is None else stream
        self.gate = ProgressGate() if gate is None else gate
        self.written = 0
        self.open_phase = None

    def emit(self, phase, status, **counters):
        event = {"phase": phase, "status": status, **counters}
        if status == "progress":
            # Cadence : environ une emission toutes les 5 secondes,
            # jamais sans progression effective ; le budget reserve
            # preserve les evenements de fin de phase.
            if self.gate.allow():
                self._write(event, PROGRESS_RESERVE_BYTES)
            return
        if status == "started":
            self.open_phase = phase
        elif status == "ok":
            self.open_phase = None
        self._write(event)

    def fail_open_phase(self):
        if self.open_phase is not None:
            self._write({
                "phase": self.open_phase,
                "status": "failed",
            })
            self.open_phase = None

    def _write(self, event, reserve=0):
        line = json.dumps(
            event,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ) + "\n"
        size = len(line.encode("utf-8"))
        if self.written + size > STDERR_LIMIT_BYTES - reserve:
            return
        try:
            self.stream.write(line)
            self.stream.flush()
        except (OSError, ValueError):
            return
        self.written += size


def _failure_report(code):
    return {
        "version": VERSION,
        "operation": OPERATION,
        "status": "FAIL",
        "outcome": None,
        "scan_id": None,
        "qualified": False,
        "published": (
            None if code == UNKNOWN else False
        ),
        "qualified_for_absence": False,
        "reference_count": None,
        "observed_count": None,
        "added": None,
        "modified": None,
        "removed": None,
        "cached": None,
        "hashed": None,
        "errors": None,
        "unseen_assets": None,
        "cache_errors": None,
        "finished_at": None,
        "error_code": code,
    }


def _write_report(report):
    try:
        payload = json.dumps(
            report,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        report = _failure_report(UNKNOWN)
        payload = json.dumps(report)
    if len(payload.encode("utf-8")) > STDOUT_LIMIT_BYTES:
        report = _failure_report(UNKNOWN)
        payload = json.dumps(report)
    sys.stdout.write(payload + "\n")
    sys.stdout.flush()
    return report


def _check_schema(db):
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    require(
        {"assets", "scan_history", "errors"} <= tables,
        PRECONDITION,
        "Incompatible local schema",
    )
    required = {
        "assets": ("path",) + DATA_COLUMNS + ("indexed_at",),
        "scan_history": (
            "scan_id", "started_at", "finished_at", "status",
            "scan_limit", "cleanup_requested", "qualified_for_absence",
            "stats_json", "error_message",
        ),
        "errors": ("path", "error", "updated_at"),
    }
    for table, columns in required.items():
        present = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        require(
            set(columns) <= present,
            PRECONDITION,
            "Incompatible local schema",
        )


def _asset_rows(db):
    columns = ", ".join(("path",) + DATA_COLUMNS)
    return {
        row[0]: tuple(row[1:])
        for row in db.execute(f"SELECT {columns} FROM assets")
    }


def _open_reference(data):
    path = data / "local.db"
    require(path.exists(), PRECONDITION, "Local database missing")
    try:
        with closing(sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True,
        )) as db:
            db.execute("PRAGMA query_only=ON")
            require(
                db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                PRECONDITION,
                "Local database integrity failure",
            )
            _check_schema(db)
    except sqlite3.Error:
        raise ConsoleFailure(PRECONDITION, "Local database unreadable") from None


def _qualify(
    adapter, working_path, result, seen,
    reference_count, reference_rows,
):
    """Constat de scan : aucune garantie d'instantane atomique."""
    require(
        result["scan_status"] == "COMPLETE",
        INCONSISTENT,
        "Scan incomplete",
    )
    processed = result["processed"]
    require(processed > 0, INCONSISTENT, "Empty inventory")
    require(
        result["errors"] == 0
        and result["cache_errors"] == 0,
        INCONSISTENT,
        "Scan carries errors",
    )
    require(
        result["cached"] + result["hashed"] == processed,
        INCONSISTENT,
        "Inconsistent cache counters",
    )

    with closing(sqlite3.connect(
        working_path.as_uri() + "?mode=ro", uri=True,
    )) as working:
        require(
            working.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            INCONSISTENT,
            "Working database integrity failure",
        )
        require(
            working.execute(
                "SELECT COUNT(*) FROM assets"
            ).fetchone()[0]
            == len(set(reference_rows) | seen),
            INCONSISTENT,
            "Asset count mismatch",
        )
        require(
            not working.execute("SELECT 1 FROM errors LIMIT 1").fetchone(),
            INCONSISTENT,
            "Errors table not empty",
        )
        require(
            not working.execute("""
                SELECT 1 FROM assets
                WHERE typeof(md5) != 'text' OR length(md5) != 32
                   OR lower(md5) GLOB '*[^0-9a-f]*'
            """).fetchone(),
            INCONSISTENT,
            "Invalid stored MD5",
        )
        require(
            not working.execute("""
                SELECT 1 FROM assets
                WHERE typeof(size) != 'integer' OR size < 0
            """).fetchone(),
            INCONSISTENT,
            "Invalid stored size",
        )
        latest = working.execute("""
            SELECT status, finished_at, qualified_for_absence
            FROM scan_history ORDER BY scan_id DESC LIMIT 1
        """).fetchone()
        require(
            latest is not None
            and latest[0] == "COMPLETE"
            and latest[2] == 0
            and latest[1],
            INCONSISTENT,
            "Latest working scan inconsistent",
        )
        rows = _asset_rows(working)

    require(
        set(reference_rows) <= set(rows),
        INCONSISTENT,
        "Known asset absent from qualified inventory",
    )

    for path, row in rows.items():
        if path not in seen:
            # Chemin non observe : examine ci-dessous comme
            # disparition candidate, jamais comme presence.
            continue
        candidate = Path(path)
        require(
            candidate.is_relative_to(adapter.root)
            and any(candidate.is_relative_to(d) for d in adapter.directories),
            INCONSISTENT,
            "Asset outside configured scope",
        )
        require(
            str(candidate.relative_to(adapter.root)) == row[0],
            INCONSISTENT,
            "Asset relative path inconsistent",
        )
        try:
            info = candidate.stat()
        except OSError:
            raise ConsoleFailure(
                INCONSISTENT, "Known asset unreadable"
            ) from None
        require(
            fingerprint(info) == row[4:9],
            INCONSISTENT,
            "Physical fingerprint changed since scan",
        )

    adapter.check_mount()

    added = sorted(set(rows) - set(reference_rows))
    modified = sorted(
        path for path in reference_rows
        if path in rows and rows[path] != reference_rows[path]
    )
    stale = sorted(set(reference_rows) - seen)

    # Disparitions qualifiees : chemin non retrouve pendant un scan
    # integralement qualifie, puis confirmation d'absence au moment
    # de la qualification. Un chemin encore present n'est pas une
    # disparition : le scan etait incomplet.
    observed_content = {
        (row[9], row[4])
        for path, row in rows.items()
        if path in seen
    }

    removed = []
    for path in stale:
        # Le perimetre des anciens chemins non observes est verifie
        # lui aussi ; lstat refuse tout lien symbolique ambigu.
        candidate = Path(path)
        require(
            candidate.is_relative_to(adapter.root)
            and any(
                candidate.is_relative_to(directory)
                for directory in adapter.directories
            ),
            INCONSISTENT,
            "Unverified path outside configured scope",
        )
        try:
            candidate.lstat()
        except FileNotFoundError:
            md5, size = reference_rows[path][9], reference_rows[path][4]
            removed.append((
                path,
                md5,
                size,
                "PATH_ABSENT_CONTENT_STILL_PRESENT"
                if (md5, size) in observed_content
                else "PATH_ABSENT_CONTENT_GONE",
            ))
            continue
        except OSError:
            raise ConsoleFailure(
                INCONSISTENT, "Unverified absence unreadable"
            ) from None
        raise ConsoleFailure(
            INCONSISTENT, "Unverified absence still present"
        )

    # Remplacement de contenu au meme chemin : identite MD5 + taille
    # differente de la reference. La seule modification de
    # metadonnees ne produit aucune preuve d'absence.
    replaced = []
    for path in sorted(set(reference_rows) & seen):
        old_md5, old_size = reference_rows[path][9], reference_rows[path][4]
        new_md5, new_size = rows[path][9], rows[path][4]
        if (old_md5, old_size) != (new_md5, new_size):
            replaced.append((
                path,
                old_md5,
                old_size,
                "CONTENT_REPLACED_STILL_PRESENT"
                if (old_md5, old_size) in observed_content
                else "CONTENT_REPLACED_GONE",
            ))

    # Les compteurs de retrait ne peuvent jamais depasser le nombre
    # d'objets de reference.
    require(
        len(removed) <= reference_count
        and len(replaced) <= reference_count,
        INCONSISTENT,
        "Removal counters exceed reference",
    )

    require(
        processed == reference_count + len(added) - len(removed),
        INCONSISTENT,
        "Observed count inconsistent",
    )

    return {
        "rows": rows,
        "added": added,
        "modified": modified,
        "removed": removed,
        "replaced": replaced,
        "observed": processed,
    }


def _final_consistency(db, published_source, diff, reference_count):
    """Coherence finale de la reference avant COMMIT effectif."""
    columns = ", ".join(("path",) + DATA_COLUMNS + ("indexed_at",))
    for path in diff["added"] + diff["modified"]:
        require(
            db.execute(
                f"SELECT {columns} FROM assets WHERE path=?", (path,)
            ).fetchone()
            == published_source.execute(
                f"SELECT {columns} FROM assets WHERE path=?", (path,)
            ).fetchone(),
            INCONSISTENT,
            "Final reference inconsistency",
        )
    for (path, *_rest) in diff["removed"]:
        require(
            db.execute(
                "SELECT 1 FROM assets WHERE path=?", (path,)
            ).fetchone() is None,
            INCONSISTENT,
            "Final reference inconsistency",
        )
    require(
        db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0]
        == reference_count + len(diff["added"]) - len(diff["removed"]),
        INCONSISTENT,
        "Final asset count mismatch",
    )


def _publish(
    reference_path, working_path, digest, reference_count,
    diff, result, seen, adapter, config_path, emit,
):
    """Publication transactionnelle unique dans la reference existante."""
    columns = ", ".join(("path",) + DATA_COLUMNS + ("indexed_at",))
    try:
        db = sqlite3.connect(
            reference_path.as_uri() + "?mode=rw", uri=True,
        )
    except sqlite3.Error:
        # La reference doit exister : jamais de recreation implicite.
        raise ConsoleFailure(
            PRECONDITION, "Reference database not writable"
        ) from None
    with closing(db) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        try:
            require(
                reference_digest(db) == digest,
                PRECONDITION,
                "Reference diverged since backup",
            )

            # Qualification du perimetre et du support avant toute
            # ecriture : preuve persistante liee a la generation.
            db.execute(SCOPE_DDL)
            evidence = db.execute("""
                SELECT root, directories, extensions, volume_id
                FROM scope_evidence ORDER BY evidence_id
            """).fetchall()
            scope_signature = _scope_signature(adapter)
            volume = volume_identity(adapter.root)
            require(
                len(evidence) <= 1,
                INCONSISTENT,
                "Scope evidence inconsistent",
            )
            disappearances = (
                bool(diff["removed"]) or bool(diff["replaced"])
            )
            if evidence:
                require(
                    tuple(evidence[0][:3]) == scope_signature,
                    INCONSISTENT,
                    "Scope changed",
                )
                if volume is not None:
                    require(
                        evidence[0][3] == volume,
                        INCONSISTENT,
                        "Media identity changed",
                    )
                if disappearances:
                    # Sans identite persistante fiable du support,
                    # aucune disparition ni remplacement n'est
                    # qualifie ; une preuve fallback ne suffit
                    # jamais.
                    require(
                        volume is not None,
                        INCONSISTENT,
                        "Trusted media identity required for absence qualification",
                    )
            else:
                require(
                    not disappearances,
                    INCONSISTENT,
                    "Scope evidence missing; run a no-removal refresh first",
                )

            with closing(sqlite3.connect(
                working_path.as_uri() + "?mode=ro", uri=True,
            )) as working:
                select = (
                    f"SELECT {columns} FROM assets WHERE path=?"
                )
                if diff["added"]:
                    db.executemany(ASSET_INSERT, (
                        working.execute(select, (path,)).fetchone()
                        for path in diff["added"]
                    ))
                if diff["modified"]:
                    db.executemany(ASSET_UPDATE, (
                        working.execute(select, (path,)).fetchone()[1:]
                        + (path,)
                        for path in diff["modified"]
                    ))

                # Retrait transactionnel des lignes disparues ;
                # aucun fichier physique n'est supprime.
                if diff["removed"]:
                    db.executemany(
                        "DELETE FROM assets WHERE path=?",
                        ((path,) for (path, *_rest) in diff["removed"]),
                    )

                observed = set(diff["rows"])
                resolved = [
                    (path,)
                    for (path,) in db.execute("SELECT path FROM errors")
                    if path in observed
                ]
                db.executemany(
                    "DELETE FROM errors WHERE path=?", resolved
                )

                latest = working.execute("""
                    SELECT started_at, finished_at
                    FROM scan_history ORDER BY scan_id DESC LIMIT 1
                """).fetchone()

                if not evidence:
                    # Etablissement initial conservateur du perimetre
                    # et du support, lie a cette generation locale.
                    # Sans UUID fiable, l'identite enregistree est
                    # un repli d'audit, jamais une autorisation.
                    db.execute("""
                        INSERT INTO scope_evidence (
                            root, directories, extensions, volume_id,
                            established_at, scan_started_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                    """, (
                        *scope_signature,
                        volume if volume is not None
                        else _fallback_volume_id(adapter.root),
                        datetime.now(timezone.utc).isoformat(),
                        latest[0],
                    ))

                stats = {
                    key: value
                    for key, value in result.items()
                    if key != "scan_id"
                }
                # Statistiques de l'inventaire effectivement publie :
                # compteur brut des lignes non observees conserve
                # pour audit, disparitions qualifiees exposees
                # separement, unseen_assets residuel calcule sur la
                # reference publiee, jamais force a zero.
                published_paths = {
                    row[0] for row in db.execute("SELECT path FROM assets")
                }
                residual_unseen = sum(
                    1 for path in published_paths if path not in seen
                )
                stats["raw_unseen_assets"] = stats["unseen_assets"]
                stats["qualified_removals"] = len(diff["removed"])
                stats["qualified_replacements"] = len(diff["replaced"])
                stats["unseen_assets"] = residual_unseen
                require(
                    stats["processed"] == len(published_paths)
                    and residual_unseen == 0,
                    INCONSISTENT,
                    "Published statistics inconsistent",
                )
                cursor = db.execute("""
                    INSERT INTO scan_history (
                        started_at, finished_at, status, scan_limit,
                        cleanup_requested, qualified_for_absence,
                        stats_json, error_message
                    ) VALUES (?, ?, 'COMPLETE', NULL, 0, 0, ?, NULL)
                """, (latest[0], latest[1], json.dumps(stats)))
                scan_id = cursor.lastrowid

                if disappearances:
                    # Preuves de disparition qualifiee, y compris les
                    # remplacements de contenu au meme chemin, dans
                    # la meme transaction que la publication.
                    _ensure_absence_table(db)
                    db.executemany("""
                        INSERT INTO absence_history (
                            scan_id, path, md5, size, reason,
                            qualified_at, scan_started_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (
                        (scan_id, path, md5, size, reason,
                         latest[1], latest[0])
                        for (path, md5, size, reason) in (
                            diff["removed"] + diff["replaced"]
                        )
                    ))

            with closing(sqlite3.connect(
                working_path.as_uri() + "?mode=ro", uri=True,
            )) as published_source:
                _final_consistency(
                    db, published_source, diff, reference_count
                )
            for (path,) in resolved:
                require(
                    not db.execute(
                        "SELECT 1 FROM errors WHERE path=?", (path,)
                    ).fetchone(),
                    INCONSISTENT,
                    "Resolved error still present",
                )

            # Recontrole final avant le COMMIT effectif : montage,
            # identite du support, configuration du perimetre relue
            # et comparee a la signature du scan, observations
            # d'absence (chemins et repertoires parents), empreintes
            # physiques des contenus remplaces. Toute divergence
            # entraine un rollback.
            adapter.check_mount()
            for directory in adapter.directories:
                adapter.check_directory(directory)
            require(
                volume_identity(adapter.root) == volume,
                INCONSISTENT,
                "Media identity changed before commit",
            )
            try:
                current_adapter = PhysicalInventoryAdapter(config_path)
            except ValueError:
                raise ConsoleFailure(
                    INCONSISTENT, "Scope configuration invalid at commit"
                ) from None
            require(
                _scope_signature(current_adapter) == scope_signature,
                INCONSISTENT,
                "Scope configuration changed during scan",
            )
            for (path, *_rest) in diff["removed"]:
                try:
                    Path(path).lstat()
                except FileNotFoundError:
                    _require_plain_parent(path, adapter.root)
                    continue
                except OSError:
                    raise ConsoleFailure(
                        INCONSISTENT, "Absence recheck unreadable"
                    ) from None
                raise ConsoleFailure(
                    INCONSISTENT, "Qualified absence reappeared"
                )
            for (path, *_rest) in diff["replaced"]:
                row = diff["rows"][path]
                try:
                    info = Path(path).stat()
                except OSError:
                    raise ConsoleFailure(
                        INCONSISTENT, "Replaced content unreadable"
                    ) from None
                require(
                    fingerprint(info) == tuple(row[4:9]),
                    INCONSISTENT,
                    "Replaced content changed after qualification",
                )

            db.commit()
        except BaseException:
            db.rollback()
            raise

    # Coherence : la date terminee est celle du scan enregistre dans
    # scan_history, jamais une seconde date generee apres COMMIT.
    finished_at = latest[1]
    emit("publication", "ok",
         scan_id=scan_id, published=True, finished_at=finished_at)

    outcome = (
        "PUBLISHED"
        if diff["added"] or diff["modified"] or diff["removed"]
        else "NO_CHANGE"
    )
    return {
        "version": VERSION,
        "operation": OPERATION,
        "status": "OK",
        "outcome": outcome,
        "scan_id": scan_id,
        "qualified": True,
        "published": True,
        "qualified_for_absence": False,
        "reference_count": reference_count,
        "observed_count": diff["observed"],
        "added": len(diff["added"]),
        "modified": len(diff["modified"]),
        "removed": len(diff["removed"]),
        "cached": result["cached"],
        "hashed": result["hashed"],
        "errors": result["errors"],
        "unseen_assets": residual_unseen,
        "cache_errors": result["cache_errors"],
        "finished_at": finished_at,
        "error_code": None,
    }


def refresh(data, config_path, emit):
    """Orchestration complete ; leve ConsoleFailure ou erreur moteur."""
    os.umask(0o077)
    data = Path(data).resolve()
    with execution_lock(data / "local.lock"):
        reference_path = data / "local.db"
        _open_reference(data)

        require(
            Path(config_path).exists(),
            PRECONDITION,
            "Scope configuration missing",
        )
        try:
            adapter = PhysicalInventoryAdapter(config_path)
        except ValueError:
            raise ConsoleFailure(
                PRECONDITION, "Invalid scope configuration"
            ) from None

        with closing(sqlite3.connect(
            reference_path.as_uri() + "?mode=ro", uri=True,
        )) as reference:
            reference.execute("PRAGMA query_only=ON")
            reference.execute("BEGIN")
            adapter.capture_dates = dict(reference.execute(
                "SELECT path, capture_date FROM assets"
            ))
            stamp = datetime.now(timezone.utc).strftime(
                "%Y%m%dT%H%M%S%fZ"
            )
            backup_path = (
                data / "backups" / f"local-before-refresh-{stamp}.db"
            )
            backup_path.parent.mkdir(exist_ok=True)
            with closing(sqlite3.connect(backup_path)) as backup:
                reference.backup(backup)
                if backup.execute(
                    "PRAGMA quick_check"
                ).fetchall() != [("ok",)]:
                    raise ConsoleFailure(
                        PRECONDITION, "Backup integrity failure"
                    )
                digest = reference_digest(backup)
                reference_count = backup.execute(
                    "SELECT COUNT(*) FROM assets"
                ).fetchone()[0]
                reference_rows = _asset_rows(backup)

        working_path = data / f"local-refresh-{stamp}.db"
        try:
            emit("collection", "started")
            with closing(sqlite3.connect(working_path)) as seed:
                with closing(sqlite3.connect(
                    backup_path.as_uri() + "?mode=ro", uri=True,
                )) as source:
                    source.backup(seed)
            with LocalInventoryManager(adapter, working_path) as manager:
                result = manager.run(
                    on_progress=lambda processed, total, **counters:
                        emit(
                            "collection", "progress",
                            processed=processed,
                            total=total,
                            **counters,
                        )
                )
            emit("collection", "ok",
                 observed=result["processed"],
                 cached=result["cached"],
                 hashed=result["hashed"],
                 errors=result["errors"])

            emit("qualification", "started")
            diff = _qualify(
                adapter, working_path, result, manager.last_seen,
                reference_count, reference_rows,
            )
            emit("qualification", "ok",
                 reference=reference_count,
                 observed=diff["observed"],
                 added=len(diff["added"]),
                 modified=len(diff["modified"]),
                 removed=len(diff["removed"]))

            emit("publication", "started")
            return _publish(
                reference_path, working_path, digest,
                reference_count, diff, result,
                manager.last_seen, adapter, config_path, emit,
            )
        finally:
            for suffix in ("", "-wal", "-shm"):
                try:
                    Path(str(working_path) + suffix).unlink(missing_ok=True)
                except OSError:
                    pass


def main(argv=None):

    argv = sys.argv[1:] if argv is None else argv

    progress = _Progress()

    if argv:
        # Arguments inattendus (dont --help) : aucun scan lance.
        _write_report(_failure_report(PRECONDITION))
        return 1

    try:
        with redirect_stdout(_Sink()), redirect_stderr(_Sink()):
            report = refresh(DATA, CONFIG, progress.emit)
    except Exception as exc:
        progress.fail_open_phase()
        _write_report(_failure_report(error_code(exc)))
        return 1

    return 0 if _write_report(report)["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
