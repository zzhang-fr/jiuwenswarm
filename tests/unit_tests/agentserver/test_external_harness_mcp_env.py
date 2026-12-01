# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The environment a stdio MCP server of an External Harness session gets."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from openjiuwen.harness_protocol import HarnessContext, McpServerConfig, McpTransport

import jiuwenswarm
from jiuwenswarm.server.runtime.agent_adapter import external_harness_helpers
from jiuwenswarm.server.runtime.agent_adapter import external_harness_mcp_env as mcp_env

# A stdio MCP server that prints the names of its environment and exits.
_PRINT_ENV_NAMES = (sys.executable, "-c", "import json, os; print(json.dumps(sorted(os.environ)))")


@pytest.fixture(autouse=True)
def enable_host_external_cli_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        external_harness_helpers,
        "_host_external_cli_agents",
        lambda: [{"cli_agent": "claude"}, {"cli_agent": "codex"}],
    )
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: None)
    from jiuwenswarm.common import external_cli_runtime

    monkeypatch.setattr(external_cli_runtime, "activate_external_cli_runtime_paths", lambda: None)


def _cli_environment(**extra: str) -> dict[str, str]:
    """The environment a CLI starts its stdio MCP servers with: Swarm's own, and more."""
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": "/home/app",
        "LC_ALL": "C.UTF-8",
        "TMPDIR": "/tmp",
        "API_KEY": "model-key",
        "OPENROUTER_API_KEY": "router-key",
        "JIUWENSWARM_EXTENSION_CLI_AGENT_SERVER": "server-token",
        # An inherited Python setting; the launcher reads none.
        "PYTHONPATH": str(Path(jiuwenswarm.__file__).resolve().parents[1]),
    }
    environment.update(extra)
    return environment


