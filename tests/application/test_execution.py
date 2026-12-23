"""Exercise cancellation, checkout locks, and interrupted rebases."""

from __future__ import annotations

import sys
from threading import Timer
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from filelock import Timeout

from rail.adapters.git.repository import Git
from rail.adapters.locking import lock_checkout, lock_repository
from rail.adapters.processes import CommandError, run_process
from rail.api import check, fetch
from rail.application.contracts import WorkflowError
from rail.application.execution import (
    ExecutionControl,
    OperationCancelledError,
    use_execution,
)
from rail.configuration import RuntimeConfig
from tests.support.configuration import make_settings, write_settings
from tests.support.repository import create_task_checkout


if TYPE_CHECKING:
    import subprocess
    from pathlib import Path

    from tests.support.repository import Project


def test_controlled_process_completion_and_timeout(*, tmp_path: Path) -> None:
    """Context: a controlled operation runs processes that finish or expire.

    Invariants:
        - Completion returns the status and the deadline still applies.
        - A waiting process without a deadline completes.
    """
    sleeper = [sys.executable, "-c", "import time; time.sleep(0.5)"]
    with use_execution(control=ExecutionControl()):
        assert run_process(args=sleeper, cwd=tmp_path, timeout=None).returncode == 0
        with pytest.raises(expected_exception=CommandError, match="timed out"):
            run_process(args=sleeper, cwd=tmp_path, timeout=0.2)


def test_cancellation_stops_waiting(*, tmp_path: Path, project: Project) -> None:
    """Context: cancellation arrives during a process and during a lock wait.

    Invariants:
        - The running process and the lock wait end with a cancellation.
        - A cancelled operation starts no further processes.
    """
    control = ExecutionControl()
    Timer(interval=0.5, function=control.cancelled.set).start()
    with use_execution(control=control):
        with pytest.raises(expected_exception=OperationCancelledError):
            run_process(
                args=[sys.executable, "-c", "import time; time.sleep(60)"],
                cwd=tmp_path,
            )
        with pytest.raises(expected_exception=OperationCancelledError):
            run_process(args=[sys.executable, "-c", ""], cwd=tmp_path)
    waiting = ExecutionControl()
    Timer(interval=0.5, function=waiting.cancelled.set).start()
    with (
        lock_repository(repository=project.git),
        use_execution(control=waiting),
        pytest.raises(expected_exception=OperationCancelledError),
    ):
        fetch(path=project.git.root)


@pytest.mark.parametrize(argnames="controlled", argvalues=[False, True])
def test_shared_lock_waits(
    *, project: Project, monkeypatch: pytest.MonkeyPatch, controlled: bool
) -> None:
    """Context: another operation holds the shared lock.

    Invariants:
        - A short wait that expires is reported as busy.
    """
    monkeypatch.setattr(
        target=RuntimeConfig, name="SHARED_LOCK_TIMEOUT_SECONDS", value=0.3
    )
    control = ExecutionControl() if controlled else None
    with (
        lock_repository(repository=project.git),
        use_execution(control=control),
        pytest.raises(expected_exception=Timeout),
    ):
        fetch(path=project.git.root)
    assert fetch(path=project.git.root)


def test_checkouts_lock_independently(*, project: Project) -> None:
    """Context: one worktree is busy with a long operation.

    Invariants:
        - The same checkout is busy and another worktree stays usable.
    """
    task = create_task_checkout(project=project)
    write_settings(root=task.root, settings=make_settings(checks=()))
    write_settings(root=project.git.root, settings=make_settings(checks=()))
    with lock_checkout(repository=project.git, path=task.root):
        assert check(path=project.git.root)["checks"] == []
        assert fetch(path=task.root)
        with pytest.raises(expected_exception=Timeout):
            check(path=task.root)


def test_cancelled_rebase_is_aborted(
    *, git_project: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Context: cancellation interrupts a rebase that stopped midway.

    Invariants:
        - The rebase is aborted despite the cancellation, which propagates.
    """
    git = git_project
    git.run_command("switch", "--create", "feature")
    (git.root / "content.txt").write_text(data="feature\n", encoding="utf-8")
    git.commits.commit_changes(title="Feature")
    head = git.commits.read_head_commit()
    git.run_command("switch", "main")
    (git.root / "content.txt").write_text(data="main\n", encoding="utf-8")
    git.commits.commit_changes(title="Main")
    target = git.commits.read_head_commit()
    git.run_command("switch", "feature")
    original = git.run_command
    control = ExecutionControl()

    def interrupt(*args: str, **options: object) -> subprocess.CompletedProcess[str]:
        """Cancel the operation right after the rebase stops.

        :param args: the Git arguments.
        :param options: the runner options.

        :return: the real command result.

        :raises OperationCancelledError: in place of the rebase result.
        """
        if args[0] == "rebase" and "--abort" not in args:
            original(*args, allowed=(0, 1))
            control.cancelled.set()
            raise OperationCancelledError
        return original(*args, **options)

    monkeypatch.setattr(target=git, name="run_command", value=interrupt)
    with (
        use_execution(control=control),
        pytest.raises(expected_exception=WorkflowError, match="content.txt"),
    ):
        git.commits.rebase_onto_main(main_commit=target)
    assert git.branches.read_branch() == "feature"
    assert git.commits.read_head_commit() == head


def test_existing_rebase_is_preserved(*, git_project: Git) -> None:
    """Context: the user already has an unfinished rebase.

    Invariants:
        - The failing call leaves the user's rebase in place.
    """
    git = git_project
    state = git.root / ".git" / "rebase-merge"
    state.mkdir()
    with pytest.raises(expected_exception=CommandError):
        git.commits.rebase_onto_main(main_commit=git.commits.read_head_commit())
    assert state.is_dir()


def test_failure_before_rebase_state(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Context: Git rejects a rebase before creating any state.

    Invariants:
        - The original failure propagates.
    """
    git = Git(root=tmp_path)
    monkeypatch.setattr(target=git.commits, name="_is_rebasing", value=lambda: False)
    monkeypatch.setattr(
        target=git,
        name="run_command",
        value=Mock(side_effect=WorkflowError("Rejected")),
    )
    with pytest.raises(expected_exception=WorkflowError, match="Rejected"):
        git.commits.rebase_onto_main(main_commit="c" * 40)
