"""Console structuree LOCAL_REFRESH.

CLI sans argument : actualisation non destructive et transactionnelle
de l'inventaire local (data/local.db), puis contrat terminal strict :

- stdout : un unique document JSON strict (<= 4 Kio), statut OK ou
  FAIL ; code retour 0 uniquement pour un OK coherent, 1 pour FAIL ;
- stderr : evenements JSON de phase bornes (cumul <= 64 Kio) et
  assainis (collection, qualification, publication), sans chemins,
  secrets ni logs bruts.

Flux : preconditions, verrou data/local.lock, sauvegarde coherent via
l'API SQLite Backup, scan complet sur une base de travail derivee de
cette sauvegarde (cleanup=False), qualification stricte, puis
publication dans la reference via une transaction SQLite unique
(BEGIN IMMEDIATE) protegee par un digest de reference. Aucun retry
automatique, aucune restauration automatique, aucune suppression
d'asset. Publication incertaine : ENGINE_RESULT_UNKNOWN, published=null.
"""

import hashlib
import io
import json
import os
import sqlite3
import sys
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from amazon_sync.download_manager import execution_lock
from amazon_sync.local_inventory import LocalInventoryManager, fingerprint
from amazon_sync.physical_inventory import PhysicalInventoryAdapter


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
    if isinstance(exc, FileNotFoundError):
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

    def __init__(self, stream=None):
        self.stream = sys.stderr if stream is None else stream
        self.written = 0
        self.open_phase = None

    def emit(self, phase, status, **counters):
        event = {"phase": phase, "status": status, **counters}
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

    def _write(self, event):
        line = json.dumps(
            event,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ) + "\n"
        size = len(line.encode("utf-8"))
        if self.written + size > STDERR_LIMIT_BYTES:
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


def _qualify(adapter, working_path, result, reference_count, reference_rows):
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
        and result["cache_errors"] == 0
        and result["unseen_assets"] == 0,
        INCONSISTENT,
        "Scan carries errors or unseen assets",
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
            ).fetchone()[0] == processed,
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
    removed = sorted(set(reference_rows) - set(rows))
    require(not removed, INCONSISTENT, "Removed assets forbidden")
    require(
        processed == reference_count + len(added),
        INCONSISTENT,
        "Observed count inconsistent",
    )

    return {
        "rows": rows,
        "added": added,
        "modified": modified,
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
    require(
        db.execute(
            "SELECT COUNT(*) FROM assets"
        ).fetchone()[0] == reference_count + len(diff["added"]),
        INCONSISTENT,
        "Final asset count mismatch",
    )


def _publish(
    reference_path, working_path, digest, reference_count,
    diff, result, emit,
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
                stats = {
                    key: value
                    for key, value in result.items()
                    if key != "scan_id"
                }
                cursor = db.execute("""
                    INSERT INTO scan_history (
                        started_at, finished_at, status, scan_limit,
                        cleanup_requested, qualified_for_absence,
                        stats_json, error_message
                    ) VALUES (?, ?, 'COMPLETE', NULL, 0, 0, ?, NULL)
                """, (latest[0], latest[1], json.dumps(stats)))
                scan_id = cursor.lastrowid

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
        if diff["added"] or diff["modified"]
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
        "removed": 0,
        "cached": result["cached"],
        "hashed": result["hashed"],
        "errors": result["errors"],
        "unseen_assets": result["unseen_assets"],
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
                result = manager.run()
            emit("collection", "ok",
                 observed=result["processed"],
                 cached=result["cached"],
                 hashed=result["hashed"],
                 errors=result["errors"])

            emit("qualification", "started")
            diff = _qualify(
                adapter, working_path, result,
                reference_count, reference_rows,
            )
            emit("qualification", "ok",
                 reference=reference_count,
                 observed=diff["observed"],
                 added=len(diff["added"]),
                 modified=len(diff["modified"]),
                 removed=0)

            emit("publication", "started")
            return _publish(
                reference_path, working_path, digest,
                reference_count, diff, result, emit,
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
