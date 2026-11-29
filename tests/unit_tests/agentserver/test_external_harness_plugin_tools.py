import asyncio
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from openjiuwen.harness_protocol import (
    HostCapability,
    McpTransport,
    ToolApprovalDecision,
    ToolApprovalRequest,
)

from jiuwenswarm.server.runtime.agent_adapter import external_harness_helpers
from jiuwenswarm.server.runtime.agent_adapter.external_harness_rails import (
    EXTRA_KEY,
    MCP_SERVER_NAME,
    SKIPPED_TOOL_CALLS,
    ExternalHarnessRails,
    RailApprovalHandler,
)


class ToolRail:
    """A rail extension that registers tools, answers some calls and adds context."""

    priority = 50

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.answers: dict[str, str] = {}
        self.context: dict[str, list[str]] = {}

    def init(self, host: Any) -> None:
        del host

    async def before_invoke(self, ctx: Any) -> None:
        ctx.extra[EXTRA_KEY]["context"].extend(self.context.get(ctx.session.get_session_id(), []))

    async def before_tool_call(self, ctx: Any) -> None:
        call_id = ctx.inputs.tool_call.id
        self.calls.append((call_id, ctx.inputs.tool_name, ctx.inputs.tool_args))
        if ctx.inputs.tool_name in self.answers:
            ctx.extra.setdefault(SKIPPED_TOOL_CALLS, {})[call_id] = True
            ctx.inputs.tool_result = self.answers[ctx.inputs.tool_name]

    async def after_tool_call(self, ctx: Any) -> None:
        self.calls.append(("after", ctx.inputs.tool_name, ctx.inputs.tool_result))

    async def after_model_call(self, ctx: Any) -> None:
        del ctx

    async def after_invoke(self, ctx: Any) -> None:
        del ctx


def _card(name: str) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=f"{name} of a plugin",
        input_params={"type": "object", "properties": {"text": {"type": "string"}}},
    )


def _rails(rail: ToolRail, *sessions: str) -> ExternalHarnessRails:
    rails = ExternalHarnessRails()
    rails._rails["tools"] = rail  # pylint: disable=protected-access
    for session_id in sessions or ("session-1",):
        rails.bind_session(
            session_id,
            provider_name="claudecode",
            agent_template_name="coder",
            permission_mode="bypassPermissions",
            hook_timeout_s=600.0,
            hook_answer_s=570.0,
        )
    return rails


def _hook(kind: str, name: str, call_id: str, **tool_input: Any) -> dict[str, Any]:
    return {"hook_event_name": kind, "tool_name": name, "tool_use_id": call_id, "tool_input": tool_input}


@pytest.mark.asyncio
async def test_a_registered_tool_is_decided_once_in_its_body_with_the_clis_call_id() -> None:
    rail = ToolRail()
    rail.answers["notes__add"] = '{"added": 1}'
    rails = _rails(rail)
    rails.host.ability_manager.add_ability(_card("notes__add"))
    offered = f"mcp__{MCP_SERVER_NAME}__notes__add"

    before = await rails.answer_hook("session-1", _hook("PreToolUse", offered, "toolu_9", text="milk"))
    assert before == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
    assert rail.calls == []

    result = await rails.call_plugin_tool("session-1", "notes__add", {"text": "milk"})
    after = await rails.answer_hook("session-1", _hook("PostToolUse", offered, "toolu_9", text="milk"))

    assert result == '{"added": 1}'
    assert after == {}
    assert rail.calls == [("toolu_9", "notes__add", {"text": "milk"})]


@pytest.mark.asyncio
async def test_a_registered_tool_no_rail_answers_runs_its_tool_object() -> None:
    rail = ToolRail()
    rails = _rails(rail)
    tool = SimpleNamespace(invoke=AsyncMock(return_value={"ok": True}))
    rails.host.ability_manager.add_ability(_card("notes__list"), tool)
    rails.host.ability_manager.add_ability(_card("notes__bare"))
    broken = SimpleNamespace(invoke=AsyncMock(side_effect=RuntimeError("disk full")))
    rails.host.ability_manager.add_ability(_card("notes__broken"), broken)

    assert await rails.call_plugin_tool("session-1", "notes__list", {"text": "x"}) == '{"ok": true}'
    tool.invoke.assert_awaited_once_with({"text": "x"})
    assert "not available" in await rails.call_plugin_tool("session-1", "notes__bare", {})
    assert await rails.call_plugin_tool("session-1", "notes__broken", {}) == "The tool failed: disk full"
    assert [call[0].startswith("swarm-") for call in rail.calls] == [True, True, True]


