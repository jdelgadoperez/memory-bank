from __future__ import annotations

import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import portalocker
import portalocker.exceptions

DEFAULT_LOCK_PATH = Path.home() / ".memory-bank" / "ingest.lock"
LOCK_RETRY_INTERVAL_SECONDS = 0.5


class IngestLockError(Exception):
    """Raised when the ingest lock is held by another process."""

    def __init__(self) -> None:
        super().__init__("Another ingest is already running. This run will be queued.")


@contextmanager
def acquire_ingest_lock(
    lock_path: Path | None = None,
    timeout_seconds: float | None = None,
) -> Generator[None, None, None]:
    """Hold an exclusive cross-process lock for the duration of the block.

    With no timeout the lock attempt fails immediately when contended. With a
    timeout, the attempt is retried until the deadline before giving up.
    Raises IngestLockError when the lock cannot be acquired.
    """
    resolved_path = lock_path or DEFAULT_LOCK_PATH
    resolved_path.parent.mkdir(parents=True, exist_ok=True)
    flags = portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING
    deadline = time.monotonic() + (timeout_seconds or 0)

    with resolved_path.open("a") as lock_file:
        while True:
            try:
                portalocker.lock(lock_file, flags)
                break
            except portalocker.exceptions.LockException as error:
                if time.monotonic() >= deadline:
                    raise IngestLockError from error
                time.sleep(LOCK_RETRY_INTERVAL_SECONDS)
        try:
            yield
        finally:
            portalocker.unlock(lock_file)
