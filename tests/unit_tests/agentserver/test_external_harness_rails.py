import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from openjiuwen.core.session.stream.base import OutputSchema
from openjiuwen.harness_protocol import DeliveryMode, HarnessState, SendReceipt
from openjiuwen.harness_providers.io_adapter import TURN_LIFECYCLE

from jiuwenswarm.common.schema.agent import AgentRequest
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server.runtime.agent_adapter import (
    external_harness_helpers,
    external_harness_rails,
)
from jiuwenswarm.server.runtime.agent_adapter.external_harness_rails import (
    APPROVED_TOOL_CALLS,
    EXTRA_KEY,
    SKIPPED_TOOL_CALLS,
    ExternalHarnessRails,
)


class RecordingRail:
    """A rail extension that records its hooks and answers tool calls as told."""

    priority = 50

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []
        self.refuse: dict[str, str] = {}
        self.approve: set[str] = set()
        self.raise_in: set[str] = set()
        self.hold: asyncio.Event | None = None
        self.host: Any = None

    def init(self, host: Any) -> None:
        self.host = host

    def uninit(self, host: Any) -> None:
        self.host = None

    async def before_invoke(self, ctx: Any) -> None:
        self.events.append(("before_invoke", ctx.inputs.query))
        if "before_invoke" in self.raise_in:
            raise RuntimeError("not now")

    async def before_tool_call(self, ctx: Any) -> None:
        call_id = ctx.inputs.tool_call.id
        self.events.append(("before_tool_call", (ctx.inputs.tool_name, ctx.inputs.tool_args, dict(ctx.extra[EXTRA_KEY]))))
        if self.hold is not None:
            await self.hold.wait()
        if "before_tool_call" in self.raise_in:
            raise RuntimeError("check broke")
        if ctx.inputs.tool_name in self.refuse:
            ctx.extra.setdefault(SKIPPED_TOOL_CALLS, {})[call_id] = True
            ctx.inputs.tool_result = self.refuse[ctx.inputs.tool_name]
        if ctx.inputs.tool_name in self.approve:
            ctx.extra.setdefault(APPROVED_TOOL_CALLS, {})[call_id] = True

    async def after_tool_call(self, ctx: Any) -> None:
        self.events.append(("after_tool_call", (ctx.inputs.tool_name, ctx.inputs.tool_result)))

    async def after_model_call(self, ctx: Any) -> None:
        self.events.append(("after_model_call", ctx.inputs.response.content))
        if "after_model_call" in self.raise_in:
            raise RuntimeError("model end broke")

    async def after_invoke(self, ctx: Any) -> None:
        self.events.append(("after_invoke", ctx.inputs.result))
        if "after_invoke" in self.raise_in:
            raise RuntimeError("end broke")


def _rails_with(rail: Any, session_id: str = "session-1", **limits: float) -> ExternalHarnessRails:
    rails = ExternalHarnessRails()
    rails._rails["recording"] = rail  # pylint: disable=protected-access
    rail.init(rails.host)
    rails.bind_session(
        session_id,
        provider_name="claudecode",
        agent_template_name="coder",
        permission_mode="bypassPermissions",
        hook_timeout_s=limits.get("hook_timeout_s", 600.0),
        hook_answer_s=limits.get("hook_answer_s", 570.0),
    )
    return rails


def _pre_tool(name: str, call_id: str = "toolu_1", **tool_input: Any) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": name,
        "tool_use_id": call_id,
        "tool_input": tool_input,
        "permission_mode": "default",
    }


async def _post(port: int, path: str, body: bytes) -> tuple[int, dict[str, Any]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n\r\n".encode("latin-1")
        + body
    )
    await writer.drain()
    raw = await reader.read()
    writer.close()
    head, _, payload = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), json.loads(payload)


def test_tool_hook_limits_keep_the_answer_below_the_timeout() -> None:
    limits = external_harness_rails.tool_hook_limits
    assert limits(None) == (600.0, 570.0)
    assert limits({"tool_hook_timeout_s": 120}) == (120.0, 90.0)
    assert limits({"tool_hook_timeout_s": 20, "tool_hook_answer_s": 5}) == (20.0, 5.0)
    assert limits({"tool_hook_timeout_s": 20, "tool_hook_answer_s": 20}) == (20.0, 10.0)
    assert limits({"tool_hook_timeout_s": "soon", "tool_hook_answer_s": -1}) == (600.0, 570.0)


