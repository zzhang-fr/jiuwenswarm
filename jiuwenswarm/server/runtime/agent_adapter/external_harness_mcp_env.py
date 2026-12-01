# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Start a stdio MCP server of a Claude Code session with a confined environment.

Claude Code starts each stdio MCP server with the CLI's whole environment,
which is the AgentServer's own. Swarm therefore hands the CLI each stdio
server of the expert's manifest as a command of this module: the module
starts the server with only

* the variables the server's configuration names in its ``env``,
* the names Swarm passes with ``--keep`` (the session's names), and
* a base a program needs to run: the variables the MCP SDK's stdio client
  gives a server Swarm starts itself (``mcp.client.stdio``), the locale and
  the temporary folder.

The launcher is this file, run by its absolute path with Swarm's own Python
in isolated mode without ``site`` (``-I -S``), with ``--keep=NAME`` options,
``--`` and the server's command. Python then reads no ``PYTHON*`` variable,
puts neither the working folder nor the file's folder on its import path and
loads no site-packages. The module imports only the standard library, so
nothing of the project or of the inherited environment is imported before
the environment is filtered, and the server starts as fast as it did before.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

MODULE = "jiuwenswarm.server.runtime.agent_adapter.external_harness_mcp_env"
_LAUNCHER = os.path.abspath(__file__)
_KEEP = "--keep="

if sys.platform == "win32":
    _BASE = frozenset({
        "APPDATA",
        "COMSPEC",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERNAME",
        "USERPROFILE",
    })
else:
    _BASE = frozenset({
        "HOME",
        "LANG",
        "LANGUAGE",
        "LOGNAME",
        "PATH",
        "SHELL",
        "TERM",
        "TMPDIR",
        "USER",
    })


def _key(name: str) -> str:
    # Windows names its variables without regard to case.
    return name.upper() if sys.platform == "win32" else name


def confined_environment(environ: Mapping[str, str], keep: Iterable[str]) -> dict[str, str]:
    """Return the part of ``environ`` a confined stdio MCP server gets."""
    names = {_key(name) for name in (*_BASE, *keep)}
    return {
        name: value
        for name, value in environ.items()
        if _key(name) in names or name.startswith("LC_")
    }


def confine_stdio_mcp_servers(context: Any, keep: Iterable[str]) -> Any:
    """Return ``context`` whose stdio MCP servers start through this module.

    Each server keeps the names of its own ``env`` and the names in ``keep``.
    A context without a stdio server is returned as it is.
    """
    from openjiuwen.harness_protocol import McpTransport

    kept = tuple(keep)
    servers = tuple(getattr(context, "mcp_servers", ()) or ())

    def stdio(server: Any) -> bool:
        return getattr(server, "transport", None) is McpTransport.STDIO

    if not any(stdio(server) for server in servers):
        return context
    confined = tuple(
        dataclasses.replace(server, command=launcher_command(server.command, (*server.env, *kept)))
        if stdio(server)
        else server
        for server in servers
    )
    return dataclasses.replace(context, mcp_servers=confined)


def launcher_command(command: Sequence[str], keep: Iterable[str]) -> tuple[str, ...]:
    """Return the command that starts ``command`` through this module.

    The module runs as a file, by its absolute path, in isolated mode without
    ``site``, so its own start reads nothing of the project or of the
    inherited Python settings.
    """
    names = sorted(set(keep))
    return (sys.executable, "-I", "-S", _LAUNCHER, *(f"{_KEEP}{name}" for name in names), "--", *command)


def _parse(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    args = list(argv)
    keep: list[str] = []
    while args and args[0] != "--":
        option = args.pop(0)
        if not option.startswith(_KEEP):
            raise ValueError(f"unknown option {option!r}")
        keep.append(option[len(_KEEP):])
    if len(args) < 2:
        raise ValueError("expected -- and the server's command")
    return keep, args[1:]


def main(argv: Sequence[str] | None = None) -> int:
    """Start the server named after ``--`` with the confined environment."""
    try:
        keep, command = _parse(sys.argv[1:] if argv is None else argv)
    except ValueError as exc:
        print(f"{MODULE}: {exc}", file=sys.stderr)
        return 2
    env = confined_environment(os.environ, keep)
    if sys.platform == "win32":
        # Windows has no exec; the child shares this process's standard streams.
        executable = shutil.which(command[0], path=env.get("PATH")) or command[0]
        return subprocess.call([executable, *command[1:]], env=env)
    try:
        os.execvpe(command[0], command, env)
    except OSError as exc:
        print(f"{MODULE}: cannot start {command[0]!r}: {exc}", file=sys.stderr)
        return 127
    return 0  # pragma: no cover - execvpe does not return


if __name__ == "__main__":
    sys.exit(main())