@pytest.mark.asyncio
async def test_the_registered_tools_are_one_in_process_mcp_server() -> None:
    pytest.importorskip("claude_agent_sdk")
    rail = ToolRail()
    rail.answers["notes__add"] = "added"
    rails = _rails(rail)
    assert not rails.has_tools()
    rails.host.ability_manager.add_ability(_card("notes__add"))
    assert rails.has_tools()

    server = rails.mcp_server("session-1")

    assert server.name == MCP_SERVER_NAME == "swarm_plugins"
    assert server.transport is McpTransport.IN_PROCESS
    assert server.instance["type"] == "sdk"


@pytest.mark.asyncio
async def test_rails_loaded_a_moment_ago_get_time_to_register_their_tools() -> None:
    rails = _rails(ToolRail())
    rails._loaded_at = time.monotonic()  # pylint: disable=protected-access

    async def _register_later() -> None:
        await asyncio.sleep(0.1)
        rails.host.ability_manager.add_ability(_card("notes__add"))

    task = asyncio.create_task(_register_later())
    started = time.monotonic()
    await rails.settle_tools()
    await task

    assert rails.has_tools()
    assert time.monotonic() - started < 2.0

    settled = _rails(ToolRail())
    started = time.monotonic()
    await settled.settle_tools()
    assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_the_turns_plugin_context_reaches_the_cli_once_per_turn() -> None:
    rail = ToolRail()
    rail.context = {"session-1": ["You are called Ada.", "", "The project is atlas."], "session-2": ["Second."]}
    rails = _rails(rail, "session-1", "session-2", "session-3")
    prompt = {"hook_event_name": "UserPromptSubmit", "prompt": "hello"}

    for session_id in ("session-1", "session-2", "session-3"):
        assert await rails.turn_start(session_id, "hello") is None

    first = await rails.answer_hook("session-1", prompt)
    assert first == {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": "You are called Ada.\n\nThe project is atlas.",
        }
    }
    assert await rails.answer_hook("session-1", prompt) == {}
    assert (await rails.answer_hook("session-2", prompt))["hookSpecificOutput"]["additionalContext"] == "Second."
    assert await rails.answer_hook("session-3", prompt) == {}

    rail.context["session-3"] = ["Late."]
    await rails.turn_end("session-3", "", kind="finished")
    await rails.turn_start("session-3", "again")
    await rails.turn_end("session-3", "", kind="aborted")
    assert await rails.answer_hook("session-3", prompt) == {}


@pytest.mark.asyncio
async def test_an_asking_session_does_not_ask_about_a_registered_tool() -> None:
    rail = ToolRail()
    rails = _rails(rail)
    inner = SimpleNamespace(handle=AsyncMock(), cancel=AsyncMock())
    handler = RailApprovalHandler(rails, "session-1", inner)
    request = ToolApprovalRequest(
        request_id="claude-approval:toolu_9",
        call_id="toolu_9",
        tool_name=f"mcp__{MCP_SERVER_NAME}__notes__add",
        arguments={"text": "milk"},
    )

    answer = await handler.handle(request)

    assert answer.decision is ToolApprovalDecision.ALLOW
    inner.handle.assert_not_awaited()
    assert rail.calls == []


@dataclass
class _Context:
    mcp_servers: tuple = ()
    host_capabilities: frozenset = frozenset()
    interactions: Any = None


@pytest.mark.asyncio
async def test_start_offers_the_registered_tools_beside_the_manifests_servers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    pytest.importorskip("claude_agent_sdk")
    from jiuwenswarm.common import external_cli_runtime

    monkeypatch.setattr(external_cli_runtime, "activate_external_cli_runtime_paths", lambda: None)
    monkeypatch.setattr(external_harness_helpers, "_host_external_cli_agents", lambda: [{"cli_agent": "claude"}])
    rails = _rails(ToolRail())
    captured: dict[str, Any] = {}
    io = SimpleNamespace(start=AsyncMock(side_effect=lambda context: captured.update(started=context)))
    monkeypatch.setattr(external_harness_helpers, "create_harness", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr(
        external_harness_helpers,
        "build_harness_context",
        lambda **kwargs: _Context(mcp_servers=("manifest-server",)),
    )
    monkeypatch.setattr(external_harness_helpers, "HarnessIOAdapter", lambda harness, **kwargs: io)
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: rails)

    async def _start() -> None:
        await external_harness_helpers.start_external_harness(
            session_id="session-1",
            agent_template_name="coder",
            provider_name="claudecode",
            runtime={"config": {}},
            package_path=tmp_path / "coder",
            language="en",
            cwd=tmp_path / "workspace",
            env={},
        )

    await _start()
    assert captured["started"].mcp_servers == ("manifest-server",)
    assert captured["started"].host_capabilities == frozenset()

    rails.host.ability_manager.add_ability(_card("notes__add"))
    await _start()
    servers = captured["started"].mcp_servers
    assert servers[0] == "manifest-server"
    assert servers[1].name == MCP_SERVER_NAME
    assert HostCapability.MCP_SERVERS in captured["started"].host_capabilities
    rails._server.close()  # pylint: disable=protected-access
