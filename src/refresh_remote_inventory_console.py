"""Console structuree REMOTE_REFRESH.

CLI sans argument : rejoue via le moteur le parcours de
refresh_remote_inventory (navigateur en tete dirigeante,
publication effective), puis produit un contrat terminal strict :

- stdout : un unique document JSON strict (<= 4 Kio), statut OK ou
  FAIL ; code retour 0 uniquement pour un OK coherent, 1 pour FAIL ;
- stderr : evenements JSON de phase bornes (cumul <= 64 Kio) et
  assainis, correspondant aux phases reellement atteintes
  (collection, qualification, publication), sans chemins, secrets,
  identifiants Amazon ni logs bruts.

M01 : la progression reelle de la collecte et de la qualification
est transmise par des evenements intermediaires de statut
"progress" (champs phase, status, processed, total ; total=null si
inconnu), cadences a environ 5 secondes et bornes par une reserve
de budget garantie aux evenements de fin de phase. La progression
n'est jamais une preuve de qualification ou de reussite et ne
modifie aucun resultat terminal.

Aucun retry automatique ; retry_after_seconds n'est jamais invente.
En cas d'incertitude sur une publication eventuellement commitée,
ENGINE_RESULT_UNKNOWN est retourne sans prétendre qu'aucune
publication n'a eu lieu. Le timeout global de 3 600 s releve de la
console adaptatrice, pas de ce CLI. Les protections metier du moteur
historique (ancre, qualification, publieur) sont inchangees.

D36 : le schema terminal est inchangé, mais le contrat NO_CHANGE
evolue semantiquement. En mode effectif, un inventaire qualifié
sans changement (added=removed=modified=0) est désormais publié :
status=OK, outcome=NO_CHANGE, published=true, publication_id entier
strictement positif et published_at renseigné. Un document NO_CHANGE
published=false (ancien contrat) desormais non probant : il est
rejete en ENGINE_RESULT_UNKNOWN.

L6-05-P02-M01 : PUBLISHED couvre desormais les publications avec
ajouts et/ou retraits (added>0 ou removed>0). Les retraits sont
exclusivement des lignes d'inventaire d'objets Amazon confirmes
disparus par l'inventaire qualifie ; aucune photo Amazon n'est
supprimee. NO_CHANGE reste reserve a added=removed=modified=0.
Compteurs : observed_count = reference_count + added - removed.
La console adaptatrice devra ulterieurement adapter ses
validateurs terminaux, ses evenements de progression, ses
empreintes et ses affichages a ce contrat ; ce CLI ne les
modifie pas. La publication d'un inventaire ne constitue jamais
une decision utilisateur ni une autorisation de suppression
physique.
"""

import io
import json
import sys
from contextlib import redirect_stdout
from datetime import datetime, timezone

import refresh_remote_inventory as engine

from amazon_sync.progress import PROGRESS_RESERVE_BYTES, ProgressGate
from amazon_sync.exceptions import (
    AuthenticationError,
    ProtocolError,
    TransientError,
)

VERSION = 1
OPERATION = "REMOTE_REFRESH"
STDERR_LIMIT_BYTES = 65536
STDOUT_LIMIT_BYTES = 4096
RETRY_AFTER_MAX_SECONDS = 2147483647

PROFILE_MISSING = "Browser profile missing"
LOCK_BUSY_MESSAGE = "Un autre gestionnaire est actif"
PROVEN_AUTH_MESSAGES = (
    "Missing session header",
    "Access denied: HTTP 401",
    "Access denied: HTTP 403",
)
RATE_LIMITED_MESSAGE = "Temporary error: HTTP 429"
TRANSIENT_MESSAGES = (
    "Temporary error: HTTP 502",
    "Temporary error: HTTP 503",
)

ACCOUNT_MESSAGES = frozenset({
    "Account mismatch",
    "Remote owner mismatch",
    "Amazon identity changed",
    "Connected account differs from reference",
    "Pinned account fingerprint mismatch",
    "Account fingerprint mismatch",
    "Pinned owner mismatch",
    "Owner fingerprint mismatch",
})

PRECONDITION_MESSAGES = frozenset({
    "Identity anchor unavailable or invalid",
    "Invalid identity file permissions",
    "Invalid identity file size",
    "Invalid identity anchor",
    "Staging must be a separate database in data/",
})

