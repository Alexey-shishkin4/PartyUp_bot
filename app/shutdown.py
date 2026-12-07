"""One deadline for graceful process shutdown, including runtime teardown."""

import os
from threading import Timer
from time import monotonic

SHUTDOWN_TIMEOUT = 100


def force_exit():
    # This can run while the event loop or logging handlers are blocked.
    try:
        os.set_blocking(2, False)
        os.write(2, b'{"level":"CRITICAL","logger":"app.shutdown","message":"Graceful shutdown deadline exceeded"}\n')
    except OSError:
        pass  # The diagnostic is best-effort if stderr is unavailable or full.
    finally:
        os._exit(1)


class ShutdownBudget:
    def __init__(self, *, timeout=SHUTDOWN_TIMEOUT, on_timeout=None):
        self.timeout = timeout
        self.on_timeout = on_timeout
        self.deadline = None
        self.unfinished_workers = ()

    def begin(self):
        if self.deadline is None:
            self.deadline = monotonic() + self.timeout
            if self.on_timeout is not None:
                # The CLI keeps this armed through asyncio.run and interpreter shutdown. A daemon timer
                # does not extend normal process lifetime, but still covers lingering executor threads.
                watchdog = Timer(self.remaining(), self.on_timeout)
                watchdog.daemon = True
                watchdog.start()

    def remaining(self):
        return max(0, self.deadline - monotonic())
