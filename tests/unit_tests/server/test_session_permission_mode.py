# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""session.permission_mode: set the permission mode of an External Harness session now, during its turn too."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from jiuwenswarm.common.schema.agent import AgentRequest, AgentResponse
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server.agent_ws_server import AgentWebSocketServer
from jiuwenswarm.server.runtime.agent_adapter import external_harness_helpers


def _request(params: dict[str, Any]) -> AgentRequest:
    return AgentRequest(
        request_id="req-permission-mode",
        channel_id="web",
        session_id=params.get("session_id"),
        req_method=ReqMethod.SESSION_PERMISSION_MODE,
        params=params,
    )


def _server(agents: dict[str, Any]) -> AgentWebSocketServer:
    server = AgentWebSocketServer.__new__(AgentWebSocketServer)
    server._agent_manager = SimpleNamespace(agents=agents)
    return server


async def _call_handler(server: AgentWebSocketServer, request: AgentRequest) -> AgentResponse:
    captured: dict[str, AgentResponse] = {}

    def _encode(resp, response_id=None):  # noqa: ARG001
        captured["resp"] = resp
        return {"encoded": True}

    send_lock = AsyncMock()
    send_lock.__aenter__ = AsyncMock(return_value=None)
    send_lock.__aexit__ = AsyncMock(return_value=None)
    with (
        patch("jiuwenswarm.server.agent_ws_server.encode_agent_response_for_wire", side_effect=_encode),
        patch("jiuwenswarm.server.agent_ws_server.send_wire_payload", new=AsyncMock()),
    ):
        await server._handle_session_permission_mode(object(), request, send_lock)
    return captured["resp"]


@pytest.mark.asyncio
async def test_the_mode_goes_to_the_adapter_that_runs_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    session_adapter = SimpleNamespace(name="the session's adapter")
    other = SimpleNamespace(get_external_harness_session_adapter=lambda session_id: None)
    owner = SimpleNamespace(
        get_external_harness_session_adapter=lambda session_id: session_adapter if session_id == "s1" else None,
    )
    calls: list[tuple[Any, str, str]] = []

    async def _set(adapter: Any, session_id: str, mode: str) -> str:
        calls.append((adapter, session_id, mode))
        return "applied"

    monkeypatch.setattr(external_harness_helpers, "set_external_harness_permission_mode", _set)
    server = _server({"web": {"other": other, "owner": owner}})

    resp = await _call_handler(server, _request({"session_id": "s1", "permission_mode": "auto"}))

    assert resp.ok is True
    assert resp.payload == {"session_id": "s1", "permission_mode": "auto", "applied": True, "status": "applied"}
    assert calls == [(session_adapter, "s1", "auto")]


@pytest.mark.asyncio
async def test_a_mode_the_session_does_not_take_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _set(adapter: Any, session_id: str, mode: str) -> bool:
        raise ValueError(f"permission_mode is invalid: {mode!r}")

    monkeypatch.setattr(external_harness_helpers, "set_external_harness_permission_mode", _set)

    resp = await _call_handler(_server({}), _request({"session_id": "s1", "permission_mode": "yolo"}))
    assert resp.ok is False
    assert resp.payload["code"] == "BAD_REQUEST"
    assert "yolo" in resp.payload["error"]

    resp = await _call_handler(_server({}), _request({"permission_mode": "auto"}))
    assert resp.ok is False
    assert "session_id" in resp.payload["error"]


def test_the_sessions_adapter_is_found_through_the_agent_managers_agent() -> None:
    from jiuwenswarm.server.runtime.agent_adapter import interface_deep
    from jiuwenswarm.server.runtime.agent_adapter.interface import JiuWenSwarm

    root = interface_deep.JiuWenSwarmDeepAdapter()
    external = interface_deep.JiuWenSwarmDeepAdapter()
    external.mark_as_session_scoped("s1")
    external._external_harness_binding = {"kind": "external_harness", "provider_name": "claudecode"}
    own = interface_deep.JiuWenSwarmDeepAdapter()
    own.mark_as_session_scoped("s2")
    root._session_adapters[root._session_adapter_key("s1")] = external
    root._session_adapters[root._session_adapter_key("s2")] = own
    agent = JiuWenSwarm.__new__(JiuWenSwarm)
    agent._adapter = root

    assert agent.get_external_harness_session_adapter("s1") is external
    assert agent.get_external_harness_session_adapter("s2") is None
    assert agent.get_external_harness_session_adapter("s3") is None
    assert external.get_external_harness_session_adapter("s1") is external