# Refus formels et deterministes d'inventaire ou de publication
# (exigences metier du moteur, toujours anterieures au commit).
INCONSISTENT_MESSAGES = frozenset({
    "Page size changed during scan",
    "Invalid count",
    "Unexpected page length",
    "Inventory changed: staging must be rebuilt",
    "Duplicate asset during resume validation",
    "Collected prefix changed: staging must be rebuilt",
    "Resume validation coverage mismatch",
    "Remote count changed",
    "Duplicate asset or page after retries",
    "Duplicate asset or page",
    "Pagination overflow",
    "Final count mismatch",
    "Invalid asset metadata",
    "No non-empty staging to validate",
    "Global validation requires complete staging",
    "Duplicate remote asset",
    "Staging metadata mismatch",
    "Validation coverage mismatch",
    "Read transaction required",
    "Read transactions required",
    "Invalid stored JSON",
    "Invalid stored metadata",
    "Stored asset ID mismatch",
    "Missing owner",
    "Multiple owners in inventory",
    "Stored metadata mismatch",
    "Empty inventory",
    "Asset count mismatch",
    "Checkpoint exceeds expected count",
    "Inconsistent completion flag",
    "Invalid checkpoint offset",
    "Invalid completion flag",
    "Invalid scan ID",
    "Invalid scan state count",
    "Missing pages",
    "Page discontinuity",
    "Page total mismatch",
    "Inventory owners differ",
    "Incomplete remote validation",
    "Attempt already completed",
    "Evidence attempt mismatch",
    "Missing evidence ID",
    "Invalid attempt transition",
    "Qualification completed without evidence",
    "Evidence has no registered attempt",
    "No registered qualification",
    "Latest qualification unsuccessful",
    "Evidence superseded by newer attempt",
    "Evidence ID mismatch",
    "Evidence record digest mismatch",
    "Attempt history unavailable",
    "Invalid evidence",
    "Unsupported evidence version",
    "Evidence scope mismatch",
    "Identity not verified",
    "Missing validation report",
    "Incomplete validation evidence",
    "Complete staging required",
    "Reference digest mismatch",
    "Staging digest mismatch",
    "Checkpoint digest mismatch",
    "Evidence count mismatch",
    "Inconsistent evidence chronology",
    "Evidence expired",
    "Staging expired",
    "Invalid evidence timestamp",
    "Database integrity failure",
    "Changed assets forbidden",
    "Final inventory mismatch",
    "Backup digest mismatch",
    "Reference checkpoint missing",
    "Publication evidence expired",
})

INCONSISTENT_PREFIXES = (
    "Page length changed:",
    "Page signature changed:",
)

# Raison normalisee de l'evenement phase/failed, par
# correspondance exacte du message d'exception.
INCONSISTENCY_REASONS = {
    "Remote count changed": "REMOTE_COUNT_CHANGED",
    "Duplicate asset or page after retries": "DUPLICATE_PAGE",
    "Duplicate asset or page": "DUPLICATE_ASSET_OR_PAGE",
    "Unexpected page length": "UNEXPECTED_PAGE_LENGTH",
    "Invalid asset metadata": "INVALID_ASSET_METADATA",
    "Final count mismatch": "FINAL_COUNT_MISMATCH",
}


def error_code(exc):

    if isinstance(exc, AuthenticationError):
        message = str(exc)
        if (
            message == PROFILE_MISSING
            or message in PROVEN_AUTH_MESSAGES
        ):
            return "AUTH_REQUIRED"
        return "ENGINE_RESULT_UNKNOWN"

    if isinstance(exc, TransientError):
        message = str(exc)
        if message == RATE_LIMITED_MESSAGE:
            return "REMOTE_RATE_LIMITED"
        if message in TRANSIENT_MESSAGES:
            return "REMOTE_TRANSIENT"
        return "ENGINE_RESULT_UNKNOWN"

    if isinstance(exc, ProtocolError):
        message = str(exc)
        if message in ACCOUNT_MESSAGES:
            return "ACCOUNT_MISMATCH"
        if message in PRECONDITION_MESSAGES:
            return "ENGINE_PRECONDITION_FAILED"
        if (
            message in INCONSISTENT_MESSAGES
            or message.startswith(INCONSISTENT_PREFIXES)
        ):
            return "INVENTORY_INCONSISTENT"
        return "ENGINE_RESULT_UNKNOWN"

    if (
        isinstance(exc, RuntimeError)
        and str(exc) == LOCK_BUSY_MESSAGE
    ):
        return "ENGINE_BUSY"

    return "ENGINE_RESULT_UNKNOWN"


def _inconsistency_reason(exc):

    """Raison normalisee, jamais le message brut."""

    return INCONSISTENCY_REASONS.get(str(exc), "OTHER_INCONSISTENCY")


class _Sink(io.StringIO):

    """Recolte et jette stdout : les logs bruts ne sont pas relays."""

    def write(self, data):
        return len(data)