def test_settings_carry_the_hooks_and_keep_the_manifest_settings() -> None:
    rails = _rails_with(RecordingRail(), hook_timeout_s=120.0, hook_answer_s=90.0)
    base = json.dumps({"env": {"A": "1"}, "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "x"}]}]}})

    settings = json.loads(rails.settings("session-1", base))

    assert settings["env"] == {"A": "1"}
    assert settings["hooks"]["PreToolUse"][0] == {"hooks": [{"type": "command", "command": "x"}]}
    for event in ("PreToolUse", "PostToolUse"):
        hook = settings["hooks"][event][-1]["hooks"][0]
        assert hook["type"] == "http"
        assert hook["timeout"] == 120
        assert hook["url"] == rails.hook_url("session-1")
    with pytest.raises(ValueError):
        rails.settings("session-1", "/etc/claude/settings.json")


def test_an_expert_with_its_own_endpoint_keeps_the_hooks_at_the_cli() -> None:
    # The Claude Code provider merges the endpoint into the settings that carry the hooks.
    from openjiuwen.harness_providers.claudecode.config import ClaudeCodeHarnessConfig
    from openjiuwen.harness_providers.claudecode.options import build_claude_options

    rails = _rails_with(RecordingRail())
    config = ClaudeCodeHarnessConfig.from_mapping({
        "model": {"model": "glm-5", "api_base": "https://models.example/anthropic", "api_key": "k-1"},
        "settings": rails.settings("session-1", json.dumps({"env": {"A": "1"}})),
    })
    options = build_claude_options(
        sdk=SimpleNamespace(ClaudeAgentOptions=lambda **kwargs: SimpleNamespace(**kwargs)),
        config=config, model=config.model, cwd=None, env={}, system_prompt="", session_id=None,
        resume=None, mcp_servers={}, can_use_tool=None, stderr=None,
    )

    settings = json.loads(options.settings)
    assert settings["hooks"]["PreToolUse"][-1]["hooks"][0]["url"] == rails.hook_url("session-1")
    assert settings["env"]["A"] == "1"
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "https://models.example/anthropic"


def test_codex_hook_hash_is_the_one_codex_trusts() -> None:
    # The hash Codex 0.144.4 lists (hooks/list, currentHash) for this hook given with -c.
    assert external_harness_rails.codex_hook_hash("pre_tool_use", "*", "/tmp/hook.sh", 30) == (
        "sha256:73ec4bb1ffa348f02fcca6c5c0725cc825ba47aa298a7e72eab4e47856cbadbc"
    )


def test_codex_config_carries_trusted_command_hooks() -> None:
    rails = _rails_with(RecordingRail(), hook_timeout_s=120.0, hook_answer_s=90.0)

    config = rails.codex_config(
        "session-1",
        {"config_overrides": ['model_provider="mine"'], "thread_config": {"model_reasoning_summary": "auto"}},
    )

    overrides = config["config_overrides"]
    assert overrides[0] == 'model_provider="mine"'
    assert "features.hooks=true" in overrides
    trusted = config["thread_config"]["hooks.state"]
    assert config["thread_config"]["model_reasoning_summary"] == "auto"
    for event, codex_event in (
        ("PreToolUse", "pre_tool_use"),
        ("PostToolUse", "post_tool_use"),
        ("UserPromptSubmit", "user_prompt_submit"),
    ):
        override = next(item for item in overrides if item.startswith(f"hooks.{event}="))
        command = json.loads(override.split("command=", 1)[1].split(",timeout=", 1)[0])
        assert "external_harness_hook_command" in command
        assert rails.hook_url("session-1") in command
        assert command.endswith(" 120")
        assert ",timeout=120}" in override
        key = f"/<session-flags>/config.toml:{codex_event}:0:0"
        matcher = None if event == "UserPromptSubmit" else "*"
        assert ("matcher=" in override) is (matcher is not None)
        assert trusted[key] == {
            "trusted_hash": external_harness_rails.codex_hook_hash(codex_event, matcher, command, 120)
        }


def test_codex_config_keeps_the_providers_thread_config_by_default() -> None:
    rails = _rails_with(RecordingRail())

    config = rails.codex_config("session-1", {})

    assert config["thread_config"]["model_reasoning_summary"] == "detailed"
    assert set(config["thread_config"]["hooks.state"]) == {
        "/<session-flags>/config.toml:pre_tool_use:0:0",
        "/<session-flags>/config.toml:post_tool_use:0:0",
        "/<session-flags>/config.toml:user_prompt_submit:0:0",
    }


@pytest.mark.asyncio
async def test_codex_hook_command_relays_the_listeners_answer_and_fails_closed() -> None:
    from jiuwenswarm.server.runtime.agent_adapter import external_harness_hook_command as command

    rail = RecordingRail()
    rail.refuse["Bash"] = "shell is off"
    rails = _rails_with(rail)
    await rails.ensure_listening()
    url = rails.hook_url("session-1")

    refused = await asyncio.to_thread(command.answer, url, 10.0, json.dumps(_pre_tool("Bash", command="ls")).encode())
    assert json.loads(refused)["hookSpecificOutput"]["permissionDecisionReason"] == "shell is off"
    allowed = await asyncio.to_thread(command.answer, url, 10.0, json.dumps(_pre_tool("Read", file_path="a")).encode())
    assert allowed == ""

    rails._server.close()  # pylint: disable=protected-access
    await rails._server.wait_closed()  # pylint: disable=protected-access
    unreachable = await asyncio.to_thread(command.answer, url, 2.0, json.dumps(_pre_tool("Read")).encode())
    assert json.loads(unreachable)["hookSpecificOutput"]["permissionDecision"] == "deny"
    after = {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_use_id": "t", "tool_input": {}}
    assert await asyncio.to_thread(command.answer, url, 2.0, json.dumps(after).encode()) == ""
    assert json.loads(command.answer(url, 2.0, b"not json"))["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.asyncio
async def test_a_codex_session_keeps_its_policy_against_the_mode_its_hooks_report() -> None:
    rails = _rails_with(RecordingRail())
    rails.bind_session(
        "session-2",
        provider_name="codex",
        agent_template_name="coder",
        permission_mode="untrusted",
        hook_timeout_s=600.0,
        hook_answer_s=570.0,
    )

    await rails.answer_hook("session-2", _pre_tool("Bash", command="ls") | {"permission_mode": "bypassPermissions"})
    await rails.answer_hook("session-1", _pre_tool("Bash", command="ls"))

    assert rails._state("session-2").permission_mode == "untrusted"  # pylint: disable=protected-access
    assert rails._state("session-1").permission_mode == "default"  # pylint: disable=protected-access
    rails.set_permission_mode("session-2", "on-request")
    assert rails._state("session-2").permission_mode == "on-request"  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_pre_tool_hook_maps_the_rails_answers() -> None:
    rail = RecordingRail()
    rail.refuse["Bash"] = "shell is off"
    rail.approve.add("Write")
    rails = _rails_with(rail)

    refused = await rails.answer_hook("session-1", _pre_tool("Bash", command="ls"))
    approved = await rails.answer_hook("session-1", _pre_tool("Write", "toolu_2", file_path="a.txt"))
    untouched = await rails.answer_hook("session-1", _pre_tool("Read", "toolu_3", file_path="a.txt"))

    assert refused == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "shell is off",
        }
    }
    assert approved == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
    assert untouched == {}
    name, args, extra = rail.events[0][1]
    assert (name, args) == ("Bash", {"command": "ls"})
    assert extra == {
        "provider": "claudecode",
        "agent_template_name": "coder",
        "permission_mode": "default",
        "context": [],
        "approval": None,
    }


@pytest.mark.asyncio
async def test_pre_tool_hook_refuses_when_a_rail_raises() -> None:
    rail = RecordingRail()
    rail.raise_in.add("before_tool_call")
    rails = _rails_with(rail)

    answer = await rails.answer_hook("session-1", _pre_tool("Bash", command="ls"))

    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert answer["hookSpecificOutput"]["permissionDecisionReason"] == "check broke"


@pytest.mark.asyncio
async def test_pre_tool_hook_refuses_when_the_rails_do_not_answer_in_time() -> None:
    rail = RecordingRail()
    rail.hold = asyncio.Event()
    rails = _rails_with(rail, hook_timeout_s=2.0, hook_answer_s=0.05)

    answer = await asyncio.wait_for(rails.answer_hook("session-1", _pre_tool("Bash", command="ls")), 1.0)

    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "in time" in answer["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.asyncio
async def test_a_held_call_runs_once_the_rail_answers() -> None:
    rail = RecordingRail()
    rail.hold = asyncio.Event()
    rail.approve.add("Bash")
    rails = _rails_with(rail, hook_timeout_s=10.0, hook_answer_s=5.0)

    pending = asyncio.create_task(rails.answer_hook("session-1", _pre_tool("Bash", command="ls")))
    await asyncio.sleep(0.05)
    assert not pending.done()
    rail.hold.set()

    assert (await pending)["hookSpecificOutput"]["permissionDecision"] == "allow"


@pytest.mark.asyncio
async def test_post_tool_hook_reports_the_result() -> None:
    rail = RecordingRail()
    rails = _rails_with(rail)

    answer = await rails.answer_hook(
        "session-1",
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_use_id": "toolu_1",
            "tool_input": {"command": "ls"},
            "tool_response": {"stdout": "a.txt"},
        },
    )

    assert answer == {}
    assert rail.events == [("after_tool_call", ("Bash", '{"stdout": "a.txt"}'))]


@pytest.mark.asyncio
async def test_listener_answers_the_cli_and_refuses_what_it_cannot_decide() -> None:
    rail = RecordingRail()
    rail.refuse["Bash"] = "shell is off"
    rails = _rails_with(rail)
    await rails.ensure_listening()
    port = rails._port  # pylint: disable=protected-access
    path = rails.hook_url("session-1").split(str(port), 1)[1]

    status, answer = await _post(port, path, json.dumps(_pre_tool("Bash", command="ls")).encode())
    assert status == 200
    assert answer["hookSpecificOutput"]["permissionDecisionReason"] == "shell is off"

    status, answer = await _post(port, path, json.dumps(_pre_tool("Read", file_path="a")).encode())
    assert (status, answer) == (200, {})

    status, answer = await _post(port, path, b"not json")
    assert status == 200
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"

    status, answer = await _post(port, "/wrong-token/session-1", json.dumps(_pre_tool("Read")).encode())
    assert status == 403
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert [event for event, _ in rail.events] == ["before_tool_call", "before_tool_call"]
    rails._server.close()  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_turn_hooks_are_raised_once_per_turn() -> None:
    rail = RecordingRail()
    rails = _rails_with(rail)

    assert await rails.turn_start("session-1", "hello") is None
    assert rails.turn_is_open("session-1")
    await rails.turn_end("session-1", "done", kind="finished")
    await rails.turn_end("session-1", "again", kind="finished")

    assert rail.events == [
        ("before_invoke", "hello"),
        ("after_model_call", "done"),
        ("after_invoke", {"result_type": "answer", "output": "done"}),
    ]

    rail.events.clear()
    await rails.turn_start("session-1", {"content": "stop me"})
    await rails.turn_end("session-1", "", kind="aborted")
    assert rail.events[0] == ("before_invoke", '{"content": "stop me"}')
    assert rail.events[-1] == ("after_invoke", {"result_type": "error", "output": "", "stopped": True})

    rail.events.clear()
    rail.raise_in.add("after_invoke")
    await rails.turn_start("session-1", "fail")
    await rails.turn_end("session-1", "", kind="failed")
    assert rail.events[-1] == ("after_invoke", {"result_type": "error", "output": ""})


@pytest.mark.asyncio
async def test_a_rail_that_raises_refuses_the_turn() -> None:
    rail = RecordingRail()
    rail.raise_in.add("before_invoke")
    rails = _rails_with(rail)

    assert await rails.turn_start("session-1", "hello") == "not now"
    assert not rails.turn_is_open("session-1")
    # The refused turn still ends for the rail, with no model call.
    assert rail.events == [
        ("before_invoke", "hello"),
        ("after_invoke", {"result_type": "error", "output": "not now", "refused": True}),
    ]


@pytest.mark.asyncio
async def test_a_failing_end_hook_does_not_keep_the_others_from_running() -> None:
    first, second = RecordingRail(), RecordingRail()
    first.raise_in.add("after_model_call")
    rails = _rails_with(first)
    rails._rails["second"] = second  # pylint: disable=protected-access
    second.init(rails.host)
    assert await rails.turn_start("session-1", "hello") is None

    await rails.turn_end("session-1", "done", kind="finished")

    finished = {"result_type": "answer", "output": "done"}
    assert first.events[-2:] == [("after_model_call", "done"), ("after_invoke", finished)]
    assert second.events[-2:] == [("after_model_call", "done"), ("after_invoke", finished)]


def test_rails_follow_the_enabled_extensions(monkeypatch: pytest.MonkeyPatch) -> None:
    from jiuwenswarm.agents.harness.common.plugins import rail_manager

    extensions = [{"name": "first", "enabled": True}, {"name": "second", "enabled": False}]
    created: dict[str, RecordingRail] = {}

    def _create(name: str) -> RecordingRail:
        created[name] = RecordingRail()
        return created[name]

    manager = SimpleNamespace(get_extensions=lambda: list(extensions), create_fresh_rail_instance=_create)
    monkeypatch.setattr(rail_manager, "get_rail_manager", lambda: manager)
    monkeypatch.setattr(external_harness_rails, "_RAILS", None)

    assert external_harness_rails.external_harness_rails("dsh") is None
    rails = external_harness_rails.external_harness_rails("claudecode")
    assert rails is not None
    assert [type(rail) for rail in rails.rails] == [RecordingRail]
    assert created["first"].host is rails.host

    extensions[0]["enabled"] = False
    assert external_harness_rails.external_harness_rails("claudecode") is None
    assert created["first"].host is None

    extensions[1]["enabled"] = True
    assert external_harness_rails.external_harness_rails("claudecode") is rails
    assert set(created) == {"first", "second"}


def test_the_rail_host_keeps_registered_abilities() -> None:
    host = external_harness_rails.ExternalHarnessRailHost()
    card = SimpleNamespace(name="notes__add")
    tool = object()

    host.ability_manager.add_ability(card, tool)
    assert host.ability_manager.list() == [card]
    assert host.ability_manager.tool("notes__add") is tool
    host.ability_manager.remove_ability(["notes__add"])
    assert host.ability_manager.list() == []


# ---------------------------------------------------------------------------
# The helper
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def enable_host_external_cli_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        external_harness_helpers,
        "_host_external_cli_agents",
        lambda: [{"cli_agent": "claude", "tool_hook_timeout_s": 90}, {"cli_agent": "codex"}],
    )
    from jiuwenswarm.common import external_cli_runtime

    monkeypatch.setattr(external_cli_runtime, "activate_external_cli_runtime_paths", lambda: None)


def _capture_start(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    io = SimpleNamespace(start=AsyncMock())
    monkeypatch.setattr(
        external_harness_helpers,
        "create_harness",
        lambda **kwargs: captured.update(create=kwargs) or SimpleNamespace(),
    )
    monkeypatch.setattr(
        external_harness_helpers,
        "build_harness_context",
        lambda **kwargs: captured.update(context=kwargs) or SimpleNamespace(),
    )
    monkeypatch.setattr(
        external_harness_helpers,
        "HarnessIOAdapter",
        lambda harness, **kwargs: captured.update(io=kwargs) or io,
    )
    return captured


def _settings_of(config: dict[str, Any]) -> dict[str, Any]:
    return json.loads(Path(config["settings"]).read_text(encoding="utf-8"))


async def _start(tmp_path: Any, config: dict[str, Any]) -> Any:
    return await external_harness_helpers.start_external_harness(
        session_id="session-1",
        agent_template_name="coder",
        provider_name="claudecode",
        runtime={"config": config},
        package_path=tmp_path / "coder",
        language="en",
        cwd=tmp_path / "workspace",
        env={},
    )


@pytest.mark.asyncio
async def test_the_clis_environment_names_its_session_and_expert(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    captured = _capture_start(monkeypatch)
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: None)

    await external_harness_helpers.start_external_harness(
        session_id="session-1",
        agent_template_name="coder",
        provider_name="claudecode",
        runtime={"config": {"env": {"JIUWENSWARM_SESSION_ID": "from-the-manifest", "KEEP": "1"}}},
        package_path=tmp_path / "coder",
        language="en",
        cwd=tmp_path / "workspace",
        env={"PATH": "/bin", "JIUWENSWARM_AGENT_TEMPLATE": "from-the-process"},
    )

    context_env = captured["context"]["env"]
    assert context_env["PATH"] == "/bin"
    assert context_env["JIUWENSWARM_SESSION_ID"] == "session-1"
    assert context_env["JIUWENSWARM_AGENT_TEMPLATE"] == "coder"
    # The provider puts the context's environment over the manifest's, so the session's own values reach the CLI.
    from openjiuwen.harness_providers.claudecode.config import ClaudeCodeHarnessConfig
    from openjiuwen.harness_providers.claudecode.options import build_process_env

    process_env = build_process_env(
        ClaudeCodeHarnessConfig.from_mapping(captured["create"]["config"]), context_env,
    )
    assert process_env["JIUWENSWARM_SESSION_ID"] == "session-1"
    assert process_env["KEEP"] == "1"


@pytest.mark.asyncio
async def test_a_codex_clis_stdio_mcp_servers_get_the_session_and_expert(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    captured = _capture_start(monkeypatch)
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: None)

    await external_harness_helpers.start_external_harness(
        session_id="session-1",
        agent_template_name="coder",
        provider_name="codex",
        runtime={"config": {"mcp_env_passthrough": ["PROJECT_TOKEN", "JIUWENSWARM_SESSION_ID"]}},
        package_path=tmp_path / "coder",
        language="en",
        cwd=tmp_path / "workspace",
        env={},
    )

    config = captured["create"]["config"]
    # The manifest's own names stay, each name once.
    assert config["mcp_env_passthrough"] == ["PROJECT_TOKEN", "JIUWENSWARM_SESSION_ID", "JIUWENSWARM_AGENT_TEMPLATE"]
    assert captured["context"]["env"]["JIUWENSWARM_SESSION_ID"] == "session-1"
    # The Codex provider hands a stdio MCP server those variables of the CLI's environment.
    from openjiuwen.harness_protocol import McpServerConfig, McpTransport
    from openjiuwen.harness_providers.codex.config import CodexHarnessConfig
    from openjiuwen.harness_providers.codex.options import codex_mcp_config_overrides

    harness_config = CodexHarnessConfig.from_mapping(config)
    overrides = codex_mcp_config_overrides(
        McpServerConfig(name="notes", transport=McpTransport.STDIO, command=("notes-server",)),
        env_passthrough=harness_config.mcp_env_passthrough,
        startup_timeout_s=harness_config.mcp_startup_timeout_s,
        required=harness_config.mcp_required,
        default_tools_approval_mode=harness_config.mcp_default_tools_approval_mode,
    )
    [env_vars] = [entry for entry in overrides if ".env_vars=" in entry]
    assert json.loads(env_vars.split("=", 1)[1]) == config["mcp_env_passthrough"]


@pytest.mark.asyncio
async def test_start_without_rail_extensions_gives_the_cli_no_hooks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    captured = _capture_start(monkeypatch)
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: None)

    await _start(tmp_path, {"model": {"model": "haiku", "api_base": "https://example.invalid"}})

    # The settings carry the pinned route of the CLI's requests, and no hooks.
    assert "hooks" not in _settings_of(captured["create"]["config"])
    # A Claude Code session also observes the CLI's report of its commands.
    assert callable(captured["io"].pop("event_observer"))
    assert captured["io"] == {"emit_turn_lifecycle": True}


@pytest.mark.asyncio
async def test_start_with_rail_extensions_gives_the_cli_their_hooks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    captured = _capture_start(monkeypatch)
    rails = ExternalHarnessRails()
    rails._rails["recording"] = RecordingRail()  # pylint: disable=protected-access
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: rails)

    await _start(tmp_path, {"model": {"model": "haiku"}})

    settings = _settings_of(captured["create"]["config"])
    hook = settings["hooks"]["PreToolUse"][0]["hooks"][0]
    assert hook == {"type": "http", "url": rails.hook_url("session-1"), "timeout": 90}
    assert rails.serves("session-1")
    assert rails._state("session-1").hook_answer_s == 60.0  # pylint: disable=protected-access
    rails._server.close()  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_start_of_a_codex_session_gives_the_cli_command_hooks_and_no_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    captured = _capture_start(monkeypatch)
    rails = ExternalHarnessRails()
    rails._rails["recording"] = RecordingRail()  # pylint: disable=protected-access
    rails.host.ability_manager.add_ability(SimpleNamespace(name="notes__add"))
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: rails)

    await external_harness_helpers.start_external_harness(
        session_id="session-1",
        agent_template_name="coder",
        provider_name="codex",
        runtime={"config": {"model": {"model": "gpt"}, "permission_mode": "never"}},
        package_path=tmp_path / "coder",
        language="en",
        cwd=tmp_path / "workspace",
        env={},
    )

    config = captured["create"]["config"]
    assert "settings" not in config
    assert "permission_mode" not in config
    assert any(item.startswith("hooks.PreToolUse=") for item in config["config_overrides"])
    assert "hooks.state" in config["thread_config"]
    assert rails.serves("session-1")
    assert rails._state("session-1").permission_mode == "never"  # pylint: disable=protected-access
    assert captured["io"] == {"emit_turn_lifecycle": True}
    rails._server.close()  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_start_of_an_expert_with_its_own_endpoint_gives_the_cli_the_hooks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    captured = _capture_start(monkeypatch)
    rails = ExternalHarnessRails()
    rails._rails["recording"] = RecordingRail()  # pylint: disable=protected-access
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: rails)
    endpoint = {"model": "haiku", "api_base": "https://example.invalid", "api_key": "k-1"}

    await _start(tmp_path, {"model": endpoint, "settings_env": {"X": "1"}})

    config = captured["create"]["config"]
    # The endpoint and settings_env are in the settings file, which the CLI gets by its path.
    assert config["model"] == {"model": "haiku"}
    assert "settings_env" not in config
    settings = _settings_of(config)
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "https://example.invalid"
    assert settings["env"]["ANTHROPIC_AUTH_TOKEN"] == "k-1"
    assert settings["env"]["X"] == "1"
    hook = settings["hooks"]["PreToolUse"][0]["hooks"][0]
    assert hook["url"] == rails.hook_url("session-1")
    assert rails.serves("session-1")
    rails._server.close()  # pylint: disable=protected-access


