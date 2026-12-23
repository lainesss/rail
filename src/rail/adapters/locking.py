"""Serialize operations on one checkout and short changes of shared Git state."""

from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from time import monotonic
from typing import TYPE_CHECKING

from filelock import FileLock, Timeout

from rail.application.execution import current_execution, raise_if_cancelled
from rail.configuration import RuntimeConfig


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from rail.adapters.git.repository import Git


@contextmanager
def _hold(*, path: Path, timeout: float) -> Iterator[None]:
    """Hold one native file lock, staying responsive to cancellation.

    :param path: the lock file.
    :param timeout: the maximum seconds to wait for another holder.

    :return: a context releasing the lock on exit.

    :raises Timeout: if the lock stays held beyond the allowed wait.
    """
    lock = FileLock(lock_file=str(path))
    deadline = monotonic() + timeout
    while True:
        raise_if_cancelled()
        remaining = max(deadline - monotonic(), 0)
        if current_execution() is not None:
            remaining = min(remaining, RuntimeConfig.CANCEL_POLL_SECONDS)
        try:
            lock.acquire(timeout=remaining)
        except Timeout:
            if monotonic() >= deadline:
                raise
        else:
            break
    try:
        yield
    finally:
        lock.release()


@contextmanager
def lock_repository(*, repository: Git) -> Iterator[None]:
    """Guard a short change of state shared by every checkout, waiting for it.

    :param repository: any checkout in the shared repository.

    :return: a context holding the repository-wide lock.
    """
    with _hold(
        path=repository.read_common_directory() / "workflow.lock",
        timeout=RuntimeConfig.SHARED_LOCK_TIMEOUT_SECONDS,
    ):
        yield


@contextmanager
def lock_checkout(*, repository: Git, path: Path) -> Iterator[None]:
    """Guard one checkout's files without blocking other checkouts.

    The lock file lives in the common Git directory: an open file inside the
    checkout or its metadata would prevent removing the worktree on Windows.

    :param repository: any checkout in the shared repository.
    :param path: the root of the checkout to guard.

    :return: a context holding the checkout lock, which never waits.
    """
    identity = os.path.normcase(path.resolve()).encode()
    name = hashlib.sha256(identity).hexdigest()[:16]
    with _hold(
        path=repository.read_common_directory() / "checkout-locks" / f"{name}.lock",
        timeout=RuntimeConfig.LOCK_TIMEOUT_SECONDS,
    ):
        yield