class _Progress:

    """Evenements de phase JSON, bornes et assainis, sur stderr."""

    def __init__(self, stream=None, gate=None):
        self.stream = sys.stderr if stream is None else stream
        self.gate = ProgressGate() if gate is None else gate
        self.written = 0
        self.started = set()
        self.completed = set()
        self.open_phase = None
        self.observed_count = None
        self.reference_count = None
        self.qualified_at = None

    @property
    def qualified(self):
        if "qualification" in self.completed:
            return True
        if "qualification" in self.started:
            return False
        return None

    @property
    def publication_entered(self):
        return "publication" in self.started

    def emit(self, event):
        phase = event.get("phase")
        status = event.get("status")
        if status == "progress":
            # Cadence : environ une emission toutes les 5 secondes,
            # jamais sans progression effective ; le budget reserve
            # preserve les evenements de fin de phase.
            if self.gate.allow():
                self._write(event, PROGRESS_RESERVE_BYTES)
            return
        if status == "started":
            self.started.add(phase)
            self.open_phase = phase
        elif status == "ok":
            self.completed.add(phase)
            if self.open_phase == phase:
                self.open_phase = None
            if phase == "collection":
                self.observed_count = event.get("observed")
            elif phase == "qualification":
                if self.observed_count is None:
                    self.observed_count = event.get("observed")
                self.reference_count = event.get("reference")
                self.qualified_at = event.get("qualified_at")
        self._write(event)

    def fail_open_phase(self, reason=None):
        if self.open_phase is not None:
            event = {
                "phase": self.open_phase,
                "status": "failed",
            }
            if reason is not None:
                event["reason"] = reason
            self._write(event)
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


def _strict_count(value):

    """Compteur entier strict, non negatif : booleens refuses."""

    return type(value) is int and value >= 0


def _retry_after_value(exc):

    """Delai strictement valide transporte par TransientError."""

    value = getattr(exc, "retry_after_seconds", None)

    if type(value) is int and 0 <= value <= RETRY_AFTER_MAX_SECONDS:
        return value

    return None


def _success_report(result):

    evidence = result["evidence"]
    report = result["report"]
    published = report["published"]
    added = report["added"]
    removed = report["removed"]
    reference_count = report["reference_count"]
    unchanged = report["unchanged"]

    if added == 0 and removed == 0:
        status, outcome = "OK", "NO_CHANGE"
    elif published is True:
        status, outcome = "OK", "PUBLISHED"
    else:
        status, outcome = "FAIL", None

    if (
        _strict_count(reference_count)
        and _strict_count(unchanged)
        and _strict_count(removed)
    ):
        modified = reference_count - unchanged - removed
    else:
        modified = None

    return {
        "version": VERSION,
        "operation": OPERATION,
        "status": status,
        "outcome": outcome,
        "identity_verified": True,
        "qualified": True,
        "published": published,
        "qualified_for_absence": report["qualified_for_absence"],
        "reference_count": reference_count,
        "observed_count": evidence["staging_assets"],
        "added": added,
        "removed": report["removed"],
        "modified": modified,
        "qualified_at": evidence["finished_at"],
        "publication_id": report.get("publication_id"),
        "published_at": report.get("published_at"),
        "error_code": (
            None if status == "OK" else "INVENTORY_INCONSISTENT"
        ),
        "retry_after_seconds": None,
    }


def _valid_timestamp(value):

    """Horodatage ISO avec heure et fuseau horaire."""

    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    if "T" not in value and " " not in value:
        return False
    return True


def _terminal_inconsistency(report):

    """Detecte un resultat terminal contradictoire.

    Renvoie ENGINE_RESULT_UNKNOWN si le document produit est
    incoherent, sinon None. Regles specifiques aux issues PUBLISHED
    et NO_CHANGE, sans framework de validation generique. Depuis
    D36, un NO_CHANGE probant porte une publication persistante
    (published=true, publication_id > 0, published_at renseigné) ;
    l'ancien contrat NO_CHANGE non publie est desormais refuse.
    """

    if type(report["published"]) is not bool:
        return "ENGINE_RESULT_UNKNOWN"

    if type(report["qualified_for_absence"]) is not bool:
        return "ENGINE_RESULT_UNKNOWN"

    for name in (
        "added", "removed", "modified",
        "reference_count", "observed_count",
    ):
        if not _strict_count(report[name]):
            return "ENGINE_RESULT_UNKNOWN"

    # Un retrait ne peut jamais depasser le nombre d'objets de
    # reference : au-dela, le resultat est contradictoire.
    if report["removed"] > report["reference_count"]:
        return "ENGINE_RESULT_UNKNOWN"

    if report["qualified_for_absence"] is True:
        return "ENGINE_RESULT_UNKNOWN"

    outcome = report["outcome"]

    if outcome == "PUBLISHED":
        coherent = (
            report["qualified"] is True
            and report["published"] is True
            and type(report["added"]) is int and report["added"] >= 0
            and (report["added"] > 0 or report["removed"] > 0)
            and report["modified"] == 0
            and type(report["reference_count"]) is int
            and type(report["observed_count"]) is int
            and report["reference_count"] + report["added"]
            - report["removed"]
            == report["observed_count"]
            and type(report["publication_id"]) is int
            and report["publication_id"] > 0
            and _valid_timestamp(report["qualified_at"])
            and _valid_timestamp(report["published_at"])
            and report["qualified_for_absence"] is False
        )
        return None if coherent else "ENGINE_RESULT_UNKNOWN"

    if outcome == "NO_CHANGE":
        coherent = (
            report["qualified"] is True
            and report["published"] is True
            and report["added"] == 0
            and report["removed"] == 0
            and report["modified"] == 0
            and type(report["reference_count"]) is int
            and type(report["observed_count"]) is int
            and report["reference_count"] == report["observed_count"]
            and type(report["publication_id"]) is int
            and report["publication_id"] > 0
            and _valid_timestamp(report["qualified_at"])
            and _valid_timestamp(report["published_at"])
            and report["qualified_for_absence"] is False
        )
        return None if coherent else "ENGINE_RESULT_UNKNOWN"

    return "ENGINE_RESULT_UNKNOWN"


