"""Run configured checks with console output and actual exit results."""

from __future__ import annotations

import logging
import os
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryFile
from typing import IO, TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from rail.adapters.processes import CommandError, run_process
from rail.application.contracts import Argument, NonblankText, OperationError
from rail.application.execution import report_progress
from rail.configuration import RuntimeConfig


if TYPE_CHECKING:
    from rail.application.contracts import Check


logger = logging.getLogger(name="workflow.checks")


class CheckResult(BaseModel):
    """Validate the recorded outcome of one check attempt.

    :attr name: the configured check label.
    :attr args: the literal command arguments.
    :attr exit_code: the process exit status, or None if execution could not finish.
    :attr details: an execution diagnostic when one was recorded.
    :attr output: the end of a failed attempt's output, when it was captured.
    """

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    name: NonblankText
    args: tuple[Argument, ...]
    exit_code: int | None
    details: str | None = None
    output: str | None = None


def _read_tail(*, log: IO[bytes]) -> str:
    """Decode the end of a captured check log.

    :param log: the file holding both output streams.

    :return: at most the configured number of trailing bytes as text.
    """
    size = log.seek(0, os.SEEK_END)
    log.seek(max(size - RuntimeConfig.CHECK_OUTPUT_TAIL_BYTES, 0))
    return log.read().decode(encoding="utf-8", errors="replace")


class CheckRecorder(BaseModel):
    """Run configured checks and collect their exit results.

    :attr root: the task folder.
    :attr timeout: the maximum duration of each child command.
    :attr capture_output: whether to keep failed output instead of printing it.
    :attr results: completed command attempts in execution order.
    """

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    root: Path
    timeout: int = Field(gt=0)
    capture_output: bool = False
    results: list[CheckResult] = Field(default_factory=list)

    def run_check(self, command: Check) -> None:
        """Execute one configured check attempt and reject its real nonzero exit.

        :param command: the project-owned command and retry allowance.

        :raises OperationError: if the completed check exits unsuccessfully.
        """
        logger.info("Running check: %s", command.name)
        report_progress(message=f"Running check: {command.name}")
        with ExitStack() as streams:
            log = (
                streams.enter_context(TemporaryFile(mode="w+b"))
                if self.capture_output
                else None
            )
            try:
                result = run_process(
                    args=command.args,
                    cwd=self.root,
                    timeout=self.timeout,
                    capture=False,
                    forward_to_stderr=True,
                    check_status=False,
                    project_environment=True,
                    log=log,
                )
            except CommandError as error:
                self._record(
                    command=command, exit_code=None, log=log, details=str(error)
                )
                raise
            self._record(command=command, exit_code=result.returncode, log=log)
        if result.returncode:
            hint = "" if self.capture_output else " See console output."
            raise OperationError(
                f"Check {command.name!r} exited {result.returncode}: "
                f"{' '.join(command.args)}.{hint}",
                code="check_failed",
            )

    def _record(
        self,
        *,
        command: Check,
        exit_code: int | None,
        log: IO[bytes] | None,
        details: str | None = None,
    ) -> None:
        """Store one attempt, keeping output only for a captured failure.

        :param command: the executed check.
        :param exit_code: the exit status, or None if execution could not finish.
        :param log: the captured output, or None when it went to the console.
        :param details: the execution diagnostic, when execution did not finish.
        """
        values: dict[str, object] = {
            "name": command.name,
            "args": command.args,
            "exit_code": exit_code,
        }
        if details is not None:
            values["details"] = details
        if log is not None and exit_code != 0:
            values["output"] = _read_tail(log=log)
        self.results.append(CheckResult.model_validate(obj=values))
