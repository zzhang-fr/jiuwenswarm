import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from openjiuwen.core.common.constants.constant import INTERACTION
from openjiuwen.core.session.stream.base import OutputSchema
from openjiuwen.harness_protocol import (
    HarnessState,
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolApprovalResponse,
    UserInputRequest,
)

from jiuwenswarm.common.schema.agent import AgentRequest
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server.runtime.agent_adapter import external_harness_helpers
from jiuwenswarm.server.runtime.agent_adapter.external_harness_rails import (
    APPROVED_TOOL_CALLS,
    EXTRA_KEY,
    SKIPPED_TOOL_CALLS,
    ExternalHarnessRails,
    RailApprovalHandler,
)


class ApprovalRail:
    """A rail extension that answers the approval of a tool call as told."""

    priority = 50

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []
        self.refuse: dict[str, str] = {}
        self.approve: set[str] = set()
        self.hold: asyncio.Event | None = None

    def init(self, host: Any) -> None:
        del host

    async def before_tool_call(self, ctx: Any) -> None:
        call_id = ctx.inputs.tool_call.id
        self.seen.append(
            {"tool": ctx.inputs.tool_name, "args": ctx.inputs.tool_args, "approval": ctx.extra[EXTRA_KEY]["approval"]}
        )
        if self.hold is not None:
            await self.hold.wait()
        if ctx.inputs.tool_name in self.refuse:
            ctx.extra.setdefault(SKIPPED_TOOL_CALLS, {})[call_id] = True
            ctx.inputs.tool_result = self.refuse[ctx.inputs.tool_name]
        if ctx.inputs.tool_name in self.approve:
            ctx.extra.setdefault(APPROVED_TOOL_CALLS, {})[call_id] = True


@dataclass
class _Context:
    interactions: Any = None


@pytest.fixture(autouse=True)
def enable_host_external_cli_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        external_harness_helpers,
        "_host_external_cli_agents",
        lambda: [{"cli_agent": "claude"}, {"cli_agent": "codex"}],
    )
    from jiuwenswarm.common import external_cli_runtime

    monkeypatch.setattr(external_cli_runtime, "activate_external_cli_runtime_paths", lambda: None)


def _capture_start(monkeypatch: pytest.MonkeyPatch, rails: Any = None) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    client = SimpleNamespace(set_permission_mode=AsyncMock())
    harness = SimpleNamespace(_client=client)

    def _io(received_harness: Any, **kwargs: Any) -> Any:
        captured["io_kwargs"] = kwargs
        captured["io"] = SimpleNamespace(
            start=AsyncMock(side_effect=lambda context: captured.update(started=context)),
            _harness=received_harness,
            state=HarnessState.IDLE,
        )
        return captured["io"]

    captured["client"] = client
    monkeypatch.setattr(
        external_harness_helpers,
        "create_harness",
        lambda **kwargs: captured.update(create=kwargs) or harness,
    )
    monkeypatch.setattr(external_harness_helpers, "build_harness_context", lambda **kwargs: _Context())
    monkeypatch.setattr(external_harness_helpers, "HarnessIOAdapter", _io)
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: rails)
    return captured


async def _start(tmp_path: Any, config: dict[str, Any], **kwargs: Any) -> Any:
    return await external_harness_helpers.start_external_harness(
        session_id="session-1",
        agent_template_name="coder",
        provider_name="claudecode",
        runtime={"config": config},
        package_path=tmp_path / "coder",
        language="en",
        cwd=tmp_path / "workspace",
        env={},
        **kwargs,
    )


def _rails(rail: Any) -> ExternalHarnessRails:
    rails = ExternalHarnessRails()
    rails._rails["approval"] = rail  # pylint: disable=protected-access
    return rails


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "plan"])
async def test_a_session_in_an_asking_mode_asks_and_runs_the_cli_in_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    mode: str,
) -> None:
    captured = _capture_start(monkeypatch)

    await _start(tmp_path, {"model": {"model": "haiku"}, "permission_mode": mode})

    assert captured["create"]["config"]["permission_mode"] == mode
    # A Claude Code session also observes the CLI's report of its commands.
    assert callable(captured["io_kwargs"].pop("event_observer"))
    assert captured["io_kwargs"] == {"emit_turn_lifecycle": True, "auto_approve_tools": False}
    captured["client"].set_permission_mode.assert_awaited_once_with(mode)
    assert captured["started"].interactions is None


