"""Expose repository commands as ordinary Python calls shared with the CLI."""

from __future__ import annotations

import os
from contextlib import ExitStack
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from rail.adapters.checks import CheckRecorder
from rail.adapters.configuration import (
    add_configuration_ignore_rule,
    install_configuration,
    read_settings,
)
from rail.adapters.git.repository import Git, discover_git_root
from rail.adapters.github import GitHub
from rail.adapters.locking import lock_checkout, lock_repository
from rail.application.contracts import (
    FinishInput,
    OperationError,
    ReleaseOptions,
    WorkflowError,
)
from rail.application.workflow.checks import run_checks
from rail.application.workflow.finish import publish_feature
from rail.application.workflow.release import release_pull_request
from rail.application.workspaces import (
    create_branch as make_branch,
    create_worktree as make_worktree,
    inspect_workspace,
)
from rail.configuration import RuntimeConfig


if TYPE_CHECKING:
    from rail.application.contracts import InstallationSettings


def _open_repository(*, path: Path | None) -> Git:
    """Resolve the requested directory to an ordinary or linked checkout.

    :param path: a directory inside the checkout, or None for the current directory.

    :return: the checkout adapter with implicit hooks disabled.

    :raises OperationError: if the requested path has no containing Git repository.
    """
    root = discover_git_root(
        path=(path if path is not None else Path.cwd()).expanduser().resolve()
    )
    if root is None:
        raise OperationError(
            "No Git repository contains the requested path.", code="not_repository"
        )
    return Git(root=root)


def install(
    *,
    settings: InstallationSettings,
    path: Path | None = None,
    overwrite: bool = True,
    ignore_in_git: bool = False,
) -> tuple[bool, str]:
    """Install configuration without interactive prompts.

    :param settings: the complete validated repository and release choices.
    :param path: a checkout directory, or None to use the current directory.
    :param overwrite: whether an existing rail.toml may be replaced.
    :param ignore_in_git: whether to add rail.toml to .gitignore.

    :return: whether configuration was created and the saved line changes.

    :raises OperationError: if rail.toml exists and overwrite is not allowed.
    """
    repository = _open_repository(path=path)
    with lock_checkout(repository=repository, path=repository.root):
        if not overwrite and (repository.root / "rail.toml").exists():
            raise OperationError(
                "rail.toml already exists; set overwrite to replace it.",
                code="configuration_exists",
            )
        result = install_configuration(root=repository.root, settings=settings)
        if ignore_in_git:
            add_configuration_ignore_rule(root=repository.root)
        return result


def inspect(*, path: Path | None = None) -> dict[str, object]:
    """Read local checkout metadata using the saved project settings.

    :param path: a directory to inspect, or None to use the current directory.

    :return: workspace metadata with uncommitted files, or a null workspace
        outside Git.
    """
    root = discover_git_root(
        path=(path if path is not None else Path.cwd()).expanduser().resolve()
    )
    if root is None:
        return {"workspace": None}
    repository = Git(root=root)
    workspace = inspect_workspace(
        repository=repository, settings=read_settings(root=root)
    )
    return {"workspace": {**workspace, "files": repository.list_uncommitted_files()}}


def fetch(*, path: Path | None = None) -> dict[str, object]:
    """Fetch every Git remote's branches without moving local branches.

    :param path: a checkout directory, or None to use the current directory.

    :return: the absolute checkout path.
    """
    repository = _open_repository(path=path)
    with lock_repository(repository=repository):
        repository.remotes.fetch_remotes()
    return {"path": str(repository.root)}


def create_branch(*, name: str, path: Path | None = None) -> dict[str, object]:
    """Create a branch at the fetched configured base and switch the clean checkout.

    :param name: the new branch name.
    :param path: a source checkout directory, or None to use the current directory.

    :return: the source checkout path and new branch name.
    """
    repository = _open_repository(path=path)
    with (
        lock_checkout(repository=repository, path=repository.root),
        lock_repository(repository=repository),
    ):
        make_branch(
            repository=repository,
            settings=read_settings(root=repository.root),
            name=name,
        )
    return {"path": str(repository.root), "branch": name}


def create_worktree(
    *, destination: Path, branch: str, path: Path | None = None
) -> dict[str, object]:
    """Create a new branch and secondary checkout from the fetched configured base.

    :param destination: the new checkout directory.
    :param branch: the new feature branch name.
    :param path: a source checkout directory, or None to use the current directory.

    :return: the new checkout path and branch name.
    """
    repository = _open_repository(path=path)
    with lock_repository(repository=repository):
        created = make_worktree(
            repository=repository,
            settings=read_settings(root=repository.root),
            path=destination.expanduser().resolve(),
            branch=branch,
        )
    return {"path": str(created.root), "branch": branch}


def _dump_checks(*, recorder: CheckRecorder) -> list[dict[str, object]]:
    """Serialize the recorded check attempts.

    :param recorder: the recorder of the current operation.

    :return: the attempts in execution order.
    """
    return [
        result.model_dump(mode="json", exclude_unset=True)
        for result in recorder.results
    ]


