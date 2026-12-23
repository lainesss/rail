"""Carry cancellation and progress reporting through one long operation."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterator


class OperationCancelledError(BaseException):
    """Stop an operation its caller no longer waits for.

    It is not a workflow failure, so check retries and cleanup collection
    never absorb it.
    """


class ExecutionControl:
    """Share one operation's cancellation request and current progress message.

    :attr cancelled: set by the caller to stop the operation.
    :attr message: the latest step reported by the operation.
    """

    def __init__(self) -> None:
        self.cancelled = Event()
        self.message = "Working"


_current: ContextVar[ExecutionControl | None] = ContextVar("execution", default=None)


@contextmanager
def use_execution(*, control: ExecutionControl | None) -> Iterator[None]:
    """Apply a control to the enclosed calls.

    :param control: the control to observe, or None to run steps that must not
        be cancelled.

    :return: a context restoring the previous control on exit.
    """
    token = _current.set(control)
    try:
        yield
    finally:
        _current.reset(token)


def current_execution() -> ExecutionControl | None:
    """Read the control of the running operation.

    :return: the active control, or None for an uncontrolled call.
    """
    return _current.get()


def raise_if_cancelled() -> None:
    """Stop before further work once the caller has cancelled the operation.

    :raises OperationCancelledError: if cancellation was requested.
    """
    control = _current.get()
    if control is not None and control.cancelled.is_set():
        raise OperationCancelledError


def report_progress(*, message: str) -> None:
    """Publish the step now running to a caller that observes progress.

    :param message: a short human-readable step description.
    """
    control = _current.get()
    if control is not None:
        control.message = message
