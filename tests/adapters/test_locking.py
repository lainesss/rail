"""Exercise locking behavior with isolated repository resources."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from filelock import FileLock, Timeout

from rail.adapters.locking import lock_checkout
from rail.api import create_branch
from tests.support.repository import create_task_checkout


if TYPE_CHECKING:
    from tests.support.repository import Project


def test_repository_lock_rejects_concurrent_mutation(*, project: Project) -> None:
    """Context: another operation holds the shared repository lock.

    Invariants:
        - A second operation fails as busy before it creates a workspace.
    """
    lock = FileLock(
        lock_file=str(project.git.read_common_directory() / "workflow.lock")
    )
    with lock.acquire(timeout=0), pytest.raises(Timeout):
        create_task_checkout(project=project)
    assert not project.workspace.exists()


def test_busy_checkout_rejects_branch_creation(*, project: Project) -> None:
    """Context: a check or finish holds the checkout a new branch would switch.

    Invariants:
        - Creation fails as busy.
        - The checked out branch stays the same and no branch is created.
    """
    branch = project.git.branches.read_branch()
    with (
        lock_checkout(repository=project.git, path=project.git.root),
        pytest.raises(expected_exception=Timeout),
    ):
        create_branch(name="feature/blocked", path=project.git.root)
    assert project.git.branches.read_branch() == branch
    assert project.git.read_reference(reference="refs/heads/feature/blocked") is None
