"""One lock for the notes files, shared by threads and by processes (app, triage agent, dashboard, voice_to_text.py).

The operating system releases it if a process dies, so a crash can't leave the notes locked.
"""
import os
import threading
import time
from contextlib import contextmanager

import system

LOCK_FILE = system.STATE_DIR / "notes.lock"
_thread = threading.RLock()
_depth = 0  # only changed while _thread is held


def _try_lock(f) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


@contextmanager
def notes_lock(timeout: float = 10, required: bool = True):
    """Hold while changing a notes file. Nested use in one thread is fine. After `timeout` seconds it raises TimeoutError,
    or with required=False carries on without the lock (for plain appends: saving a note matters more)."""
    global _depth
    with _thread:
        f = None
        if _depth == 0:
            LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
            f = open(LOCK_FILE, "a+b")
        try:
            if f:
                deadline = time.monotonic() + timeout
                while not _try_lock(f):
                    if time.monotonic() > deadline:
                        if required:
                            raise TimeoutError("the notes are in use by another program; try again")
                        break
                    time.sleep(0.05)
            _depth += 1
            try:
                yield
            finally:
                _depth -= 1
        finally:
            if f:
                f.close()  # also releases the lock
