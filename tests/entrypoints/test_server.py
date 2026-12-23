"""Exercise every MCP tool against real repositories and the stdio protocol."""

from __future__ import annotations

import json
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from queue import Queue
from threading import Thread
from time import monotonic, sleep
from typing import TYPE_CHECKING
from unittest.mock import Mock

import anyio
import psutil
import pytest
from filelock import Timeout
from mcp import Client

from rail.adapters.git.repository import Git
from rail.adapters.locking import lock_checkout
from rail.application.contracts import Check, PullRequest
from rail.configuration import RuntimeConfig
from rail.entrypoints.cli import run_cli
from rail.entrypoints.server import build_server, serve
from tests.support.configuration import make_settings, write_settings
from tests.support.repository import create_task_checkout


if TYPE_CHECKING:
    from collections.abc import Iterator

    from mcp.types import CallToolResult

    from tests.support.repository import Project


TOOLS = {
    "inspect",
    "fetch",
    "create_branch",
    "create_worktree",
    "check",
    "finish",
    "release",
    "install",
}


def call_tool(
    *, tool: str, arguments: dict[str, object], messages: list[str] | None = None
) -> CallToolResult:
    """Call one tool through the SDK client.

    :param tool: the tool name.
    :param arguments: the tool arguments.
    :param messages: receives progress messages, or None to skip progress.

    :return: the tool result.
    """

    async def observe(
        progress: float, total: float | None, message: str | None
    ) -> None:
        """Record one progress notification.

        :param progress: the notification counter.
        :param total: the unknown amount of work.
        :param message: the current step.
        """
        assert progress > 0 and total is None and messages is not None
        messages.append(str(message))

    async def run() -> CallToolResult:
        """Connect a client and perform the call.

        :return: the tool result.
        """
        async with Client(build_server()) as client:
            return await client.call_tool(
                tool,
                arguments,
                progress_callback=None if messages is None else observe,
            )

    return anyio.run(run)


def succeed(*, tool: str, **arguments: object) -> dict[str, object]:
    """Call a tool and require a successful versioned response.

    :param tool: the tool name.
    :param arguments: the tool arguments.

    :return: the operation result.
    """
    response = call_tool(tool=tool, arguments=arguments).structured_content
    assert response["version"] == 1 and response["ok"], response
    return response["result"]


def fail(*, tool: str, **arguments: object) -> dict[str, object]:
    """Call a tool and require a failed versioned response.

    :param tool: the tool name.
    :param arguments: the tool arguments.

    :return: the error object.
    """
    result = call_tool(tool=tool, arguments=arguments)
    response = result.structured_content
    assert result.is_error and response["version"] == 1 and not response["ok"]
    assert json.loads(result.content[0].text) == response
    return response["error"]


def python_check(*, name: str, code: str) -> Check:
    """Build a check running an inline Python program.

    :param name: the check label.
    :param code: the program text.

    :return: the check without retries.
    """
    return Check(name=name, args=(sys.executable, "-c", code), retries=0)


def test_tool_descriptions_and_annotations() -> None:
    """Context: a client lists the server's tools.

    Invariants:
        - Every operation has a description and described parameters.
        - Only inspect is read-only; destructive operations are marked.
    """

    async def run() -> None:
        """List and verify the tools."""
        async with Client(build_server()) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert set(tools) == TOOLS
        for tool in tools.values():
            assert tool.description
            assert all(
                "description" in parameter
                for parameter in tool.input_schema["properties"].values()
            )
        assert {n for n, t in tools.items() if t.annotations.read_only_hint} == {
            "inspect"
        }
        assert {n for n, t in tools.items() if t.annotations.destructive_hint} == {
            "check",
            "finish",
            "release",
            "install",
        }
        assert "all of them are committed" in tools["finish"].description

    anyio.run(run)


def test_unknown_package_version(*, monkeypatch: pytest.MonkeyPatch) -> None:
    """Context: the server runs from sources without installed metadata.

    Invariants:
        - A placeholder version is reported.
    """
    monkeypatch.setattr(
        target="rail.entrypoints.server.version",
        name=Mock(side_effect=PackageNotFoundError),
    )

    async def run() -> None:
        """Connect and read the server identity."""
        async with Client(build_server()) as client:
            assert client.server_info.version == "0.0.0"

    anyio.run(run)


