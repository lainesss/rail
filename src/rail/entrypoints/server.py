"""Expose every repository operation as an MCP tool over stdio."""

from __future__ import annotations

import json
import os
import tempfile
from functools import partial
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import anyio
from filelock import Timeout
from mcp.server import mcpserver
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from rail import commands
from rail.application.contracts import (
    InstallationSettings,
    OperationError,
    WorkflowError,
)
from rail.application.execution import (
    ExecutionControl,
    OperationCancelledError,
    use_execution,
)
from rail.configuration import RuntimeConfig
from rail.entrypoints.errors import describe_error


if TYPE_CHECKING:
    from collections.abc import Callable


RepositoryPath = Annotated[
    str, Field(description="Absolute path of a directory inside the checkout.")
]
CheckTimeout = Annotated[
    int, Field(gt=0, description="Maximum seconds per check attempt.")
]


def _resolve_path(*, value: str, name: str) -> Path:
    """Accept only paths that do not depend on the server's working directory.

    :param value: the requested path, optionally starting with a home marker.
    :param name: the tool parameter holding the path.

    :return: the absolute path.

    :raises OperationError: if the path is relative.
    """
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise OperationError(
            f"{name} must be an absolute path.", code="invalid_request"
        )
    return path


def _execute(
    *, operation: Callable[[], dict[str, object]], control: ExecutionControl
) -> CallToolResult:
    """Run one operation and wrap its outcome like the CLI's JSON output.

    :param operation: the repository operation with its arguments applied.
    :param control: the cancellation and progress state of this call.

    :return: the tool result holding the versioned response.
    """
    try:
        with use_execution(control=control):
            response: dict[str, object] = {
                "version": 1,
                "ok": True,
                "result": operation(),
            }
    except (
        WorkflowError,
        OSError,
        ValueError,
        Timeout,
        OperationCancelledError,
    ) as error:
        response = {"version": 1, "ok": False, "error": describe_error(error=error)}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(response))],
        structured_content=response,
        is_error=not response["ok"],
    )


async def _report_progress(
    *, context: mcpserver.Context, control: ExecutionControl, finished: anyio.Event
) -> None:
    """Notify the client of new steps, and periodically during long ones.

    :param context: the request that may have asked for progress.
    :param control: the state updated by the running operation.
    :param finished: set when the operation returns.
    """
    count = 0
    reported = control.message
    due = anyio.current_time() + RuntimeConfig.PROGRESS_INTERVAL_SECONDS
    while not finished.is_set():
        with anyio.move_on_after(RuntimeConfig.CANCEL_POLL_SECONDS):
            await finished.wait()
        if control.message != reported or anyio.current_time() >= due:
            count += 1
            reported = control.message
            due = anyio.current_time() + RuntimeConfig.PROGRESS_INTERVAL_SECONDS
            await context.report_progress(progress=count, message=reported)


async def _call(
    *, context: mcpserver.Context, operation: Callable[[], dict[str, object]]
) -> CallToolResult:
    """Run an operation off the event loop and stop it if the call is cancelled.

    A cancelled call returns only after the started processes have stopped and
    the locks are released.

    :param context: the current request.
    :param operation: the repository operation with its arguments applied.

    :return: the tool result of the completed operation.
    """
    control = ExecutionControl()
    finished = anyio.Event()
    results: list[CallToolResult] = []

    async def run() -> None:
        """Wait for the worker thread even while the call is being cancelled."""
        with anyio.CancelScope(shield=True):
            results.append(
                await anyio.to_thread.run_sync(
                    partial(_execute, operation=operation, control=control)
                )
            )
            finished.set()

    async with anyio.create_task_group() as group:
        group.start_soon(run)
        try:
            await _report_progress(context=context, control=control, finished=finished)
        finally:
            if not finished.is_set():
                control.cancelled.set()
    return results[0]


async def inspect(
    *, context: mcpserver.Context, path: RepositoryPath
) -> CallToolResult:
    """Read checkout state.

    :param context: the current request.
    :param path: a directory inside the checkout.

    :return: the versioned response.
    """

    def operation() -> dict[str, object]:
        """Inspect the selected directory.

        :return: the workspace metadata.
        """
        return commands.inspect(path=_resolve_path(value=path, name="path"))

    return await _call(context=context, operation=operation)


async def fetch(*, context: mcpserver.Context, path: RepositoryPath) -> CallToolResult:
    """Fetch remote branches.

    :param context: the current request.
    :param path: a directory inside the checkout.

    :return: the versioned response.
    """

    def operation() -> dict[str, object]:
        """Fetch for the selected checkout.

        :return: the checkout path.
        """
        return commands.fetch(path=_resolve_path(value=path, name="path"))

    return await _call(context=context, operation=operation)


