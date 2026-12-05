from pathlib import Path

from .client import AmazonClient
from .download_manager import execution_lock

from .exceptions import (
    AmazonError,
    AuthenticationError,
    IntegrityError,
    TransientError,
)


class UploadManager:

    def __init__(
        self,
        client,
        store,
        lookup,
        lock_path,
    ):

        self.client = client
        self.store = store
        self.lookup = lookup
        self.lock_path = lock_path

    @staticmethod
    def validate_match(task, item):

        cp = item.get("contentProperties") or {}

        if (
            not item.get("id")
            or cp.get("size") != task["size"]
            or str(cp.get("md5", "")).lower()
                != task["md5"]
        ):
            raise IntegrityError(
                "Contenu distant non conforme"
            )

        return item["id"]

    def reconcile_uncertain(self):

        for task in self.store.uncertain():

            try:

                item = self.lookup(
                    task["md5"],
                    task["size"],
                )

                if item is not None:

                    aid = self.validate_match(task, item)

                    self.store.finish(
                        task["id"],
                        "DONE",
                        amazon_id=aid
                    )

                else:

                    self.store.finish(
                        task["id"],
                        "REVIEW_REQUIRED",
                        error="Previous upload unconfirmed"
                    )

            except AuthenticationError:
                raise

            except TransientError:
                continue

            except AmazonError as exc:

                self.store.finish(
                    task["id"],
                    "REVIEW_REQUIRED",
                    error=type(exc).__name__
                )

    def run(self, limit=10, *, execute=False):

        if limit < 1:
            raise ValueError("Limite invalide")

        if not execute:

            return {
                "status": "dry_run",
                "pending": min(
                    limit,
                    len(self.store.ready())
                ),
            }

        with execution_lock(self.lock_path):

            self.client.authenticate()
            self.store.recover()

            # Verifier les anciens uploads incertains
            # sans jamais les rejouer automatiquement.
            self.reconcile_uncertain()

            for task in self.store.ready()[:limit]:

                self.process(task)

    def process(self, task):

        tid = task["id"]
        path = Path(task["path"])

        # Le fichier local doit rester identique
        # depuis sa mise en file.

        try:

            valid = AmazonClient.verify_file(
                path,
                task["size"],
                task["md5"],
            )

        except OSError:
            valid = False

        if not valid:

            self.store.finish(
                tid,
                "FAILED",
                error="Local file changed or missing"
            )

            return

        # Verification distante avant tout POST.
        # lookup doit retourner None uniquement si
        # l'absence du contenu est suffisamment etablie.

        try:

            existing = self.lookup(
                task["md5"],
                task["size"],
            )

            if existing is not None:

                aid = self.validate_match(
                    task,
                    existing,
                )

                self.store.finish(
                    tid,
                    "ALREADY_PRESENT",
                    amazon_id=aid,
                )

                return

        except AuthenticationError:

            self.store.finish(
                tid,
                "PAUSED_AUTH",
                error="Authentication required"
            )

            raise

        except TransientError:

            self.store.finish(
                tid,
                "PENDING",
                error="Remote lookup unavailable"
            )

            return

        except AmazonError as exc:

            self.store.finish(
                tid,
                "REVIEW_REQUIRED",
                error=type(exc).__name__
            )

            return

        # Checkpoint durable AVANT le POST.

        self.store.start_upload(tid)

        try:

            result = self.client.upload(
                path,
                execute=True,
            )

            aid = result.get("amazon_id")

            if not aid:

                raise IntegrityError(
                    "Identifiant distant absent"
                )

            self.store.finish(
                tid,
                "VERIFY_REMOTE",
                amazon_id=aid,
            )

            item = self.client.get_node(aid)

            self.validate_match(task, item)

            if item["id"] != aid:
                raise IntegrityError(
                    "Identifiant distant different"
                )

            self.store.finish(
                tid,
                "DONE",
                amazon_id=aid,
            )

        except AuthenticationError:

            self.store.finish(
                tid,
                "UNCERTAIN",
                error="Authentication during upload"
            )

            raise

        except Exception as exc:

            # Par prudence, toute erreur apres le
            # checkpoint interdit un second POST.

            self.store.finish(
                tid,
                "UNCERTAIN",
                error=type(exc).__name__,
            )