def _failure_report(code, progress, retry_after=None):

    qualified = progress.qualified

    # Apres entree en phase publication, ENGINE_RESULT_UNKNOWN ne
    # doit jamais affirmer published=false si le resultat n'est pas
    # probant : incertitude restituee par null, y compris apres
    # emission de publication/ok.
    published = (
        None
        if code == "ENGINE_RESULT_UNKNOWN"
        and progress.publication_entered
        else False
    )

    return {
        "version": VERSION,
        "operation": OPERATION,
        "status": "FAIL",
        "outcome": None,
        "identity_verified": (
            False
            if code == "ACCOUNT_MISMATCH"
            else True
            if qualified is True
            else None
        ),
        "qualified": qualified,
        "published": published,
        "qualified_for_absence": (
            False if qualified is True else None
        ),
        "reference_count": progress.reference_count,
        "observed_count": progress.observed_count,
        "added": None,
        "removed": None,
        "modified": None,
        "qualified_at": progress.qualified_at,
        "publication_id": None,
        "published_at": None,
        "error_code": code,
        "retry_after_seconds": retry_after,
    }


def _fallback_report():

    """Document FAIL borne ecrit quand le resultat ne peut etre
    serialise strictement ou depasse 4 Kio."""

    return {
        "version": VERSION,
        "operation": OPERATION,
        "status": "FAIL",
        "outcome": None,
        "identity_verified": None,
        "qualified": None,
        "published": None,
        "qualified_for_absence": None,
        "reference_count": None,
        "observed_count": None,
        "added": None,
        "removed": None,
        "modified": None,
        "qualified_at": None,
        "publication_id": None,
        "published_at": None,
        "error_code": "ENGINE_RESULT_UNKNOWN",
        "retry_after_seconds": None,
    }


def _strict_payload(report):

    try:
        return json.dumps(
            report,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return None


def _write_report(report):

    payload = _strict_payload(report)

    if (
        payload is None
        or len(payload.encode("utf-8")) > STDOUT_LIMIT_BYTES
    ):
        report = _fallback_report()
        payload = _strict_payload(report)

    sys.stdout.write(payload + "\n")
    sys.stdout.flush()

    return report


def main(argv=None):

    argv = sys.argv[1:] if argv is None else argv

    progress = _Progress()

    if argv:
        # Arguments inattendus (dont --help) : aucune operation reelle.
        progress.fail_open_phase()
        _write_report(
            _failure_report("ENGINE_PRECONDITION_FAILED", progress)
        )
        return 1

    stamp = datetime.now(timezone.utc).strftime(
        "%Y%m%dT%H%M%S%fZ"
    )
    staging = engine.DATA / f"amazon-refresh-{stamp}.db"

    try:

        # Page fixe de 100 objets, non exposée a l'utilisateur.
        with redirect_stdout(_Sink()):
            result = engine.refresh(
                staging,
                headed=True,
                execute=True,
                on_event=progress.emit,
                page_size=100,
            )

        report = _success_report(result)

        inconsistency = _terminal_inconsistency(report)

        if inconsistency is not None:
            progress.fail_open_phase()
            _write_report(_failure_report(inconsistency, progress))
            return 1

    except Exception as exc:

        code = error_code(exc)
        progress.fail_open_phase(
            _inconsistency_reason(exc)
            if code == "INVENTORY_INCONSISTENT"
            else None
        )
        _write_report(_failure_report(
            code,
            progress,
            _retry_after_value(exc)
            if code in ("REMOTE_RATE_LIMITED", "REMOTE_TRANSIENT")
            else None,
        ))
        return 1

    written = _write_report(report)
    return 0 if written["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