@pytest.mark.asyncio
async def test_the_default_mode_keeps_approving_without_asking(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    captured = _capture_start(monkeypatch)

    await _start(tmp_path, {"model": {"model": "haiku"}})

    assert captured["create"]["config"]["permission_mode"] == "bypassPermissions"
    # A Claude Code session also observes the CLI's report of its commands.
    assert callable(captured["io_kwargs"].pop("event_observer"))
    assert captured["io_kwargs"] == {"emit_turn_lifecycle": True}
    captured["client"].set_permission_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_sessions_own_mode_replaces_the_manifests(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    captured = _capture_start(monkeypatch)

    await _start(tmp_path, {"permission_mode": "default"}, permission_mode="plan")

    assert captured["create"]["config"]["permission_mode"] == "plan"
    captured["client"].set_permission_mode.assert_awaited_once_with("plan")


@pytest.mark.asyncio
async def test_an_asking_session_offers_approvals_to_the_rail_extensions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    rails = _rails(ApprovalRail())
    captured = _capture_start(monkeypatch, rails)

    await _start(tmp_path, {"permission_mode": "default"})

    handler = captured["started"].interactions
    assert isinstance(handler, RailApprovalHandler)
    assert handler._inner is captured["io"]  # pylint: disable=protected-access
    rails._server.close()  # pylint: disable=protected-access


def _approval(tool: str = "Write", **arguments: Any) -> ToolApprovalRequest:
    return ToolApprovalRequest(
        request_id="claude-approval:toolu_1",
        call_id="toolu_1",
        tool_name=tool,
        arguments=arguments or {"file_path": "a.txt"},
        provider_data={"suggestions": [{"type": "addRules", "behavior": "allow"}]},
    )


def _handler(rail: ApprovalRail) -> tuple[RailApprovalHandler, Any]:
    card = ToolApprovalResponse(request_id="claude-approval:toolu_1", decision=ToolApprovalDecision.ALLOW_FOR_SESSION)
    inner = SimpleNamespace(handle=AsyncMock(return_value=card), cancel=AsyncMock())
    rails = _rails(rail)
    rails.bind_session(
        "session-1",
        provider_name="claudecode",
        agent_template_name="coder",
        permission_mode="default",
        hook_timeout_s=600.0,
        hook_answer_s=0.01,
    )
    return RailApprovalHandler(rails, "session-1", inner), inner


@pytest.mark.asyncio
async def test_approval_handler_takes_the_rails_answer() -> None:
    rail = ApprovalRail()
    rail.refuse["Bash"] = "shell is off"
    rail.approve.add("Write")
    handler, inner = _handler(rail)

    refused = await handler.handle(_approval("Bash", command="ls"))
    approved = await handler.handle(_approval("Write"))

    assert (refused.decision, refused.reason) == (ToolApprovalDecision.DENY, "shell is off")
    assert approved.decision is ToolApprovalDecision.ALLOW
    inner.handle.assert_not_awaited()
    assert rail.seen[0] == {
        "tool": "Bash",
        "args": {"command": "ls"},
        "approval": {
            "request_id": "claude-approval:toolu_1",
            "suggestions": [{"type": "addRules", "behavior": "allow"}],
        },
    }


@pytest.mark.asyncio
async def test_approval_handler_leaves_the_rest_to_the_sessions_own_card() -> None:
    rail = ApprovalRail()
    handler, inner = _handler(rail)

    undecided = _approval("Edit")
    answer = await handler.handle(undecided)
    question = UserInputRequest(request_id="claude-ask:toolu_2", prompt="Which one?")
    await handler.handle(question)

    assert answer.decision is ToolApprovalDecision.ALLOW_FOR_SESSION
    assert [call.args[0] for call in inner.handle.await_args_list] == [undecided, question]
    assert [seen["tool"] for seen in rail.seen] == ["Edit"]


@pytest.mark.asyncio
async def test_a_held_approval_has_no_time_limit_and_ends_when_the_turn_stops() -> None:
    rail = ApprovalRail()
    rail.hold = asyncio.Event()
    rail.approve.add("Write")
    handler, inner = _handler(rail)

    waiting = asyncio.create_task(handler.handle(_approval("Write")))
    await asyncio.sleep(0.1)
    assert not waiting.done()
    rail.hold.set()
    assert (await waiting).decision is ToolApprovalDecision.ALLOW

    rail.hold = asyncio.Event()
    waiting = asyncio.create_task(handler.handle(_approval("Write")))
    await asyncio.sleep(0.05)
    await handler.cancel("claude-approval:toolu_1")
    answer = await asyncio.wait_for(waiting, 1.0)

    assert answer.decision is ToolApprovalDecision.DENY
    assert "stopped" in answer.reason
    inner.cancel.assert_awaited_once_with("claude-approval:toolu_1")
    inner.handle.assert_not_awaited()


# ---------------------------------------------------------------------------
# The mode of a session
# ---------------------------------------------------------------------------


@pytest.fixture
def metadata(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    store: dict[str, Any] = {
        "session_runtime_binding": {
            "kind": "external_harness",
            "agent_template_name": "coder",
            "provider_name": "claudecode",
        }
    }
    monkeypatch.setattr(external_harness_helpers, "get_session_metadata", lambda session_id, **_: dict(store))
    monkeypatch.setattr(
        external_harness_helpers,
        "update_session_metadata",
        lambda **kwargs: store.update(session_runtime_binding=kwargs["session_runtime_binding"]),
    )
    return store


def _adapter(**values: Any) -> SimpleNamespace:
    return SimpleNamespace(
        _external_harness=None,
        _parent_session_id="session-1",
        _external_harness_binding={
            "kind": "external_harness",
            "agent_template_name": "coder",
            "provider_name": values.pop("provider_name", "claudecode"),
            "runtime": {"config": {}},
            "package_path": "/packages/coder",
        },
        **values,
    )


def _request(**params: Any) -> AgentRequest:
    return AgentRequest(
        request_id="request-1",
        channel_id="web",
        session_id="session-1",
        req_method=ReqMethod.CHAT_SEND,
        params={"query": "hello", **params},
    )


@pytest.mark.asyncio
async def test_chat_send_sets_the_sessions_mode_and_a_later_harness_starts_in_it(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    started: list[dict[str, Any]] = []

    async def _start_harness(**kwargs: Any) -> Any:
        started.append(kwargs)
        return SimpleNamespace(state=HarnessState.IDLE)

    monkeypatch.setattr(external_harness_helpers, "start_external_harness", _start_harness)
    adapter = _adapter()

    await external_harness_helpers._ensure_external_harness(adapter, _request(permission_mode="plan"))

    assert started[0]["permission_mode"] == "plan"
    assert metadata["session_runtime_binding"]["permission_mode"] == "plan"
    assert metadata["session_runtime_binding"]["agent_template_name"] == "coder"

    adapter = _adapter()
    await external_harness_helpers._ensure_external_harness(adapter, _request())
    assert started[1]["permission_mode"] == "plan"


@pytest.mark.asyncio
async def test_a_session_without_a_mode_starts_as_its_manifest_says(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    started: list[dict[str, Any]] = []

    async def _start_harness(**kwargs: Any) -> Any:
        started.append(kwargs)
        return SimpleNamespace(state=HarnessState.IDLE)

    monkeypatch.setattr(external_harness_helpers, "start_external_harness", _start_harness)

    await external_harness_helpers._ensure_external_harness(_adapter(), _request())

    assert "permission_mode" not in started[0]
    assert "permission_mode" not in metadata["session_runtime_binding"]


@pytest.mark.asyncio
async def test_a_mode_change_between_asking_modes_is_set_on_the_running_cli(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    client = SimpleNamespace(set_permission_mode=AsyncMock())
    io = SimpleNamespace(state=HarnessState.IDLE, _harness=SimpleNamespace(_client=client))
    monkeypatch.setattr(external_harness_helpers, "start_external_harness", AsyncMock())
    adapter = _adapter(_external_harness_permission_mode="default")
    adapter._external_harness = io  # pylint: disable=protected-access

    result = await external_harness_helpers._ensure_external_harness(adapter, _request(permission_mode="plan"))

    assert result is io
    client.set_permission_mode.assert_awaited_once_with("plan")
    external_harness_helpers.start_external_harness.assert_not_awaited()
    assert adapter._external_harness_permission_mode == "plan"  # pylint: disable=protected-access
    assert metadata["session_runtime_binding"]["permission_mode"] == "plan"


@pytest.mark.asyncio
async def test_a_mode_change_that_switches_the_asking_restarts_the_harness(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    del metadata
    old = SimpleNamespace(state=HarnessState.IDLE, stop=AsyncMock())
    new = SimpleNamespace(state=HarnessState.IDLE)
    started: list[dict[str, Any]] = []

    async def _start_harness(**kwargs: Any) -> Any:
        started.append(kwargs)
        return new

    monkeypatch.setattr(external_harness_helpers, "start_external_harness", _start_harness)
    monkeypatch.setattr(external_harness_helpers, "_persist_external_harness_checkpoint", AsyncMock())
    adapter = _adapter(_external_harness_permission_mode=None)
    adapter._external_harness = old  # pylint: disable=protected-access

    result = await external_harness_helpers._ensure_external_harness(adapter, _request(permission_mode="default"))

    assert result is new
    old.stop.assert_awaited_once()
    assert started[0]["permission_mode"] == "default"


@pytest.mark.asyncio
async def test_a_running_turn_keeps_its_mode(monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any]) -> None:
    client = SimpleNamespace(set_permission_mode=AsyncMock())
    io = SimpleNamespace(state=HarnessState.RUNNING, _harness=SimpleNamespace(_client=client))
    adapter = _adapter(_external_harness_permission_mode="default")
    adapter._external_harness = io  # pylint: disable=protected-access

    assert await external_harness_helpers._ensure_external_harness(adapter, _request(permission_mode="plan")) is io
    client.set_permission_mode.assert_not_awaited()
    assert "permission_mode" not in metadata["session_runtime_binding"]


# ---------------------------------------------------------------------------
# The model of a session
# ---------------------------------------------------------------------------


def _running_cli(calls: list[Any], refuse: str = "") -> SimpleNamespace:
    async def _set_mode(mode: str) -> None:
        calls.append(("mode", mode))
        if mode == refuse:
            raise RuntimeError(f"Cannot set permission mode to {mode}: auto mode unavailable for this model")

    async def _set_model(selection: Any) -> None:
        calls.append(("model", selection.model))

    return SimpleNamespace(
        state=HarnessState.IDLE,
        _harness=SimpleNamespace(_client=SimpleNamespace(set_permission_mode=_set_mode)),
        harness=SimpleNamespace(set_model=_set_model),
    )


@pytest.mark.asyncio
async def test_chat_send_sets_the_sessions_model_and_a_later_harness_starts_on_it(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    started: list[dict[str, Any]] = []

    async def _start_harness(**kwargs: Any) -> Any:
        started.append(kwargs)
        return SimpleNamespace(state=HarnessState.IDLE)

    monkeypatch.setattr(external_harness_helpers, "start_external_harness", _start_harness)

    adapter = _adapter()
    await external_harness_helpers._ensure_external_harness(adapter, _request(model="claude-haiku-4-5"))
    assert started[0]["model"] == "claude-haiku-4-5"
    assert metadata["session_runtime_binding"]["model"] == "claude-haiku-4-5"
    assert adapter._external_harness_model == "claude-haiku-4-5"  # pylint: disable=protected-access

    await external_harness_helpers._ensure_external_harness(_adapter(), _request())
    assert started[1]["model"] == "claude-haiku-4-5"

    await external_harness_helpers._ensure_external_harness(_adapter(), _request(model=""))
    assert "model" not in started[2]
    assert metadata["session_runtime_binding"]["model"] == ""


@pytest.mark.asyncio
async def test_a_model_change_is_set_on_the_running_cli_before_its_mode(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    calls: list[Any] = []
    io = _running_cli(calls)
    monkeypatch.setattr(external_harness_helpers, "start_external_harness", AsyncMock())
    adapter = _adapter(_external_harness_permission_mode="default", _external_harness_model="")
    adapter._external_harness = io  # pylint: disable=protected-access

    result = await external_harness_helpers._ensure_external_harness(
        adapter,
        _request(model="claude-haiku-4-5", permission_mode="auto"),
    )

    assert result is io
    assert calls == [("model", "claude-haiku-4-5"), ("mode", "auto")]
    external_harness_helpers.start_external_harness.assert_not_awaited()
    assert metadata["session_runtime_binding"]["model"] == "claude-haiku-4-5"
    assert adapter._external_harness_model == "claude-haiku-4-5"  # pylint: disable=protected-access

    # The same model again changes nothing; another model is followed by the session's mode once more.
    calls.clear()
    await external_harness_helpers._ensure_external_harness(adapter, _request(model="claude-haiku-4-5"))
    assert calls == []
    adapter._external_harness_binding["runtime"] = {"config": {"model": {"model": "claude-haiku-5-5"}}}
    await external_harness_helpers._ensure_external_harness(adapter, _request(model=""))
    assert calls == [("model", "claude-haiku-5-5"), ("mode", "auto")]


@pytest.mark.asyncio
async def test_a_mode_the_cli_refuses_for_its_model_leaves_the_turn_to_run(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    calls: list[Any] = []
    io = _running_cli(calls, refuse="auto")
    monkeypatch.setattr(external_harness_helpers, "start_external_harness", AsyncMock())
    adapter = _adapter(_external_harness_permission_mode="default", _external_harness_model="")
    adapter._external_harness = io  # pylint: disable=protected-access

    result = await external_harness_helpers._ensure_external_harness(
        adapter,
        _request(model="claude-haiku-4-5", permission_mode="auto"),
    )

    assert result is io
    assert calls == [("model", "claude-haiku-4-5"), ("mode", "auto")]
    external_harness_helpers.start_external_harness.assert_not_awaited()
    assert metadata["session_runtime_binding"]["permission_mode"] == "auto"


@pytest.mark.asyncio
async def test_a_model_that_is_no_name_is_refused(metadata: dict[str, Any]) -> None:
    del metadata
    for model in (7, "claude haiku", "x" * 201):
        with pytest.raises(ValueError, match="model"):
            await external_harness_helpers._ensure_external_harness(_adapter(), _request(model=model))


def _selecting_cli(calls: list[Any]) -> SimpleNamespace:
    async def _set_model(selection: Any) -> None:
        calls.append((selection.model, selection.effort))

    return SimpleNamespace(state=HarnessState.IDLE, harness=SimpleNamespace(set_model=_set_model), stop=AsyncMock())


@pytest.mark.asyncio
async def test_chat_send_sets_the_sessions_effort_and_a_later_harness_starts_on_it(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    started: list[dict[str, Any]] = []

    async def _start_harness(**kwargs: Any) -> Any:
        started.append(kwargs)
        return SimpleNamespace(state=HarnessState.IDLE)

    monkeypatch.setattr(external_harness_helpers, "start_external_harness", _start_harness)

    adapter = _adapter(provider_name="codex")
    await external_harness_helpers._ensure_external_harness(adapter, _request(effort="high"))
    assert started[0]["effort"] == "high"
    assert metadata["session_runtime_binding"]["effort"] == "high"
    assert adapter._external_harness_effort == "high"  # pylint: disable=protected-access

    await external_harness_helpers._ensure_external_harness(_adapter(provider_name="codex"), _request())
    assert started[1]["effort"] == "high"

    await external_harness_helpers._ensure_external_harness(_adapter(provider_name="codex"), _request(effort=""))
    assert "effort" not in started[2]
    assert metadata["session_runtime_binding"]["effort"] == ""


@pytest.mark.asyncio
async def test_an_effort_change_is_set_on_the_idle_cli(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    calls: list[Any] = []
    io = _selecting_cli(calls)
    monkeypatch.setattr(external_harness_helpers, "start_external_harness", AsyncMock())
    adapter = _adapter(provider_name="codex", _external_harness_model="", _external_harness_effort="")
    adapter._external_harness = io  # pylint: disable=protected-access

    assert await external_harness_helpers._ensure_external_harness(adapter, _request(effort="low")) is io
    assert calls == [(None, "low")]
    assert metadata["session_runtime_binding"]["effort"] == "low"

    # With a model, one selection switches both; the same values again change nothing.
    calls.clear()
    await external_harness_helpers._ensure_external_harness(adapter, _request(model="gpt-6-sol", effort="high"))
    await external_harness_helpers._ensure_external_harness(adapter, _request(model="gpt-6-sol", effort="high"))
    assert calls == [("gpt-6-sol", "high")]

    # The expert's own effort, when its manifest names one, is set the same way.
    calls.clear()
    adapter._external_harness_binding["runtime"] = {"config": {"model": {"effort": "medium"}}}
    await external_harness_helpers._ensure_external_harness(adapter, _request(effort=""))
    assert calls == [(None, "medium")]
    external_harness_helpers.start_external_harness.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_clis_own_effort_comes_back_with_a_new_harness(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    calls: list[Any] = []
    old = _selecting_cli(calls)
    new = SimpleNamespace(state=HarnessState.IDLE)
    started: list[dict[str, Any]] = []

    async def _start_harness(**kwargs: Any) -> Any:
        started.append(kwargs)
        return new

    monkeypatch.setattr(external_harness_helpers, "start_external_harness", _start_harness)
    monkeypatch.setattr(external_harness_helpers, "_persist_external_harness_checkpoint", AsyncMock())
    adapter = _adapter(provider_name="codex", _external_harness_model="", _external_harness_effort="high")
    adapter._external_harness = old  # pylint: disable=protected-access

    assert await external_harness_helpers._ensure_external_harness(adapter, _request(effort="")) is new

    old.stop.assert_awaited_once()
    assert calls == []
    assert "effort" not in started[0]
    assert metadata["session_runtime_binding"]["effort"] == ""


@pytest.mark.asyncio
async def test_a_running_turn_keeps_its_effort(monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any]) -> None:
    calls: list[Any] = []
    io = _selecting_cli(calls)
    io.state = HarnessState.RUNNING
    adapter = _adapter(provider_name="codex", _external_harness_effort="low")
    adapter._external_harness = io  # pylint: disable=protected-access

    assert await external_harness_helpers._ensure_external_harness(adapter, _request(effort="high")) is io
    assert calls == []
    assert "effort" not in metadata["session_runtime_binding"]


@pytest.mark.asyncio
async def test_an_effort_the_cli_does_not_take_is_refused(metadata: dict[str, Any]) -> None:
    for effort in (3, "very high", "HIGH", "bogus", "ultra"):
        with pytest.raises(ValueError, match="effort"):
            await external_harness_helpers._ensure_external_harness(_adapter(), _request(effort=effort))
    assert "effort" not in metadata["session_runtime_binding"]


def test_the_efforts_are_those_of_the_installed_sdks() -> None:
    import typing

    from claude_agent_sdk.types import EffortLevel
    from openai_codex.types import ReasoningEffort

    efforts = external_harness_helpers._EFFORTS  # pylint: disable=protected-access
    assert efforts["claudecode"] == typing.get_args(EffortLevel)
    assert efforts["codex"] == tuple(effort.value for effort in ReasoningEffort)


@pytest.mark.asyncio
async def test_a_selection_the_cli_refuses_keeps_the_sessions_effort(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    metadata["session_runtime_binding"]["effort"] = "low"

    async def _refuse(_selection: Any) -> None:
        raise RuntimeError("the App Server refused the selection")

    io = SimpleNamespace(state=HarnessState.IDLE, harness=SimpleNamespace(set_model=_refuse))
    adapter = _adapter(provider_name="codex", _external_harness_model="", _external_harness_effort="low")
    adapter._external_harness = io  # pylint: disable=protected-access

    with pytest.raises(RuntimeError):
        await external_harness_helpers._ensure_external_harness(adapter, _request(effort="high"))
    assert metadata["session_runtime_binding"]["effort"] == "low"
    assert adapter._external_harness_effort == "low"  # pylint: disable=protected-access

    # The next harness starts on the effort the session kept, not on the refused one.
    started: list[dict[str, Any]] = []

    async def _start_harness(**kwargs: Any) -> Any:
        started.append(kwargs)
        return SimpleNamespace(state=HarnessState.IDLE)

    monkeypatch.setattr(external_harness_helpers, "start_external_harness", _start_harness)
    await external_harness_helpers._ensure_external_harness(_adapter(provider_name="codex"), _request())
    assert started[0]["effort"] == "low"


@pytest.mark.asyncio
async def test_a_harness_that_does_not_start_keeps_the_sessions_effort(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    metadata["session_runtime_binding"]["effort"] = "low"
    monkeypatch.setattr(
        external_harness_helpers, "start_external_harness", AsyncMock(side_effect=ValueError("bad configuration")),
    )

    with pytest.raises(ValueError):
        await external_harness_helpers._ensure_external_harness(
            _adapter(provider_name="codex"), _request(effort="high", model="gpt-6-sol"),
        )
    assert metadata["session_runtime_binding"]["effort"] == "low"
    assert "model" not in metadata["session_runtime_binding"]


@pytest.mark.asyncio
async def test_a_session_model_is_the_model_its_cli_starts_on(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    created: list[dict[str, Any]] = []
    monkeypatch.setattr(
        external_harness_helpers,
        "create_harness",
        lambda **kwargs: created.append(kwargs) or SimpleNamespace(),
    )
    monkeypatch.setattr(
        external_harness_helpers,
        "build_harness_context",
        lambda **kwargs: SimpleNamespace(agent_name=kwargs["agent_name"]),
    )
    monkeypatch.setattr(
        external_harness_helpers,
        "HarnessIOAdapter",
        lambda received_harness, **kwargs: SimpleNamespace(start=AsyncMock()),
    )

    await external_harness_helpers.start_external_harness(
        session_id="model-session",
        agent_template_name="claude-expert",
        provider_name="claudecode",
        runtime={"config": {"model": {"model": "claude-haiku-5-5", "effort": "low"}}},
        package_path=tmp_path / "claude-expert",
        language="en",
        cwd=tmp_path / "workspace",
        env={},
        model="claude-haiku-4-5",
    )

    assert created[0]["config"]["model"] == {"model": "claude-haiku-4-5", "effort": "low"}

    await external_harness_helpers.start_external_harness(
        session_id="effort-session",
        agent_template_name="codex-expert",
        provider_name="codex",
        runtime={"config": {"model": {"model": "gpt-6-sol", "effort": "low"}}},
        package_path=tmp_path / "codex-expert",
        language="en",
        cwd=tmp_path / "workspace",
        env={},
        effort="high",
    )

    # The session's effort replaces the manifest's and keeps its model.
    assert created[1]["config"]["model"] == {"model": "gpt-6-sol", "effort": "high"}


# ---------------------------------------------------------------------------
# A session's mode set during its turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_mode_set_during_a_turn_reaches_the_running_cli_at_once(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    client = SimpleNamespace(set_permission_mode=AsyncMock())
    io = SimpleNamespace(state=HarnessState.RUNNING, _harness=SimpleNamespace(_client=client))
    rails = SimpleNamespace(set_permission_mode=MagicMock())
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider_name: rails)
    adapter = _adapter(_external_harness_permission_mode="plan")
    adapter._external_harness = io  # pylint: disable=protected-access

    status = await external_harness_helpers.set_external_harness_permission_mode(adapter, "session-1", "auto")

    assert status == "applied"
    client.set_permission_mode.assert_awaited_once_with("auto")
    assert adapter._external_harness_permission_mode == "auto"  # pylint: disable=protected-access
    assert metadata["session_runtime_binding"]["permission_mode"] == "auto"
    rails.set_permission_mode.assert_called_once_with("session-1", "auto")


@pytest.mark.asyncio
async def test_a_mode_the_running_cli_refuses_is_reported_and_not_taken_as_its_mode(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    client = SimpleNamespace(set_permission_mode=AsyncMock(side_effect=RuntimeError("auto needs another model")))
    io = SimpleNamespace(state=HarnessState.RUNNING, _harness=SimpleNamespace(_client=client))
    rails = SimpleNamespace(set_permission_mode=MagicMock())
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider_name: rails)
    adapter = _adapter(_external_harness_permission_mode="plan")
    adapter._external_harness = io  # pylint: disable=protected-access

    status = await external_harness_helpers.set_external_harness_permission_mode(adapter, "session-1", "auto")

    assert status == "refused"
    assert adapter._external_harness_permission_mode == "plan"  # pylint: disable=protected-access
    rails.set_permission_mode.assert_not_called()
    # The person's choice is kept for the session's later turns; asking again retries it.
    assert metadata["session_runtime_binding"]["permission_mode"] == "auto"
    client.set_permission_mode.side_effect = None
    assert await external_harness_helpers.set_external_harness_permission_mode(adapter, "session-1", "auto") == "applied"
    assert adapter._external_harness_permission_mode == "auto"  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_a_mode_set_with_no_running_cli_or_that_switches_the_asking_waits_for_the_next_message(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    monkeypatch.setattr(
        external_harness_helpers,
        "load_persisted_external_harness_binding",
        lambda session_id: {"provider_name": "claudecode"},
    )
    assert await external_harness_helpers.set_external_harness_permission_mode(None, "session-1", "auto") == "pending"
    assert metadata["session_runtime_binding"]["permission_mode"] == "auto"

    client = SimpleNamespace(set_permission_mode=AsyncMock())
    adapter = _adapter(_external_harness_permission_mode="default")
    adapter._external_harness = SimpleNamespace(  # pylint: disable=protected-access
        state=HarnessState.IDLE,
        _harness=SimpleNamespace(_client=client),
    )
    status = await external_harness_helpers.set_external_harness_permission_mode(
        adapter, "session-1", "bypassPermissions",
    )
    assert status == "pending"
    client.set_permission_mode.assert_not_awaited()
    assert adapter._external_harness_permission_mode == "default"  # pylint: disable=protected-access
    assert metadata["session_runtime_binding"]["permission_mode"] == "bypassPermissions"


@pytest.mark.asyncio
async def test_a_mode_set_for_no_external_session_or_of_no_cli_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    del metadata
    monkeypatch.setattr(external_harness_helpers, "load_persisted_external_harness_binding", lambda session_id: None)
    with pytest.raises(ValueError) as refused:
        await external_harness_helpers.set_external_harness_permission_mode(None, "session-1", "auto")
    assert str(refused.value) == external_harness_helpers._error_text("binding_missing")
    with pytest.raises(ValueError, match="permission_mode"):
        await external_harness_helpers.set_external_harness_permission_mode(_adapter(), "session-1", "yolo")


@pytest.mark.asyncio
async def test_an_unknown_mode_and_a_mode_for_another_cli_are_refused(metadata: dict[str, Any]) -> None:
    del metadata
    with pytest.raises(ValueError, match="permission_mode"):
        await external_harness_helpers._ensure_external_harness(_adapter(), _request(permission_mode="yolo"))
    with pytest.raises(ValueError, match="permission_mode"):
        await external_harness_helpers._ensure_external_harness(
            _adapter(provider_name="codex"),
            _request(permission_mode="plan"),
        )


def test_the_modes_are_the_clis() -> None:
    assert external_harness_helpers.CLAUDE_PERMISSION_MODES == (
        "default",
        "acceptEdits",
        "plan",
        "bypassPermissions",
        "dontAsk",
        "auto",
    )
    assert external_harness_helpers.CODEX_PERMISSION_MODES == ("untrusted", "on-request", "never")


def _capture_codex_start(monkeypatch: pytest.MonkeyPatch, rails: Any = None) -> dict[str, Any]:
    captured: dict[str, Any] = {"turns": []}

    async def _turn_start(thread_id: str, input_items: Any, params: Any = None) -> Any:
        captured["turns"].append((thread_id, input_items, params))
        return SimpleNamespace()

    app_client = SimpleNamespace(turn_start=_turn_start)
    harness = SimpleNamespace(_client=SimpleNamespace(_client=app_client))

    def _io(received_harness: Any, **kwargs: Any) -> Any:
        captured["io_kwargs"] = kwargs
        captured["io"] = SimpleNamespace(
            start=AsyncMock(side_effect=lambda context: captured.update(started=context)),
            _harness=received_harness,
            state=HarnessState.IDLE,
        )
        return captured["io"]

    captured["app_client"] = app_client
    monkeypatch.setattr(
        external_harness_helpers,
        "create_harness",
        lambda **kwargs: captured.update(create=kwargs) or harness,
    )
    monkeypatch.setattr(external_harness_helpers, "build_harness_context", lambda **kwargs: _Context())
    monkeypatch.setattr(external_harness_helpers, "HarnessIOAdapter", _io)
    monkeypatch.setattr(external_harness_helpers, "_external_harness_rails", lambda provider: rails)
    return captured


async def _start_codex(tmp_path: Any, config: dict[str, Any], **kwargs: Any) -> Any:
    return await external_harness_helpers.start_external_harness(
        session_id="session-1",
        agent_template_name="coder",
        provider_name="codex",
        runtime={"config": config},
        package_path=tmp_path / "coder",
        language="en",
        cwd=tmp_path / "workspace",
        env={},
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["untrusted", "on-request"])
async def test_a_codex_session_in_an_asking_policy_asks_and_each_turn_carries_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    mode: str,
) -> None:
    from openai_codex.generated.v2_all import TurnStartParams

    captured = _capture_codex_start(monkeypatch)

    io = await _start_codex(tmp_path, {"model": {"model": "gpt"}}, permission_mode=mode)

    assert "permission_mode" not in captured["create"]["config"]
    assert captured["create"]["config"]["bypass_approvals_and_sandbox"] is True
    assert captured["io_kwargs"] == {"emit_turn_lifecycle": True, "auto_approve_tools": False}
    await captured["app_client"].turn_start("thread-1", [], params=TurnStartParams(thread_id="thread-1", input=[]))
    params = captured["turns"][0][2]
    assert params.approval_policy.root.value == mode
    assert params.approvals_reviewer.value == "user"

    assert await external_harness_helpers._apply_permission_mode(io, "never", "codex")
    await captured["app_client"].turn_start("thread-1", [], params=TurnStartParams(thread_id="thread-1", input=[]))
    assert captured["turns"][1][2].approval_policy.root.value == "never"


@pytest.mark.asyncio
async def test_a_codex_session_without_a_policy_asks_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    captured = _capture_codex_start(monkeypatch)

    await _start_codex(tmp_path, {"model": {"model": "gpt"}})

    assert captured["io_kwargs"] == {"emit_turn_lifecycle": True}
    await captured["app_client"].turn_start("thread-1", [], params=None)
    assert captured["turns"] == [("thread-1", [], None)]


@pytest.mark.asyncio
async def test_an_asking_codex_session_offers_approvals_to_the_rail_extensions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    rails = _rails(ApprovalRail())
    captured = _capture_codex_start(monkeypatch, rails)

    await _start_codex(tmp_path, {"permission_mode": "untrusted"})

    assert isinstance(captured["started"].interactions, RailApprovalHandler)
    assert rails._state("session-1").permission_mode == "untrusted"  # pylint: disable=protected-access
    if rails._server is not None:  # pylint: disable=protected-access
        rails._server.close()  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_chat_send_sets_a_codex_sessions_policy(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
) -> None:
    started: list[dict[str, Any]] = []

    async def _start_harness(**kwargs: Any) -> Any:
        started.append(kwargs)
        return SimpleNamespace(state=HarnessState.IDLE)

    monkeypatch.setattr(external_harness_helpers, "start_external_harness", _start_harness)
    metadata["session_runtime_binding"]["provider_name"] = "codex"

    await external_harness_helpers._ensure_external_harness(
        _adapter(provider_name="codex"),
        _request(permission_mode="untrusted"),
    )
    await external_harness_helpers._ensure_external_harness(_adapter(provider_name="codex"), _request())

    assert [kwargs["permission_mode"] for kwargs in started] == ["untrusted", "untrusted"]
    assert metadata["session_runtime_binding"]["permission_mode"] == "untrusted"


@pytest.mark.asyncio
async def test_the_permission_card_names_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _parser(parse: Any, chunk: Any, **kwargs: Any) -> dict[str, Any]:
        del parse, chunk, kwargs
        return {"event_type": "chat.ask_user_question", "source": "permission_interrupt", "questions": []}

    monkeypatch.setattr(external_harness_helpers, "run_stream_parser", _parser)
    chunk = OutputSchema(
        type=INTERACTION,
        index=0,
        payload={
            "id": "claude-approval:toolu_1",
            "value": {
                "kind": "tool_approval",
                "interrupt_id": "claude-approval:toolu_1",
                "tool_name": "Write",
                "arguments": {"file_path": "a.txt", "content": "hello"},
            },
        },
    )

    parsed = await external_harness_helpers._parse_external_chunk(chunk, has_streamed_answer=False)

    assert parsed["tool_name"] == "Write"
    assert parsed["tool_args"] == {"file_path": "a.txt", "content": "hello"}

    other = OutputSchema(type="llm_output", index=1, payload={"content": "text"})
    assert "tool_name" not in await external_harness_helpers._parse_external_chunk(other, has_streamed_answer=False)
