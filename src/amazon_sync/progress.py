"""Cadence des evenements de progression JSONL des CLI console.

M01 : les CLI REMOTE_REFRESH et LOCAL_REFRESH transmettent la
progression reelle des operations moteur par des evenements
intermediaires "progress" sur leur canal stderr borne existant.
Ce gate limite leur frequence sans jamais inventer de progression :
la premiere progression observee ancre la fenetre sans emission,
les suivantes ne passent qu'apres au moins `interval` secondes
depuis la derniere emission. Sans appel effectif, aucune emission.
"""

import time

PROGRESS_INTERVAL_SECONDS = 5.0

# Reserve dans la limite cumulee de 64 Kio du canal stderr : les
# evenements de fin de phase (started/ok/failed) doivent toujours
# trouver la place, meme lorsque le budget des evenements
# "progress" est sature. Le pire cas des trois phases (collection,
# qualification, publication) tient largement sous cette reserve.
PROGRESS_RESERVE_BYTES = 2048


def notify_progress(callback, processed, total, **counters):

    """Appelle le callback de progression facultatif, sans propager
    ses exceptions.

    Seules les exceptions du callback de progression facultatif sont
    capturees : un callback defaillant ne doit jamais interrompre un
    traitement metier autrement valide. Les exceptions metier ne sont
    jamais masquees par ce helper ; un callback absent est un non-
    effet.
    """

    if callback is None:
        return

    try:
        callback(processed, total, **counters)
    except Exception:
        pass


class ProgressGate:

    def __init__(
        self,
        interval=PROGRESS_INTERVAL_SECONDS,
        clock=time.monotonic,
    ):
        self.interval = interval
        self.clock = clock
        self.last = None

    def allow(self):

        """True au plus une fois par fenetre ; jamais sans progression."""

        now = self.clock()

        if self.last is None:
            self.last = now
            return False

        if now - self.last >= self.interval:
            self.last = now
            return True

        return False