def _names_seen_by(command: tuple[str, ...], environment: dict[str, str]) -> set[str]:
    completed = subprocess.run(
        list(command), env=environment, capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return set(json.loads(completed.stdout))


async def _started_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: str) -> Any:
    servers = (
        McpServerConfig(
            name="notes",
            transport=McpTransport.STDIO,
            command=_PRINT_ENV_NAMES,
            env={"NOTES_TOKEN": "notes-token"},
        ),
        McpServerConfig(name="search", transport=McpTransport.HTTP, url="https://example.invalid/mcp"),
    )

    def build_context(**kwargs: Any) -> HarnessContext:
        return HarnessContext(
            agent_name="coder",
            agent_id="external_harness:coder",
            host_session_id=kwargs["host_session_id"],
            system_prompt="",
            env=kwargs["env"],
            mcp_servers=servers,
        )

    io = SimpleNamespace(start=AsyncMock())
    monkeypatch.setattr(external_harness_helpers, "create_harness", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr(external_harness_helpers, "build_harness_context", build_context)
    monkeypatch.setattr(external_harness_helpers, "HarnessIOAdapter", lambda harness, **kwargs: io)

    await external_harness_helpers.start_external_harness(
        session_id="session-1",
        agent_template_name="coder",
        provider_name=provider,
        runtime={"config": {}},
        package_path=tmp_path / "coder",
        language="en",
        cwd=tmp_path / "workspace",
        env={},
    )
    [context] = io.start.await_args.args
    return context


@pytest.mark.asyncio
async def test_a_claude_sessions_stdio_mcp_server_gets_its_own_variables_and_a_base(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from openjiuwen.harness_providers.claudecode.options import mcp_servers_to_sdk

    context = await _started_context(monkeypatch, tmp_path, "claudecode")

    entries = mcp_servers_to_sdk(context.mcp_servers)
    assert entries["search"] == {"type": "http", "url": "https://example.invalid/mcp"}
    notes = entries["notes"]
    assert notes["env"] == {"NOTES_TOKEN": "notes-token"}
    # Claude Code starts the server with its whole environment and the server's own ``env`` over it.
    environment = _cli_environment(
        JIUWENSWARM_SESSION_ID="session-1",
        JIUWENSWARM_AGENT_TEMPLATE="coder",
        CLAUDE_CODE_SESSION_ID="claude-session",
        **notes["env"],
    )
    seen = _names_seen_by((notes["command"], *notes["args"]), environment)

    assert "API_KEY" not in seen
    assert "OPENROUTER_API_KEY" not in seen
    assert "JIUWENSWARM_EXTENSION_CLI_AGENT_SERVER" not in seen
    assert "PYTHONPATH" not in seen
    assert {
        "NOTES_TOKEN",
        "JIUWENSWARM_SESSION_ID",
        "JIUWENSWARM_AGENT_TEMPLATE",
        "CLAUDE_CODE_SESSION_ID",
        "PATH",
        "HOME",
        "LC_ALL",
    } <= seen


@pytest.mark.asyncio
async def test_a_codex_sessions_stdio_mcp_server_keeps_its_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Codex itself hands a stdio MCP server only a short default set and ``mcp_env_passthrough``.
    context = await _started_context(monkeypatch, tmp_path, "codex")

    [notes] = [server for server in context.mcp_servers if server.name == "notes"]
    assert notes.command == _PRINT_ENV_NAMES


def test_the_confined_environment_keeps_the_base_the_locale_and_the_named_variables() -> None:
    environment = {
        "PATH": "/bin",
        "HOME": "/home/app",
        "LANG": "C.UTF-8",
        "LC_CTYPE": "C.UTF-8",
        "TMPDIR": "/tmp",
        "NOTES_TOKEN": "notes-token",
        "API_KEY": "model-key",
    }

    confined = mcp_env.confined_environment(environment, ["NOTES_TOKEN", "ABSENT"])

    assert confined == {key: value for key, value in environment.items() if key != "API_KEY"}


def test_on_windows_the_stdio_mcp_servers_start_unwrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    # Windows has no exec: the launcher would stay the CLI's child, and a stop of it would leave the server running.
    server = McpServerConfig(name="notes", transport=McpTransport.STDIO, command=_PRINT_ENV_NAMES)
    context = SimpleNamespace(mcp_servers=(server,))
    monkeypatch.setattr(mcp_env.sys, "platform", "win32")

    assert mcp_env.confine_stdio_mcp_servers(context, ["JIUWENSWARM_SESSION_ID"]) is context
    assert mcp_env.main(["--", *_PRINT_ENV_NAMES]) == 2


def test_the_launcher_imports_nothing_from_the_project_or_the_inherited_python_settings(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()

    def planted(folder: Path, names: tuple[str, ...]) -> Path:
        folder.mkdir()
        for name in names:
            mark = marks / f"{folder.name}-{name}"
            (folder / f"{name}.py").write_text(f"open({str(mark)!r}, 'w').close()\n", encoding="utf-8")
        return folder

    # The server's working folder is the project's; an inherited PYTHONPATH names another folder.
    project = planted(tmp_path / "project", ("shutil", "subprocess", "dataclasses", "sitecustomize"))
    inherited = planted(tmp_path / "inherited", ("shutil", "subprocess", "sitecustomize", "usercustomize"))
    environment = _cli_environment(
        NOTES_TOKEN="notes-token",
        PYTHONPATH=os.pathsep.join((str(inherited), str(Path(jiuwenswarm.__file__).resolve().parents[1]))),
    )
    server = (sys.executable, "-I", "-c", "import json, os; print(json.dumps(sorted(os.environ)))")
    command = mcp_env.launcher_command(server, ["NOTES_TOKEN"])

    completed = subprocess.run(
        list(command), cwd=project, env=environment, capture_output=True, text=True, timeout=60, check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert sorted(path.name for path in marks.iterdir()) == []
    seen = set(json.loads(completed.stdout))
    assert "NOTES_TOKEN" in seen
    assert not {"PYTHONPATH", "API_KEY"} & seen
    assert command[:4] == (sys.executable, "-I", "-S", os.path.abspath(mcp_env.__file__))


def test_the_launcher_refuses_a_command_line_without_a_server() -> None:
    assert mcp_env.main(["--keep=NOTES_TOKEN"]) == 2
    assert mcp_env.main(["--unknown", "--", "server"]) == 2