def test_workspace_tools(*, project: Project, tmp_path: Path) -> None:
    """Context: a client prepares task checkouts by absolute paths.

    Invariants:
        - Fetch, branch, and worktree tools perform the CLI operations.
        - Inspect lists uncommitted files, including both sides of a rename.
        - Relative paths are rejected.
    """
    root = str(project.git.root)
    assert succeed(tool="fetch", path=root) == {"path": root}
    assert succeed(tool="create_branch", path=root, name="side")["branch"] == "side"
    assert project.git.branches.read_branch() == "side"
    created = succeed(
        tool="create_worktree",
        path=root,
        destination=str(project.workspace),
        branch="codex/task-17",
    )
    assert created == {"path": str(project.workspace), "branch": "codex/task-17"}
    task = Git(root=project.workspace)
    task.run_command("mv", "content.txt", "renamed.txt")
    (task.root / "new file.txt").write_text(data="new", encoding="utf-8")
    workspace = succeed(tool="inspect", path=str(task.root))["workspace"]
    assert sorted(workspace["files"]) == ["content.txt", "new file.txt", "renamed.txt"]
    assert workspace["dirty"]
    assert succeed(tool="inspect", path=str(tmp_path)) == {"workspace": None}
    for tool, arguments in (
        ("inspect", {"path": "."}),
        (
            "create_worktree",
            {"path": root, "destination": "relative", "branch": "other"},
        ),
    ):
        assert fail(tool=tool, **arguments)["code"] == "invalid_request"


def test_install_tool(*, git_project: Git) -> None:
    """Context: a client configures a repository.

    Invariants:
        - An existing configuration is preserved unless overwrite is set.
        - The file can be kept out of Git.
        - Invalid choices are reported as invalid requests.
    """
    choices = {
        "path": str(git_project.root),
        "remote": "origin",
        "main": "main",
        "policy": "semver",
        "prefix": "",
    }
    created = succeed(tool="install", **choices, ignore=True)
    assert created["created"] and 'remote = "origin"' in created["changes"]
    assert "/rail.toml" in (git_project.root / ".gitignore").read_text(encoding="utf-8")
    assert fail(tool="install", **choices)["code"] == "configuration_exists"
    replaced = succeed(tool="install", **{**choices, "prefix": "v"}, overwrite=True)
    assert not replaced["created"] and 'prefix = "v"' in replaced["changes"]
    error = fail(tool="install", **{**choices, "remote": ""}, overwrite=True)
    assert error["code"] == "invalid_request"


def test_check_tool_reports_failed_output(
    *, project: Project, capfd: pytest.CaptureFixture[str]
) -> None:
    """Context: checks print large output and one of them fails.

    Invariants:
        - A failure returns each command, exit code, and the end of its output.
        - Successful output is not returned, and nothing reaches stdout.
    """
    root = str(project.git.root)
    passing = python_check(name="Passing", code="print('fine')")
    write_settings(root=project.git.root, settings=make_settings(checks=(passing,)))
    result = succeed(tool="check", path=root)
    assert result["checks"] == [
        {"name": "Passing", "args": list(passing.args), "exit_code": 0}
    ]
    failing = python_check(
        name="Failing",
        code="import sys; print('x' * 40000); print('end', file=sys.stderr); "
        "sys.exit(3)",
    )
    write_settings(
        root=project.git.root, settings=make_settings(checks=(passing, failing))
    )
    error = fail(tool="check", path=root)
    assert error["code"] == "check_failed" and "console" not in error["message"]
    assert [attempt["exit_code"] for attempt in error["checks"]] == [0, 3]
    output = error["checks"][1]["output"]
    assert "end" in output and "x" * 100 in output
    assert len(output.encode()) <= RuntimeConfig.CHECK_OUTPUT_TAIL_BYTES
    assert capfd.readouterr().out == ""


def test_check_timeout_returns_output(*, project: Project) -> None:
    """Context: a check exceeds its deadline after printing.

    Invariants:
        - The attempt has no exit code and keeps the printed output.
    """
    slow = python_check(
        name="Slow",
        code="import time; print('started', flush=True); time.sleep(60)",
    )
    write_settings(root=project.git.root, settings=make_settings(checks=(slow,)))
    error = fail(tool="check", path=str(project.git.root), timeout=3)
    assert error["code"] == "operation_failed"
    assert error["checks"][0]["exit_code"] is None
    assert "started" in error["checks"][0]["output"]


def test_cancelled_call_waits_for_cleanup(*, project: Project, tmp_path: Path) -> None:
    """Context: a client abandons a running check.

    Invariants:
        - The processes stop and the checkout lock is free once the call ends.
    """
    record = tmp_path / "process.txt"
    program = (
        f"import os, time; open({str(record)!r}, 'w').write(str(os.getpid())); "
        "time.sleep(60)"
    )
    write_settings(
        root=project.git.root,
        settings=make_settings(checks=(python_check(name="Long", code=program),)),
    )

    async def run() -> None:
        """Cancel the call once the check has started."""
        async with Client(build_server()) as client, anyio.create_task_group() as group:

            async def call() -> None:
                """Start the long check."""
                await client.call_tool("check", {"path": str(project.git.root)})

            group.start_soon(call)
            with anyio.fail_after(60):
                while not (record.exists() and record.read_text(encoding="utf-8")):
                    await anyio.sleep(0.1)
            group.cancel_scope.cancel()

    anyio.run(run)
    pid = int(record.read_text(encoding="utf-8"))
    deadline = monotonic() + 30
    while psutil.pid_exists(pid=pid):
        assert monotonic() < deadline
        sleep(0.1)
    with lock_checkout(repository=project.git, path=project.git.root):
        assert record.exists()