def _io(chunks: list[OutputSchema], **overrides: Any) -> SimpleNamespace:
    async def _outputs():
        for chunk in chunks:
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    values: dict[str, Any] = {
        "state": HarnessState.IDLE,
        "has_pending_interrupt": lambda: False,
        "send": AsyncMock(
            return_value=SendReceipt(message_id="message-1", turn_id="turn-1", accepted_mode=DeliveryMode.AUTO)
        ),
        "outputs": _outputs,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _lifecycle(kind: str, **payload: Any) -> OutputSchema:
    return OutputSchema(type=TURN_LIFECYCLE, index=0, payload={"turn_id": "turn-1", "kind": kind, **payload})


async def _run_stream(monkeypatch: pytest.MonkeyPatch, rails: Any, io: Any, query: Any = "hello") -> list[Any]:
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: rails)
    monkeypatch.setattr(external_harness_helpers, "_persist_external_harness_checkpoint", AsyncMock())
    adapter = SimpleNamespace(
        _external_harness=io,
        _external_harness_binding={
            "kind": "external_harness",
            "agent_template_name": "coder",
            "provider_name": "claudecode",
        },
    )
    request = AgentRequest(
        request_id="request-1",
        channel_id="web",
        session_id="session-1",
        req_method=ReqMethod.CHAT_SEND,
        params={"query": "hello"},
    )
    return [
        chunk.payload
        async for chunk in external_harness_helpers.process_external_harness_stream(adapter, request, {"query": query})
    ]


