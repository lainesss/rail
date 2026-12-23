"""Check the installed package API and a consumer repository setup."""

from __future__ import annotations

import subprocess
import tomllib
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from pathlib import Path


def check_project(
    *, python: Path, command: list[str], consumer: Path, environment: dict[str, str]
) -> None:
    """Exercise the public API, then install and check in a new repository.

    :param python: the interpreter of the environment holding the installed wheel.
    :param command: the installed console command.
    :param consumer: the temporary folder outside the checkout.
    :param environment: the variables for running processes.

    :raises RuntimeError: when the installed configuration differs from the choices.
    """
    api_check = (
        "from rail import api\n"
        "expected = {\n"
        "    'install', 'inspect', 'fetch', 'create_branch',\n"
        "    'create_worktree', 'check', 'finish', 'release',\n"
        "}\n"
        "assert set(api.__all__) == expected\n"
        "assert all(callable(getattr(api, name)) for name in expected)\n"
        "assert api.inspect() == {'workspace': None}\n"
    )
    subprocess.run(
        args=[str(python), "-I", "-c", api_check],
        cwd=consumer,
        env=environment,
        check=True,
        timeout=30,
    )
    subprocess.run(
        args=["git", "init", "--initial-branch=main"],
        cwd=consumer,
        env=environment,
        check=True,
        timeout=30,
    )
    for answers in ("origin\nmain\nsemver\nv\n", "n\n"):
        subprocess.run(
            args=[*command, "install"],
            cwd=consumer,
            env=environment,
            input=answers,
            text=True,
            check=True,
            timeout=30,
        )
    configuration = consumer / "rail.toml"
    if not configuration.is_file():
        raise RuntimeError(
            "Installed package configuration was not generated correctly."
        )
    if (consumer / ".rail").exists():
        raise RuntimeError("Installation created the previous settings directory.")
    expected_configuration = {
        "git": {"remote": "origin", "main": "main"},
        "checks": {
            "commands": [
                {
                    "name": "Pre-commit",
                    "command": "pre-commit run --all-files",
                    "retries": 1,
                }
            ]
        },
        "release": {"policy": "semver", "prefix": "v"},
    }
    if (
        tomllib.loads(configuration.read_text(encoding="utf-8"))
        != expected_configuration
    ):
        raise RuntimeError("Installed configuration does not match the setup choices.")
    # Consumer projects choose their checks; this fixture needs no project tools.
    configuration.write_text(
        data=(
            '[git]\nremote = "origin"\nmain = "main"\n'
            "[checks]\ncommands = []\n"
            '[release]\npolicy = "semver"\nprefix = "v"\n'
        ),
        encoding="utf-8",
    )
    subprocess.run(
        args=[*command, "check"],
        cwd=consumer,
        env=environment,
        check=True,
        timeout=30,
    )