def test_progress_notifications(
    *, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Context: a client asks for progress of a long check.

    Invariants:
        - The running step is reported, and repeated while it stays silent.
    """
    monkeypatch.setattr(
        target=RuntimeConfig, name="PROGRESS_INTERVAL_SECONDS", value=0.2
    )
    slow = python_check(name="Slow", code="import time; time.sleep(1.5)")
    write_settings(root=project.git.root, settings=make_settings(checks=(slow,)))
    messages: list[str] = []
    result = call_tool(
        tool="check", arguments={"path": str(project.git.root)}, messages=messages
    )
    assert not result.is_error
    assert messages.count("Running check: Slow") >= 2


def test_finish_tool_publishes(*, project: Project, tmp_path: Path) -> None:
    """Context: a client publishes a task worktree with a description file.

    Invariants:
        - Both description sources cannot be combined.
        - The PR and executed checks are returned.
    """
    task = create_task_checkout(project=project)
    (task.root / "feature.txt").write_text(data="feature", encoding="utf-8")
    description = tmp_path / "body.md"
    description.write_text(data="Description", encoding="utf-8")
    arguments = {"path": str(task.root), "title": "Feature"}
    error = fail(tool="finish", **arguments, body="text", body_file=str(description))
    assert error["code"] == "invalid_request"
    result = succeed(tool="finish", **arguments, body_file=str(description))
    assert result["pr"]["number"] == 1 and project.created == ["Feature"]
    assert result["workspace"]["dirty"] is False


def test_finish_tool_aborts_conflicts(*, project: Project) -> None:
    """Context: the integration branch changes a file the task also changed.

    Invariants:
        - Conflicting files are returned and the checkout is not rebasing.
        - The task edits remain in a wip commit on the branch.
    """
    task = create_task_checkout(project=project)
    (task.root / "content.txt").write_text(data="task\n", encoding="utf-8")
    (project.git.root / "content.txt").write_text(data="main\n", encoding="utf-8")
    project.git.commits.commit_changes(title="Main change")
    project.git.run_command("push", "origin", "main")
    error = fail(tool="finish", path=str(task.root), title="Feature")
    assert error["code"] == "rebase_conflict" and error["files"] == ["content.txt"]
    assert "checks" not in error
    assert task.branches.read_branch() == "codex/task-17"
    assert task.is_worktree_clean()
    assert (task.root / "content.txt").read_text(encoding="utf-8") == "task\n"
    assert task.run_command("log", "-1", "--format=%s").stdout.strip() == "wip"


def test_finish_tool_reports_failed_check(*, project: Project) -> None:
    """Context: a check fails during publication.

    Invariants:
        - The check's output is returned and nothing is published.
    """
    task = create_task_checkout(project=project)
    failing = python_check(name="Failing", code="print('broken'); raise SystemExit(1)")
    write_settings(root=task.root, settings=make_settings(checks=(failing,)))
    error = fail(tool="finish", path=str(task.root), title="Feature")
    assert error["code"] == "check_failed"
    assert "broken" in error["checks"][0]["output"]
    assert project.created == []


def test_release_tool_removes_worktree(
    *, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Context: a merged task is released from inside its own worktree path.

    Invariants:
        - The server removes the selected worktree and branch, also on Windows.
        - A running check in that worktree makes cleanup busy.
    """
    task = create_task_checkout(project=project)
    (task.root / "feature.txt").write_text(data="feature", encoding="utf-8")
    task.commits.commit_changes(title="Feature")
    head = task.commits.read_head_commit()
    project.git.run_command("merge", "--squash", "codex/task-17")
    project.git.run_command("commit", "--message", "Feature (#1)")
    project.git.run_command("push", "origin", "main")
    merged = PullRequest(
        number=1,
        url="https://github.com/example/project/pull/1",
        head="codex/task-17",
        base="main",
        state="MERGED",
        commit=project.git.commits.read_head_commit(),
        head_commit=head,
    )
    hosting = Mock()
    hosting.read_pull_request.return_value = merged
    monkeypatch.setattr(target="rail.commands.GitHub", name=Mock(return_value=hosting))
    arguments = {
        "path": str(task.root),
        "pr": 1,
        "delete_local_branch": True,
        "delete_worktree": True,
    }
    monkeypatch.chdir(path=project.git.root.parent)
    with lock_checkout(repository=project.git, path=task.root):
        assert fail(tool="release", **arguments)["code"] == "busy"
    assert task.root.exists()
    result = succeed(tool="release", **arguments)
    assert result["deleted_worktree"] and not task.root.exists()
    assert project.git.branches.read_branch_head(name="codex/task-17") is None


def test_serve_leaves_the_checkout(
    *, git_project: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Context: a client starts the server inside a checkout.

    Invariants:
        - The server moves its working directory out before serving over stdio.
    """
    monkeypatch.chdir(path=git_project.root)
    server = Mock()
    monkeypatch.setattr(
        target="rail.entrypoints.server.build_server", name=Mock(return_value=server)
    )
    serve()
    server.run.assert_called_once_with(transport="stdio")
    assert not Path.cwd().is_relative_to(git_project.root)


def test_command_starts_server(*, monkeypatch: pytest.MonkeyPatch) -> None:
    """Context: the CLI receives the mcp command.

    Invariants:
        - The server runs once and the command succeeds without output.
    """
    boundary = Mock()
    monkeypatch.setattr(target="rail.entrypoints.server.serve", name=boundary)
    assert run_cli(argv=["mcp"]) == 0
    boundary.assert_called_once_with()


class StdioServer:
    """Drive a real `rail mcp` process with newline-delimited JSON-RPC.

    :attr process: the server process.
    """

    def __init__(self) -> None:
        self.process = subprocess.Popen(
            args=[
                sys.executable,
                "-c",
                "from rail.entrypoints.cli import run_cli; "
                "raise SystemExit(run_cli(argv=['mcp']))",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding="utf-8",
        )
        self._lines: Queue[str] = Queue()
        Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        """Collect every line the server writes to stdout."""
        for line in self.process.stdout:
            self._lines.put(line)

    def send(self, **message: object) -> None:
        """Write one protocol message.

        :param message: the JSON-RPC members.
        """
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def receive(self, *, request: int) -> dict[str, object]:
        """Read protocol messages until the selected response.

        :param request: the request identifier.

        :return: the response message.
        """
        while True:
            message = json.loads(self._lines.get(timeout=60))
            assert message["jsonrpc"] == "2.0"
            if message.get("id") == request:
                return message


@pytest.fixture(name="stdio_server")
def start_stdio_server() -> Iterator[StdioServer]:
    """Start an initialized server and stop it after the scenario.

    :return: the connected server.
    """
    server = StdioServer()
    try:
        server.send(
            id=1,
            method="initialize",
            params={
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        )
        server.receive(request=1)
        server.send(method="notifications/initialized")
        yield server
    finally:
        server.process.stdin.close()
        assert server.process.wait(timeout=60) == 0


def test_stdio_carries_only_protocol(
    *, project: Project, stdio_server: StdioServer
) -> None:
    """Context: a check writes to both standard streams during a stdio call.

    Invariants:
        - Every stdout line is a protocol message.
    """
    noisy = python_check(name="Noisy", code="print('noise'); raise SystemExit(1)")
    write_settings(root=project.git.root, settings=make_settings(checks=(noisy,)))
    stdio_server.send(
        id=2,
        method="tools/call",
        params={"name": "check", "arguments": {"path": str(project.git.root)}},
    )
    response = stdio_server.receive(request=2)["result"]
    assert response["isError"]
    assert "noise" in response["structuredContent"]["error"]["checks"][0]["output"]


def test_cancelling_check_stops_processes(
    *, project: Project, tmp_path: Path, stdio_server: StdioServer
) -> None:
    """Context: a client cancels a check that started its own child process.

    Invariants:
        - Both processes stop and the checkout lock is released.
        - The server keeps serving requests.
    """
    record = tmp_path / "processes.json"
    program = (
        "import json, os, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(60)']); "
        f"open({str(record)!r}, 'w').write(json.dumps([os.getpid(), child.pid])); "
        "time.sleep(60)"
    )
    write_settings(
        root=project.git.root,
        settings=make_settings(checks=(python_check(name="Long", code=program),)),
    )
    stdio_server.send(
        id=2,
        method="tools/call",
        params={"name": "check", "arguments": {"path": str(project.git.root)}},
    )
    deadline = monotonic() + 60
    while not (record.exists() and record.read_text(encoding="utf-8")):
        assert monotonic() < deadline
        sleep(0.1)
    processes = [
        psutil.Process(pid=pid)
        for pid in json.loads(record.read_text(encoding="utf-8"))
    ]
    stdio_server.send(method="notifications/cancelled", params={"requestId": 2})
    _, alive = psutil.wait_procs(procs=processes, timeout=30)
    assert alive == []
    stdio_server.send(id=3, method="ping")
    assert "result" in stdio_server.receive(request=3)
    while True:
        try:
            with lock_checkout(repository=project.git, path=project.git.root):
                break
        except Timeout:
            assert monotonic() < deadline + 30
            sleep(0.1)
