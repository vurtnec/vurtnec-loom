"""Nonblocking, process-owned lock for cooperating PR action executors.

Keep the lock file: unlinking it lets another process lock a different inode.
Receipts, not this lock, determine whether an external action can be replayed.
"""

import asyncio
from contextlib import asynccontextmanager, contextmanager
import os
from pathlib import Path
import stat
from typing import Iterator


class ActionBusyError(RuntimeError):
    """Another executor holds the lock, or a legacy lock needs reconciliation."""


class LegacyActionLockError(ActionBusyError):
    """A legacy lock requires reconciliation, not waiting/retry."""


class ActionLockTimeout(ActionBusyError):
    """No action was started during the bounded wait."""


@asynccontextmanager
async def wait_for_action_lock(lock_file: Path, *, timeout: float = 300, interval: float = 2):
    """Wait cooperatively, retrying acquisition only, never the action body."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    next_notice = 0.0
    while True:
        manager = action_lock(lock_file)
        try:
            fd = manager.__enter__()
        except LegacyActionLockError:
            raise
        except ActionBusyError:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ActionLockTimeout("Timed out waiting for another PR action executor")
            if loop.time() >= next_notice:
                print("  Actions waiting: another review is publishing results; no writes started", flush=True)
                next_notice = loop.time() + 30
            await asyncio.sleep(min(interval, remaining))
            continue
        # Do not catch ActionBusyError raised inside the yielded action body.
        try:
            yield fd
        finally:
            manager.__exit__(None, None, None)
        return


@contextmanager
def action_lock(lock_file: Path) -> Iterator[int]:
    """Yield the locked FD; close it on every exit, including cancellation.

The caller can pass this FD to its action subprocess. Closing rather than
explicitly unlocking keeps the lock held if that subprocess outlives its parent.
Mac/Linux only; importing other scheduler features does not require fcntl.
"""
    import fcntl

    lock_file = Path(lock_file).expanduser()
    if not lock_file.is_absolute():
        raise ValueError("action_lock_file must be an absolute path")
    lock_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if lock_file.parent.resolve() != lock_file.parent:
        raise ValueError("action lock directory must not be symlinked")
    legacy_lock = lock_file.parent / "action.lock"
    if legacy_lock.exists() or legacy_lock.is_symlink():
        raise LegacyActionLockError("Legacy action.lock exists; reconcile it before migration")

    fd = os.open(lock_file, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("action lock must be a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ActionBusyError("Another PR action executor holds the lock") from exc
        # Do not silently coexist with an old directory-lock executor.
        if legacy_lock.exists() or legacy_lock.is_symlink():
            raise LegacyActionLockError("Legacy action.lock exists; no actions may start")
        yield fd
    finally:
        os.close(fd)