async def create_branch(
    *,
    context: mcpserver.Context,
    path: RepositoryPath,
    name: Annotated[str, Field(description="New branch name.")],
) -> CallToolResult:
    """Create a task branch and switch to it.

    :param context: the current request.
    :param path: a directory inside the checkout.
    :param name: the new branch name.

    :return: the versioned response.
    """

    def operation() -> dict[str, object]:
        """Create the branch from the fetched base.

        :return: the checkout path and branch name.
        """
        return commands.create_branch(
            name=name, path=_resolve_path(value=path, name="path")
        )

    return await _call(context=context, operation=operation)


async def create_worktree(
    *,
    context: mcpserver.Context,
    path: RepositoryPath,
    destination: Annotated[
        str, Field(description="Absolute path of the new worktree directory.")
    ],
    branch: Annotated[str, Field(description="New branch name.")],
) -> CallToolResult:
    """Create a task worktree.

    :param context: the current request.
    :param path: a directory inside the source checkout.
    :param destination: the new checkout directory.
    :param branch: the new branch name.

    :return: the versioned response.
    """

    def operation() -> dict[str, object]:
        """Create the worktree from the fetched base.

        :return: the new checkout path and branch name.
        """
        return commands.create_worktree(
            destination=_resolve_path(value=destination, name="destination"),
            branch=branch,
            path=_resolve_path(value=path, name="path"),
        )

    return await _call(context=context, operation=operation)


async def check(
    *,
    context: mcpserver.Context,
    path: RepositoryPath,
    timeout: CheckTimeout = RuntimeConfig.CHECK_TIMEOUT_SECONDS,
) -> CallToolResult:
    """Run configured checks.

    :param context: the current request.
    :param path: a directory inside the checkout.
    :param timeout: the maximum seconds per check attempt.

    :return: the versioned response.
    """

    def operation() -> dict[str, object]:
        """Run the checks, keeping failed output.

        :return: the workspace and check attempts.
        """
        return commands.check(
            path=_resolve_path(value=path, name="path"),
            timeout=timeout,
            capture_output=True,
        )

    return await _call(context=context, operation=operation)


async def finish(
    *,
    context: mcpserver.Context,
    path: RepositoryPath,
    title: Annotated[str, Field(description="PR title and final commit subject.")],
    body: Annotated[str, Field(description="PR description.")] = "",
    body_file: Annotated[
        str | None,
        Field(
            description="Absolute path of a UTF-8 description file, instead of body."
        ),
    ] = None,
    timeout: CheckTimeout = RuntimeConfig.CHECK_TIMEOUT_SECONDS,
) -> CallToolResult:
    """Publish the feature pull request.

    :param context: the current request.
    :param path: a directory inside the feature checkout.
    :param title: the final commit and PR title.
    :param body: the PR description.
    :param body_file: a description file replacing the literal body.
    :param timeout: the maximum seconds per check attempt.

    :return: the versioned response.
    """

    def operation() -> dict[str, object]:
        """Read the description and publish.

        :return: the workspace, PR identity, and check attempts.

        :raises OperationError: if both description sources are given.
        """
        description = body
        if body_file is not None:
            if body:
                raise OperationError(
                    "Use either body or body_file.", code="invalid_request"
                )
            description = _resolve_path(value=body_file, name="body_file").read_text(
                encoding="utf-8-sig"
            )
        return commands.finish(
            title=title,
            path=_resolve_path(value=path, name="path"),
            body=description,
            timeout=timeout,
            capture_output=True,
        )

    return await _call(context=context, operation=operation)


async def release(
    *,
    context: mcpserver.Context,
    path: RepositoryPath,
    pr: Annotated[
        int | None,
        Field(gt=0, description="PR number; omit to use the current branch's PR."),
    ] = None,
    tag: Annotated[bool, Field(description="Publish the version tag.")] = False,
    delete_local_branch: Annotated[
        bool, Field(description="Delete the local PR branch.")
    ] = False,
    delete_remote_branch: Annotated[
        bool, Field(description="Delete the remote PR branch.")
    ] = False,
    delete_worktree: Annotated[
        bool, Field(description="Remove the PR's secondary worktree.")
    ] = False,
) -> CallToolResult:
    """Merge the pull request.

    :param context: the current request.
    :param path: a task or primary checkout.
    :param pr: the PR number.
    :param tag: whether to publish the version tag.
    :param delete_local_branch: whether to delete the local PR branch.
    :param delete_remote_branch: whether to delete the remote PR branch.
    :param delete_worktree: whether to remove the PR's worktree.

    :return: the versioned response.
    """

    def operation() -> dict[str, object]:
        """Release with the selected cleanup.

        :return: the merged PR, tag, and cleanup results.
        """
        return commands.release(
            path=_resolve_path(value=path, name="path"),
            pr=pr,
            tag=tag,
            delete_local_branch=delete_local_branch,
            delete_remote_branch=delete_remote_branch,
            delete_worktree=delete_worktree,
        )

    return await _call(context=context, operation=operation)


