import fcntl
import time

from contextlib import contextmanager
from pathlib import Path

from .exceptions import (
    AmazonError,
    AuthenticationError,
    NotFoundError,
    TransientError,
    IntegrityError,
)


@contextmanager
def execution_lock(path):

    with Path(path).open("a") as lock:

        try:
            fcntl.flock(
                lock,
                fcntl.LOCK_EX | fcntl.LOCK_NB
            )

        except BlockingIOError:
            raise RuntimeError(
                "Un autre gestionnaire est actif"
            ) from None

        try:
            yield

        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class DownloadManager:

    def __init__(
        self,
        client,
        store,
        lock_path,
        max_attempts=3,
        delay=1.0,
    ):

        self.client = client
        self.store = store
        self.lock_path = lock_path
        self.max_attempts = max_attempts
        self.delay = delay

    def run(self, limit=10):

        with execution_lock(self.lock_path):

            return self._run(limit)

    def _run(self, limit):

        self.client.authenticate()

        self.store.recover()
        self.store.resume_auth()

        # Une seule tentative par fichier et par execution.
        tasks = self.store.ready()[:limit]

        print("Transferts selectionnes :", len(tasks))

        for index, task in enumerate(tasks, 1):

            tid = task["id"]

            print(
                f"\n[{index}/{len(tasks)}] "
                f"{task['filename']}",
                flush=True
            )

            if task["attempts"] >= self.max_attempts:

                self.store.finish(
                    tid, "FAILED", "Retry limit"
                )
                continue

            self.store.mark_running(tid)

            try:

                item = self.client.get_node(
                    task["amazon_id"]
                )

                cp = item.get("contentProperties") or {}

                if (
                    cp.get("size") != task["size"]
                    or str(cp.get("md5", "")).lower()
                    != task["md5"]
                ):
                    raise IntegrityError(
                        "Inventaire distant obsolete"
                    )

                result = self.client.download(
                    task["amazon_id"],
                    task["destination"],
                    metadata=item,
                )

                self.store.finish(tid, "DONE")

                print("OK :", result["status"])

            except AuthenticationError:

                self.store.pause_auth(tid)

                print("Session refusee : suspension")
                raise

            except (TransientError, NotFoundError) as exc:

                status = (
                    "FAILED"
                    if task["attempts"] + 1
                    >= self.max_attempts
                    else "RETRY"
                )

                self.store.finish(
                    tid,
                    status,
                    type(exc).__name__
                )

                print(status, ":", type(exc).__name__)

            except (AmazonError, OSError) as exc:

                self.store.finish(
                    tid,
                    "FAILED",
                    type(exc).__name__
                )

                print("FAILED :", type(exc).__name__)

            time.sleep(self.delay)