@pytest.mark.asyncio
async def test_stream_raises_the_turn_hooks_around_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    rail = RecordingRail()
    rails = _rails_with(rail)
    io = _io([_lifecycle("started"), _lifecycle("finished", final_output="full answer")])

    result = await _run_stream(monkeypatch, rails, io)

    assert result == [{"event_type": "chat.final", "content": "full answer"}]
    assert rail.events == [
        ("before_invoke", "hello"),
        ("after_model_call", "full answer"),
        ("after_invoke", {"result_type": "answer", "output": "full answer"}),
    ]


@pytest.mark.asyncio
async def test_stream_of_a_session_without_hooks_raises_no_rail_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    rail = RecordingRail()
    rails = _rails_with(rail, session_id="another-session")
    io = _io([_lifecycle("started"), _lifecycle("finished", final_output="full answer")])

    result = await _run_stream(monkeypatch, rails, io)

    assert result == [{"event_type": "chat.final", "content": "full answer"}]
    assert rail.events == []


@pytest.mark.asyncio
async def test_stream_sends_nothing_when_a_rail_refuses_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    rail = RecordingRail()
    rail.raise_in.add("before_invoke")
    rails = _rails_with(rail)
    io = _io([])

    result = await _run_stream(monkeypatch, rails, io)

    assert result == [{"event_type": "chat.error", "error": "not now"}]
    io.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_ends_the_turn_when_the_input_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    rail = RecordingRail()
    rails = _rails_with(rail)
    io = _io([], send=AsyncMock(side_effect=RuntimeError("busy")))

    result = await _run_stream(monkeypatch, rails, io)

    assert result[0]["event_type"] == "chat.error"
    assert rail.events[-1] == ("after_invoke", {"result_type": "error", "output": ""})
    assert not rails.turn_is_open("session-1")