async def install(
    *,
    context: mcpserver.Context,
    path: RepositoryPath,
    remote: Annotated[str, Field(description="Git remote name.")],
    main: Annotated[str, Field(description="Integration branch.")],
    policy: Annotated[
        Literal["semver", "calver"], Field(description="Release version policy.")
    ],
    prefix: Annotated[str, Field(description="Release tag prefix, may be empty.")],
    overwrite: Annotated[
        bool, Field(description="Replace an existing rail.toml.")
    ] = False,
    ignore: Annotated[
        bool, Field(description="Add rail.toml to .gitignore, keeping it out of Git.")
    ] = False,
) -> CallToolResult:
    """Write rail.toml.

    :param context: the current request.
    :param path: a directory inside the checkout.
    :param remote: the Git remote.
    :param main: the integration branch.
    :param policy: the version policy.
    :param prefix: the tag prefix.
    :param overwrite: whether to replace an existing configuration.
    :param ignore: whether to ignore the configuration in Git.

    :return: the versioned response.
    """

    def operation() -> dict[str, object]:
        """Validate the choices and save them.

        :return: whether the file was created and the saved line changes.
        """
        settings = InstallationSettings.model_validate(
            obj={
                "git": {"remote": remote, "main": main},
                "release": {"policy": policy, "prefix": prefix},
            }
        )
        created, changes = commands.install(
            settings=settings,
            path=_resolve_path(value=path, name="path"),
            overwrite=overwrite,
            ignore_in_git=ignore,
        )
        return {"created": created, "changes": changes}

    return await _call(context=context, operation=operation)


def build_server() -> mcpserver.MCPServer:
    """Register every operation with its description and behavior hints.

    :return: the server, ready to run.
    """
    try:
        installed_version = version(distribution_name="rail")
    except PackageNotFoundError:
        installed_version = "0.0.0"
    server = mcpserver.MCPServer(
        name="rail",
        version=installed_version,
        instructions=(
            "Git workflow operations: branches, worktrees, project checks, GitHub "
            "pull requests, and releases. Every path must be absolute. Results match "
            "the CLI's --json output. The usual cycle is create_branch or "
            "create_worktree, then finish, then release. After a rebase_conflict, "
            "ask the user before resolving anything."
        ),
        log_level="WARNING",
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)
    additive = ToolAnnotations(
        read_only_hint=False, destructive_hint=False, open_world_hint=True
    )
    destructive = ToolAnnotations(
        read_only_hint=False, destructive_hint=True, open_world_hint=True
    )
    tools: tuple[tuple[Callable[..., object], ToolAnnotations, str], ...] = (
        (
            inspect,
            read_only,
            "Read the checkout's branch, head, and uncommitted files without network "
            "access or changes. Outside Git the workspace is null.",
        ),
        (
            fetch,
            additive,
            "Fetch all branches from all remotes without changing local branches or "
            "files.",
        ),
        (
            create_branch,
            additive,
            "Create a branch from the freshly fetched integration branch and switch "
            "the checkout to it. Requires a clean checkout.",
        ),
        (
            create_worktree,
            additive,
            "Create a new worktree and branch from the freshly fetched integration "
            "branch.",
        ),
        (
            check,
            destructive,
            "Run the commands listed in the checkout's rail.toml. They are arbitrary "
            "programs of that project and may change files. A failure returns each "
            "command, its exit code, and the end of its output.",
        ),
        (
            finish,
            destructive,
            "Commit all changes, rebase onto the integration branch, run the checks, "
            "squash to one commit, force-push, and create or reuse the pull request. "
            "Review the uncommitted files from inspect first: all of them are "
            "committed. A rebase conflict is aborted and returns the files.",
        ),
        (
            release,
            destructive,
            "Squash-merge the pull request into the integration branch. Tagging and "
            "branch or worktree deletion happen only when requested.",
        ),
        (
            install,
            destructive,
            "Write rail.toml with the given repository and release choices and a "
            "default Pre-commit check. Overwriting also replaces existing checks.",
        ),
    )
    for function, hints, description in tools:
        server.add_tool(fn=function, annotations=hints, description=description)
    return server


def serve() -> None:
    """Serve over stdio until the client disconnects."""
    # An inherited working directory inside a checkout would block removing it
    # on Windows.
    os.chdir(tempfile.gettempdir())
    build_server().run(transport="stdio")
