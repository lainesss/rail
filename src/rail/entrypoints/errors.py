"""Describe operation failures identically for every machine-readable client."""

from __future__ import annotations

from filelock import Timeout
from pydantic import ValidationError

from rail.application.contracts import OperationError, WorkflowError
from rail.application.execution import OperationCancelledError


def describe_error(*, error: BaseException) -> dict[str, object]:
    """Translate a failure into its stable category, message, and extra fields.

    :param error: the failure raised by an operation.

    :return: the error object of a machine-readable response.
    """
    interrupted = isinstance(error, (KeyboardInterrupt, OperationCancelledError))
    if isinstance(error, OperationError):
        category = error.code
    elif isinstance(error, ValidationError):
        category = "invalid_request"
    elif isinstance(error, Timeout):
        category = "busy"
    elif interrupted:
        category = "interrupted"
    else:
        category = "operation_failed"
    return {
        "code": category,
        "message": str(error) or "Interrupted; completed effects are preserved",
        **(error.details if isinstance(error, WorkflowError) else {}),
    }