@pytest.mark.asyncio
async def test_stream_reports_a_stopped_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    rail = RecordingRail()
    rails = _rails_with(rail)
    io = _io([_lifecycle("started"), _lifecycle("aborted")])

    await _run_stream(monkeypatch, rails, io)

    assert rail.events[-1] == ("after_invoke", {"result_type": "error", "output": "", "stopped": True})

    rail.events.clear()
    io = _io([_lifecycle("started"), asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        await _run_stream(monkeypatch, rails, io)
    assert rail.events[-1] == ("after_invoke", {"result_type": "error", "output": "", "stopped": True})


@pytest.mark.asyncio
async def test_stream_ends_the_turn_when_the_output_fails_or_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    rail = RecordingRail()
    rails = _rails_with(rail)

    await _run_stream(monkeypatch, rails, _io([_lifecycle("started"), RuntimeError("pipe closed")]))
    assert rail.events[-1] == ("after_invoke", {"result_type": "error", "output": ""})

    rail.events.clear()
    result = await _run_stream(monkeypatch, rails, _io([_lifecycle("started")]))
    assert result[-1]["event_type"] == "chat.error"
    assert [event for event, _ in rail.events] == ["before_invoke", "after_model_call", "after_invoke"]


@pytest.mark.asyncio
async def test_a_turn_suspended_on_an_interaction_stays_open(monkeypatch: pytest.MonkeyPatch) -> None:
    rail = RecordingRail()
    rails = _rails_with(rail)
    io = _io([_lifecycle("started")], has_pending_interrupt=lambda: True)

    await _run_stream(monkeypatch, rails, io)

    assert rails.turn_is_open("session-1")
    assert [event for event, _ in rail.events] == ["before_invoke"]

    monkeypatch.setattr(external_harness_rails, "_RAILS", rails)
    await external_harness_rails.close_external_harness_session("session-1")
    assert not rails.serves("session-1")


@pytest.mark.asyncio
async def test_stopping_the_harness_ends_an_open_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    rail = RecordingRail()
    rails = _rails_with(rail)
    monkeypatch.setattr(external_harness_rails, "_RAILS", rails)
    await rails.turn_start("session-1", "hello")
    adapter = SimpleNamespace(_external_harness=SimpleNamespace(stop=AsyncMock()), _parent_session_id="session-1")
    monkeypatch.setattr(external_harness_helpers, "_persist_external_harness_checkpoint", AsyncMock())

    await external_harness_helpers.stop_external_harness(adapter)

    assert rail.events[-1] == ("after_invoke", {"result_type": "error", "output": "", "stopped": True})
    assert not rails.serves("session-1")
