"""Register the command that serves Rail operations to an MCP client."""

from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import argparse

    from rail.entrypoints.arguments import CommandNamespace


def register_serve_command[Parser: argparse.ArgumentParser](
    *, commands: argparse._SubParsersAction[Parser]
) -> None:
    """Register the stdio MCP server command.

    :param commands: the root parser's command collection.
    """
    parser = commands.add_parser(
        "mcp", help="serve all operations to an MCP client over stdio"
    )
    parser.set_defaults(
        handler=run_serve_command, command_parser=parser, json_output=False
    )


def run_serve_command(namespace: CommandNamespace) -> None:
    """Serve until the client closes the connection.

    :param namespace: the selected command's parsed arguments.
    """
    del namespace
    # The SDK is slow to import, and only this command needs it.
    from rail.entrypoints.server import serve

    serve()