def _attach_checks(*, error: WorkflowError, recorder: CheckRecorder) -> None:
    """Report executed commands with a failure when their output was captured.

    :param error: the failure being propagated.
    :param recorder: the recorder of the current operation.
    """
    if recorder.capture_output and recorder.results:
        error.details["checks"] = _dump_checks(recorder=recorder)


def check(
    *,
    path: Path | None = None,
    timeout: int = RuntimeConfig.CHECK_TIMEOUT_SECONDS,
    capture_output: bool = False,
) -> dict[str, object]:
    """Run the configured checks and return their attempts and final workspace.

    :param path: a checkout directory, or None to use the current directory.
    :param timeout: the maximum seconds per check attempt.
    :param capture_output: whether to return failed output instead of printing it.

    :return: workspace metadata and completed check attempts.
    """
    repository = _open_repository(path=path)
    with lock_checkout(repository=repository, path=repository.root):
        settings = read_settings(root=repository.root)
        recorder = CheckRecorder(
            root=repository.root, timeout=timeout, capture_output=capture_output
        )
        try:
            run_checks(checks=settings.checks, execute=recorder.run_check)
        except WorkflowError as error:
            _attach_checks(error=error, recorder=recorder)
            raise
        return {
            "workspace": inspect_workspace(repository=repository, settings=settings),
            "checks": _dump_checks(recorder=recorder),
        }


def finish(
    *,
    title: str,
    path: Path | None = None,
    body: str = "",
    timeout: int = RuntimeConfig.CHECK_TIMEOUT_SECONDS,
    capture_output: bool = False,
) -> dict[str, object]:
    """Save, rebase, check, squash, and publish the current feature PR.

    :param title: the final commit and PR title.
    :param path: a checkout directory, or None to use the current directory.
    :param body: the new PR description.
    :param timeout: the maximum seconds per check attempt.
    :param capture_output: whether to return failed output instead of printing it.

    :return: final workspace, PR identity, and completed check attempts.
    """
    request = FinishInput(title=title, body=body)
    repository = _open_repository(path=path)
    with lock_checkout(repository=repository, path=repository.root):
        settings = read_settings(root=repository.root)
        hosting = GitHub(
            root=repository.root,
            url=repository.remotes.read_remote_url(remote=settings.git.remote),
        )
        recorder = CheckRecorder(
            root=repository.root, timeout=timeout, capture_output=capture_output
        )
        try:
            selected, state = publish_feature(
                repository=repository,
                hosting=hosting,
                settings=settings,
                request=request,
                execute=recorder.run_check,
                lock_shared=partial(lock_repository, repository=repository),
            )
        except WorkflowError as error:
            _attach_checks(error=error, recorder=recorder)
            raise
        return {
            "workspace": inspect_workspace(
                repository=repository, settings=settings, state=state
            ),
            "pr": selected.model_dump(),
            "checks": _dump_checks(recorder=recorder),
        }


def release(
    *,
    path: Path | None = None,
    pr: int | None = None,
    tag: bool = False,
    delete_local_branch: bool = False,
    delete_remote_branch: bool = False,
    delete_worktree: bool = False,
) -> dict[str, object]:
    """Merge the checkout's PR and perform explicitly selected release actions.

    :param path: a task or primary checkout, or None to use the current directory.
    :param pr: the positive PR number; absent selects one PR for the current branch.
    :param tag: whether to publish the configured version tag.
    :param delete_local_branch: whether to delete the local PR branch.
    :param delete_remote_branch: whether to delete the remote PR branch.
    :param delete_worktree: whether to remove the PR's secondary worktree.

    :return: the merged PR identity, optional tag, and selected cleanup results.

    :raises OperationError: if the process directory is inside the Windows worktree
        selected for removal.
    """
    options = ReleaseOptions(
        number=pr,
        tag=tag,
        delete_local_branch=delete_local_branch,
        delete_remote_branch=delete_remote_branch,
        delete_worktree=delete_worktree,
    )
    repository = _open_repository(path=path)
    if (
        options.delete_worktree
        and os.name == "nt"
        and repository.root != repository.worktrees.list_checkouts()[0][0]
        and Path.cwd().resolve().is_relative_to(repository.root)
    ):
        raise OperationError(
            "Run release from outside the worktree and select it with --path.",
            code="invalid_request",
        )
    with ExitStack() as held:
        locked: set[Path] = set()

        def hold_checkout(*, path: Path) -> None:
            """Lock a checkout once for the rest of this release.

            :param path: the root of the checkout.
            """
            if path not in locked:
                held.enter_context(lock_checkout(repository=repository, path=path))
                locked.add(path)

        hold_checkout(path=repository.root)
        held.enter_context(lock_repository(repository=repository))
        settings = read_settings(root=repository.root)
        name, selected = release_pull_request(
            repository=repository,
            settings=settings,
            hosting=GitHub(
                root=repository.root,
                url=repository.remotes.read_remote_url(remote=settings.git.remote),
            ),
            options=options,
            today=datetime.now().astimezone().date(),
            hold_checkout=hold_checkout,
        )
        return {
            "pr": selected.model_dump(),
            "tag": name,
            "deleted_local_branch": options.delete_local_branch,
            "deleted_remote_branch": options.delete_remote_branch,
            "deleted_worktree": options.delete_worktree,
        }
