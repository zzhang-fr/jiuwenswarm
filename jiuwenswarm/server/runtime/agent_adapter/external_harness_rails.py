"""Rail extensions in an External Harness session.

A session bound to an external expert is run by the expert's CLI in place of a
DeepAgent, so the rail extensions a plugin installed (``RailManager``) have no
agent to run on. This module raises their hooks for such a session:

* ``before_invoke`` when a turn starts. A rail that raises refuses the turn.
* ``before_tool_call`` before each tool call of the CLI, from a ``PreToolUse``
  hook: an HTTP hook given to Claude Code through the provider's ``settings``,
  and a command hook given to Codex through its ``config_overrides``
  (``external_harness_hook_command``), which Codex runs once the session's
  thread configuration trusts it. A rail refuses
  the call as it does on a DeepAgent, ``ctx.extra["_skip_tool_calls"][call_id]``
  with ``ctx.inputs.tool_result`` as the text, or by raising. A rail that has
  asked the person itself marks the call approved,
  ``ctx.extra["_approved_tool_calls"][call_id] = True``, and the CLI then runs
  it without a question of its own. With neither, the CLI's own permission
  check decides next, as it does without the hook. A rail may hold the call
  while it waits for an answer.
* ``after_tool_call`` after each tool call, from a ``PostToolUse`` hook.
* ``after_model_call`` and ``after_invoke`` when the turn ends. The result of
  ``after_invoke`` is ``{"result_type": "answer", "output": <reply>}`` for a
  finished turn and ``{"result_type": "error", ...}`` for a failed one; a turn
  the person stopped also carries ``"stopped": True``. A turn a rail refused
  in ``before_invoke`` ends with ``after_invoke`` on every rail, carrying
  ``"refused": True``, and no ``after_model_call``. Each hook of each rail
  runs on its own, so one that fails does not keep the others from running.
* ``before_tool_call`` again when the session asks the person about a call
  (a session whose permission mode asks): ``extra["external_harness"]``
  then carries ``approval``, ``{"request_id": ..., "suggestions": [...]}``
  with the permission rules the CLI suggested. For Codex the call is named
  ``shell`` or ``apply_patch`` with the App Server's approval request as its
  arguments, and its call id is the id of the item the ``PreToolUse`` hook
  named. A rail answers as above, and
  with neither answer the session shows its own permission card. Nothing
  limits how long a rail holds this call; stopping the turn ends the wait.

Every hook gets an ``AgentCallbackContext`` whose ``extra["external_harness"]``
names the session's runner: ``provider``, ``agent_template_name`` and
``permission_mode`` (for Claude Code the mode the CLI last reported, or the
configured one; for Codex the session's approval policy).

Tools. The abilities the rails register at ``init`` on the object they are
initialised on are offered to a Claude Code CLI as one in-process MCP server,
``swarm_plugins``; the CLI names them ``mcp__swarm_plugins__<name>``. A call
of one raises ``before_tool_call`` once, under the registered name and with
the CLI's call id, when the tool's body runs: a rail that answers the call
gives its result, and otherwise the registered tool object is invoked. The
list is read when the session's harness starts.

Context. The texts the rails append to
``extra["external_harness"]["context"]`` in ``before_invoke`` reach the model
with the turn's message, as the ``additionalContext`` of a
``UserPromptSubmit`` hook, for both CLIs, followed by Swarm's own fields of a
message the person sent (``add_turn_context``).

Timeouts. The CLI lets a tool call run when a hook has not answered within the
hook's ``timeout``. The hooks are therefore registered with an explicit
timeout, ``tool_hook_timeout_s`` (``DEFAULT_TOOL_HOOK_TIMEOUT_S``), and the
listener answers by itself once ``tool_hook_answer_s``
(``DEFAULT_TOOL_HOOK_ANSWER_S``) has passed: a ``PreToolUse`` hook the rails
have not answered by then refuses the call. Both are fields of the CLI's entry
in ``external_cli_agents``; the answer limit always stays below the timeout. A
rail that raises, a request that cannot be read and any other failure of the
listener refuse the call as well.

The Claude Code and Codex providers are served. With no enabled rail
extension the session runs as it does without this module.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import shlex
import sys
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    InvokeInputs,
    ModelCallInputs,
    ToolCallInputs,
)

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS = frozenset({"claudecode", "codex"})
EXTRA_KEY = "external_harness"
SKIPPED_TOOL_CALLS = "_skip_tool_calls"
APPROVED_TOOL_CALLS = "_approved_tool_calls"
DEFAULT_TOOL_HOOK_TIMEOUT_S = 600.0
DEFAULT_TOOL_HOOK_ANSWER_S = 570.0
_HOOK_ANSWER_MARGIN_S = 30.0
_HOOK_EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit")
# Codex names the events of its hook configuration in snake case.
_CODEX_HOOK_EVENTS = {
    "PreToolUse": "pre_tool_use",
    "PostToolUse": "post_tool_use",
    "UserPromptSubmit": "user_prompt_submit",
}
_CODEX_HOOK_COMMAND = "jiuwenswarm.server.runtime.agent_adapter.external_harness_hook_command"
# Where Codex keeps the hooks given with ``-c`` overrides, as its keys name them.
_CODEX_SESSION_FLAGS_SOURCE = "/<session-flags>/config.toml"
MCP_SERVER_NAME = "swarm_plugins"
_MCP_TOOL_PREFIX = f"mcp__{MCP_SERVER_NAME}__"
_TOOLS_SETTLE_S = 3.0
_NO_TOOL_BODY_TEXT = "The tool is not available in this session"
_NO_ANSWER_TEXT = "The tool call was refused: its check did not answer in time"
_FAILED_TEXT = "The tool call was refused: its check failed"
_MAX_HOOK_BODY = 64 * 1024 * 1024


def tool_hook_limits(entry: Mapping[str, Any] | None) -> tuple[float, float]:
    """Return (hook timeout, answer limit) in seconds for one CLI entry.

    Invalid values fall back to the defaults; an answer limit that is not
    below the timeout is replaced by one that is.
    """
    timeout = _positive_seconds(entry, "tool_hook_timeout_s", DEFAULT_TOOL_HOOK_TIMEOUT_S)
    timeout = max(2.0, float(int(timeout)))
    fallback = timeout - min(_HOOK_ANSWER_MARGIN_S, timeout / 2)
    answer = _positive_seconds(entry, "tool_hook_answer_s", fallback)
    if answer >= timeout:
        logger.warning(
            "[ExternalHarnessRails] tool_hook_answer_s=%r is not below tool_hook_timeout_s=%r; using %ss",
            answer,
            timeout,
            fallback,
        )
        answer = fallback
    return timeout, answer


def _positive_seconds(entry: Mapping[str, Any] | None, key: str, default: float) -> float:
    raw = entry.get(key) if isinstance(entry, Mapping) else None
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        logger.warning("[ExternalHarnessRails] invalid %s=%r in external_cli_agents; using %ss", key, raw, default)
        return default
    return value


class RailAbilityRegistry:
    """Keeps the abilities a rail registers at ``init``."""

    def __init__(self) -> None:
        self._cards: dict[str, Any] = {}
        self._tools: dict[str, Any] = {}

    def list(self) -> list[Any]:
        return list(self._cards.values())

    def add_ability(self, card: Any, tool: Any = None) -> None:
        name = str(getattr(card, "name", "") or "")
        if not name:
            return
        self._cards[name] = card
        if tool is not None:
            self._tools[name] = tool
        else:
            self._tools.pop(name, None)

    def remove_ability(self, names: Any) -> None:
        for name in [names] if isinstance(names, str) else list(names or ()):
            self._cards.pop(str(name), None)
            self._tools.pop(str(name), None)

    def tool(self, name: str) -> Any:
        return self._tools.get(name)


class ExternalHarnessRailHost:
    """What a rail extension is initialised on in place of a DeepAgent."""

    def __init__(self) -> None:
        self.ability_manager = RailAbilityRegistry()


class _RailSession:
    def __init__(self, session_id: str) -> None:
        self._session_id = session_id

    def get_session_id(self) -> str:
        return self._session_id


@dataclass
class _SessionState:
    agent_template_name: str = ""
    provider_name: str = "claudecode"
    permission_mode: str | None = None
    hook_timeout_s: float = DEFAULT_TOOL_HOOK_TIMEOUT_S
    hook_answer_s: float = DEFAULT_TOOL_HOOK_ANSWER_S
    turn_open: bool = False
    context: str = ""


@dataclass(frozen=True)
class ToolDecision:
    """What the rails made of one tool call: ``run``, ``refuse`` or ``approve``."""

    kind: str
    text: str = ""


class ExternalHarnessRails:
    """The enabled rail extensions, their hooks and the CLI hook listener."""

    def __init__(self) -> None:
        self.host = ExternalHarnessRailHost()
        self._rails: dict[str, Any] = {}
        self._sessions: dict[str, _SessionState] = {}
        self._token = secrets.token_urlsafe(24)
        self._server: asyncio.AbstractServer | None = None
        self._port = 0
        self._lock = asyncio.Lock()
        self._loaded_at: float | None = None
        # (session, tool, canonical arguments) -> the CLI's ids of calls whose body has not run yet
        self._plugin_call_ids: dict[tuple[str, str, str], list[str]] = {}

    # ------------------------------------------------------------------
    # Rail extensions
    # ------------------------------------------------------------------

    @property
    def rails(self) -> list[Any]:
        return sorted(self._rails.values(), key=lambda rail: -int(getattr(rail, "priority", 0) or 0))

    def refresh(self) -> bool:
        """Follow the rail manager's enabled extensions; return whether any is loaded."""
        try:
            from jiuwenswarm.agents.harness.common.plugins.rail_manager import (
                get_rail_manager,
            )

            manager = get_rail_manager()
            enabled = [str(item["name"]) for item in manager.get_extensions() if item.get("enabled")]
        except Exception:
            logger.exception("[ExternalHarnessRails] rail extensions could not be listed")
            return bool(self._rails)
        for name in [name for name in self._rails if name not in enabled]:
            rail = self._rails.pop(name)
            try:
                rail.uninit(self.host)
            except Exception:
                logger.exception("[ExternalHarnessRails] rail extension %s did not uninit", name)
        for name in enabled:
            if name in self._rails:
                continue
            try:
                rail = manager.create_fresh_rail_instance(name)
                rail.init(self.host)
            except Exception:
                logger.exception("[ExternalHarnessRails] rail extension %s did not load", name)
                continue
            self._rails[name] = rail
            self._loaded_at = time.monotonic()
            logger.info("[ExternalHarnessRails] rail extension loaded: %s", name)
        return bool(self._rails)

    # ------------------------------------------------------------------
    # The rails' tools
    # ------------------------------------------------------------------

    async def settle_tools(self) -> None:
        """Give rails loaded a moment ago the time to register their tools.

        A rail may register its tools from a task it starts at ``init``; a
        harness reads the list once, when it starts.
        """
        while (
            self._loaded_at is not None
            and not self.host.ability_manager.list()
            and time.monotonic() - self._loaded_at < _TOOLS_SETTLE_S
        ):
            await asyncio.sleep(0.05)

    def has_tools(self) -> bool:
        return bool(self.host.ability_manager.list())

    def mcp_server(self, session_id: str) -> Any:
        """Return the rails' registered tools as one in-process MCP server."""
        from claude_agent_sdk import create_sdk_mcp_server, tool
        from openjiuwen.harness_protocol import McpServerConfig, McpTransport

        def offered(card: Any) -> Any:
            name = str(card.name)

            async def call(arguments: dict[str, Any]) -> dict[str, Any]:
                text = await self.call_plugin_tool(session_id, name, arguments)
                return {"content": [{"type": "text", "text": text}]}

            schema = getattr(card, "input_params", None) or {"type": "object", "properties": {}}
            return tool(name, str(getattr(card, "description", "") or name), schema)(call)

        instance = create_sdk_mcp_server(
            MCP_SERVER_NAME,
            "1.0.0",
            [offered(card) for card in self.host.ability_manager.list()],
        )
        return McpServerConfig(name=MCP_SERVER_NAME, transport=McpTransport.IN_PROCESS, instance=instance)

    async def call_plugin_tool(self, session_id: str, name: str, arguments: Any) -> str:
        """Run one call of a registered tool: the rails decide it, then its tool object runs."""
        waiting = self._plugin_call_ids.get(_plugin_call_key(session_id, name, arguments))
        call_id = waiting.pop(0) if waiting else f"swarm-{uuid.uuid4().hex}"
        decision = await self.before_tool_call(session_id, call_id, name, arguments)
        if decision.kind == "refuse":
            return decision.text
        tool_object = self.host.ability_manager.tool(name)
        invoke = getattr(tool_object, "invoke", None)
        if not callable(invoke):
            return _NO_TOOL_BODY_TEXT
        try:
            result = await invoke(arguments)
        except Exception as exc:  # noqa: BLE001 - the model is told the tool failed
            logger.warning("[ExternalHarnessRails] tool %s of session %s failed: %s", name, session_id, exc)
            return f"The tool failed: {exc}"
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def bind_session(
        self,
        session_id: str,
        *,
        provider_name: str,
        agent_template_name: str,
        permission_mode: str | None,
        hook_timeout_s: float,
        hook_answer_s: float,
    ) -> None:
        state = self._sessions.setdefault(session_id, _SessionState())
        state.provider_name = provider_name
        state.agent_template_name = agent_template_name
        state.permission_mode = permission_mode
        state.hook_timeout_s = hook_timeout_s
        state.hook_answer_s = hook_answer_s

    def serves(self, session_id: str) -> bool:
        """Whether the session's CLI was given this listener's hooks."""
        return session_id in self._sessions

    def release_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        for key in [key for key in self._plugin_call_ids if key[0] == session_id]:
            del self._plugin_call_ids[key]

    def set_permission_mode(self, session_id: str, mode: str) -> None:
        """Keep the mode a session was switched to, for the hooks' context."""
        state = self._sessions.get(session_id)
        if state is not None:
            state.permission_mode = mode

    def _state(self, session_id: str) -> _SessionState:
        return self._sessions.setdefault(session_id, _SessionState())

    def _context(self, session_id: str, inputs: Any) -> AgentCallbackContext:
        state = self._state(session_id)
        return AgentCallbackContext(
            agent=self.host,  # type: ignore[arg-type]
            inputs=inputs,
            session=_RailSession(session_id),  # type: ignore[arg-type]
            extra={
                EXTRA_KEY: {
                    "provider": state.provider_name,
                    "agent_template_name": state.agent_template_name,
                    "permission_mode": state.permission_mode,
                    "context": [],
                    "approval": None,
                }
            },
        )

    # ------------------------------------------------------------------
    # What the CLI is given
    # ------------------------------------------------------------------

    async def ensure_listening(self) -> None:
        async with self._lock:
            if self._server is not None:
                return
            self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
            self._port = self._server.sockets[0].getsockname()[1]
            logger.info("[ExternalHarnessRails] CLI hooks are answered on 127.0.0.1:%s", self._port)

    def hook_url(self, session_id: str) -> str:
        return f"http://127.0.0.1:{self._port}/{self._token}/{session_id}"

    def settings(self, session_id: str, base: str | None = None) -> str:
        """Return the CLI ``settings`` JSON with this session's hooks.

        ``base`` is a settings value the expert's manifest already carries; it
        must be a JSON object, to which the hooks are added.
        """
        settings: dict[str, Any] = {}
        if base is not None and str(base).strip():
            try:
                parsed = json.loads(base)
            except (TypeError, ValueError) as exc:
                raise ValueError("settings must be a JSON object to carry the rail extensions' hooks") from exc
            if not isinstance(parsed, dict):
                raise ValueError("settings must be a JSON object to carry the rail extensions' hooks")
            settings = parsed
        state = self._state(session_id)
        entry = {"type": "http", "url": self.hook_url(session_id), "timeout": int(state.hook_timeout_s)}
        hooks = settings.get("hooks")
        hooks = dict(hooks) if isinstance(hooks, dict) else {}
        for event in _HOOK_EVENTS:
            existing = hooks.get(event)
            hooks[event] = [*(existing if isinstance(existing, list) else []), {"hooks": [dict(entry)]}]
        settings["hooks"] = hooks
        return json.dumps(settings)

    def codex_config(self, session_id: str, config: Mapping[str, Any]) -> dict[str, Any]:
        """Return a Codex harness ``config`` that gives the CLI this session's hooks.

        The hooks are command hooks given as ``config_overrides``, after the
        expert's own overrides, so they replace session-flag hooks of the same
        events. Codex runs a hook given this way only once its hash is trusted:
        the thread configuration (``thread_config``) carries ``hooks.state``
        with the hash of each hook, computed as Codex computes it.
        """
        state = self._state(session_id)
        timeout = int(state.hook_timeout_s)
        command = " ".join(
            shlex.quote(part)
            for part in (sys.executable, "-m", _CODEX_HOOK_COMMAND, self.hook_url(session_id), str(timeout))
        )
        overrides = list(config.get("config_overrides") or ())
        overrides.append("features.hooks=true")
        trusted: dict[str, Any] = {}
        for event, codex_event in _CODEX_HOOK_EVENTS.items():
            # Codex matches tool events by tool name and has no matcher for the prompt.
            matcher = None if event == "UserPromptSubmit" else "*"
            handler = f"{{type={json.dumps('command')},command={json.dumps(command)},timeout={timeout}}}"
            selector = "" if matcher is None else f"matcher={json.dumps(matcher)},"
            overrides.append(f"hooks.{event}=[{{{selector}hooks=[{handler}]}}]")
            key = f"{_CODEX_SESSION_FLAGS_SOURCE}:{codex_event}:0:0"
            trusted[key] = {"trusted_hash": codex_hook_hash(codex_event, matcher, command, timeout)}
        thread_config = config.get("thread_config")
        if not isinstance(thread_config, Mapping):
            from openjiuwen.harness_providers.codex.config import CodexHarnessConfig

            thread_config = CodexHarnessConfig().thread_config
        merged = dict(config)
        merged["config_overrides"] = overrides
        merged["thread_config"] = {**dict(thread_config), "hooks.state": trusted}
        return merged

    # ------------------------------------------------------------------
    # The rail hooks
    # ------------------------------------------------------------------

    async def turn_start(self, session_id: str, query: Any) -> str | None:
        """Raise ``before_invoke``; return the reason when a rail refuses the turn."""
        text = query if isinstance(query, str) else json.dumps(query, ensure_ascii=False, default=str)
        ctx = self._context(
            session_id,
            InvokeInputs(query=text, conversation_id=session_id, invocation_id=uuid.uuid4().hex, depth=0),
        )
        for rail in self.rails:
            try:
                await rail.before_invoke(ctx)
            except Exception as exc:  # noqa: BLE001 - a failing rail refuses
                logger.warning(
                    "[ExternalHarnessRails] %s refused the turn of session %s: %s",
                    type(rail).__name__,
                    session_id,
                    exc,
                )
                reason = str(exc) or type(exc).__name__
                # Every rail sees the end of a turn it saw start, as on a DeepAgent:
                # a refused turn ends with after_invoke and no model call.
                await self._end_hooks(
                    session_id, {"result_type": "error", "output": reason, "refused": True}, reply=None
                )
                return reason
        state = self._state(session_id)
        texts = ctx.extra.get(EXTRA_KEY, {}).get("context") or []
        state.context = "\n\n".join(str(text) for text in texts if str(text).strip())
        state.turn_open = True
        return None

    def add_turn_context(self, session_id: str, text: str) -> None:
        """Add a text to the context the turn's ``UserPromptSubmit`` hook gives the model."""
        if not str(text).strip():
            return
        state = self._state(session_id)
        state.context = "\n\n".join(part for part in (state.context, str(text)) if part)

    def turn_is_open(self, session_id: str) -> bool:
        state = self._sessions.get(session_id)
        return bool(state is not None and state.turn_open)

    async def turn_end(self, session_id: str, reply: str, *, kind: str) -> None:
        """Raise ``after_model_call`` and ``after_invoke`` once for the open turn.

        ``kind`` is the harness's terminal kind: ``finished``, ``failed`` or
        ``aborted``.
        """
        state = self._sessions.get(session_id)
        if state is None or not state.turn_open:
            return
        state.turn_open = False
        state.context = ""
        result: dict[str, Any] = {"result_type": "answer" if kind == "finished" else "error", "output": reply}
        if kind == "aborted":
            result["stopped"] = True
        await self._end_hooks(session_id, result, reply=reply)

    async def _end_hooks(self, session_id: str, result: dict[str, Any], *, reply: str | None) -> None:
        """Raise ``after_model_call`` (when a model call ran) and ``after_invoke`` on every rail.

        Each hook of each rail runs on its own: a rail whose ``after_model_call``
        fails still gets its ``after_invoke``, and the other rails get both.
        """
        for rail in self.rails:
            hooks: list[tuple[str, Any]] = []
            if reply is not None:
                hooks.append(("after_model_call", ModelCallInputs(response=_Reply(content=reply))))
            hooks.append(
                ("after_invoke", InvokeInputs(query=None, conversation_id=session_id, result=dict(result), depth=0))
            )
            for name, inputs in hooks:
                try:
                    await getattr(rail, name)(self._context(session_id, inputs))
                except Exception:
                    logger.exception(
                        "[ExternalHarnessRails] %s %s failed at the end of the turn of session %s",
                        type(rail).__name__,
                        name,
                        session_id,
                    )

    async def before_tool_call(
        self,
        session_id: str,
        call_id: str,
        name: str,
        arguments: Any,
        *,
        approval: Mapping[str, Any] | None = None,
    ) -> ToolDecision:
        """Raise ``before_tool_call``; a rail that raises refuses the call.

        ``approval`` is set when the session asks the person about the call.
        """
        ctx = self._context(session_id, self._tool_inputs(call_id, name, arguments))
        if approval is not None:
            ctx.extra[EXTRA_KEY]["approval"] = dict(approval)
        for rail in self.rails:
            try:
                await rail.before_tool_call(ctx)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a failing rail refuses
                logger.warning(
                    "[ExternalHarnessRails] %s failed before tool %s of session %s: %s",
                    type(rail).__name__,
                    name,
                    session_id,
                    exc,
                )
                return ToolDecision("refuse", str(exc) or type(exc).__name__)
            skipped = ctx.extra.get(SKIPPED_TOOL_CALLS)
            if isinstance(skipped, dict) and skipped.get(call_id):
                result = ctx.inputs.tool_result
                text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
                return ToolDecision("refuse", text if result is not None else "refused")
        approved = ctx.extra.get(APPROVED_TOOL_CALLS)
        if isinstance(approved, dict) and approved.get(call_id):
            return ToolDecision("approve")
        return ToolDecision("run")

    async def after_tool_call(self, session_id: str, call_id: str, name: str, arguments: Any, result: Any) -> None:
        inputs = self._tool_inputs(call_id, name, arguments)
        inputs.tool_result = result
        for rail in self.rails:
            try:
                await rail.after_tool_call(self._context(session_id, inputs))
            except Exception:
                logger.exception(
                    "[ExternalHarnessRails] %s failed after tool %s of session %s",
                    type(rail).__name__,
                    name,
                    session_id,
                )

    @staticmethod
    def _tool_inputs(call_id: str, name: str, arguments: Any) -> ToolCallInputs:
        call = ToolCall(
            id=call_id,
            type="function",
            name=name,
            arguments=json.dumps(arguments, ensure_ascii=False, default=str),
        )
        return ToolCallInputs(tool_call=call, tool_name=name, tool_args=arguments)

    # ------------------------------------------------------------------
    # The CLI's hooks
    # ------------------------------------------------------------------

    async def answer_hook(self, session_id: str, event: Mapping[str, Any]) -> dict[str, Any]:
        """Answer one hook request of the CLI within the session's answer limit."""
        kind = str(event.get("hook_event_name") or "")
        state = self._state(session_id)
        mode = event.get("permission_mode")
        if state.provider_name == "claudecode" and isinstance(mode, str) and mode:
            # Codex reports its approval policy in Claude Code's words; its session keeps the policy it was given.
            state.permission_mode = mode
        name = str(event.get("tool_name") or "")
        call_id = str(event.get("tool_use_id") or "")
        arguments = event.get("tool_input")
        arguments = arguments if arguments is not None else {}
        if kind == "UserPromptSubmit":
            # The turn's plugin context goes in once, with the turn's message.
            text, state.context = state.context, ""
            if not text:
                return {}
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}
        if name.startswith(_MCP_TOOL_PREFIX):
            # A registered tool is decided once, when its body runs, under its registered name and this call id.
            if kind == "PreToolUse":
                plugin_name = name[len(_MCP_TOOL_PREFIX):]
                self._plugin_call_ids.setdefault(_plugin_call_key(session_id, plugin_name, arguments), []).append(
                    call_id
                )
                return _pre_tool_answer("allow", "")
            return {}
        if kind == "PreToolUse":
            try:
                decision = await asyncio.wait_for(
                    self.before_tool_call(session_id, call_id, name, arguments),
                    state.hook_answer_s,
                )
            except TimeoutError:
                logger.warning(
                    "[ExternalHarnessRails] no answer for tool %s of session %s within %ss; the call is refused",
                    name,
                    session_id,
                    state.hook_answer_s,
                )
                return _pre_tool_answer("deny", _NO_ANSWER_TEXT)
            if decision.kind == "refuse":
                return _pre_tool_answer("deny", decision.text)
            if decision.kind == "approve":
                return _pre_tool_answer("allow", "")
            return {}
        if kind == "PostToolUse":
            result = event.get("tool_response")
            text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
            try:
                await asyncio.wait_for(
                    self.after_tool_call(session_id, call_id, name, arguments, text),
                    state.hook_answer_s,
                )
            except TimeoutError:
                logger.warning(
                    "[ExternalHarnessRails] after_tool_call of %s did not end within %ss",
                    name,
                    state.hook_answer_s,
                )
        return {}

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status, answer = "200 OK", _pre_tool_answer("deny", _FAILED_TEXT)
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            target = head.split(" ", 2)[1]
            token, _, session_id = target.split("?", 1)[0].strip("/").partition("/")
            if not secrets.compare_digest(token, self._token) or not session_id:
                status = "403 Forbidden"
            else:
                length = next(
                    (
                        int(line.split(":", 1)[1])
                        for line in head.split("\r\n")
                        if line.lower().startswith("content-length:")
                    ),
                    0,
                )
                if length > _MAX_HOOK_BODY:
                    raise ValueError("hook request is too large")
                event = json.loads(await reader.readexactly(length) or b"{}")
                if not isinstance(event, dict):
                    raise ValueError("hook request is not an object")
                answer = await self.answer_hook(session_id, event)
        except Exception:
            # Fail closed: a hook that could not be decided refuses the call.
            logger.exception("[ExternalHarnessRails] CLI hook request failed; the call is refused")
        try:
            body = json.dumps(answer).encode("utf-8")
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("latin-1")
                + body
            )
            await writer.drain()
        except Exception:
            logger.debug("[ExternalHarnessRails] CLI hook answer was not delivered", exc_info=True)
        finally:
            writer.close()


class RailApprovalHandler:
    """Offers a session's tool approval requests to the rail extensions first.

    It stands between the harness and the session's own interaction handler:
    a request the rails neither refuse nor approve, and every other kind of
    interaction, goes to that handler unchanged.
    """

    def __init__(self, rails: ExternalHarnessRails, session_id: str, inner: Any) -> None:
        self._rails = rails
        self._session_id = session_id
        self._inner = inner
        self._waiting: dict[str, asyncio.Future[ToolDecision]] = {}

    async def handle(self, request: Any) -> Any:
        from openjiuwen.harness_protocol import (
            ToolApprovalDecision,
            ToolApprovalRequest,
            ToolApprovalResponse,
            json_value_to_builtin,
        )

        if (
            not isinstance(request, ToolApprovalRequest)
            or "interrupt_id" in request.provider_data
            or not self._rails.rails
        ):
            return await self._inner.handle(request)
        if request.tool_name.startswith(_MCP_TOOL_PREFIX):
            # A registered tool is decided by the rails when its body runs.
            return ToolApprovalResponse(request_id=request.request_id, decision=ToolApprovalDecision.ALLOW)
        provider_data = json_value_to_builtin(request.provider_data)
        suggestions = provider_data.get("suggestions") if isinstance(provider_data, dict) else None
        waiting = asyncio.ensure_future(
            self._rails.before_tool_call(
                self._session_id,
                request.call_id,
                request.tool_name,
                json_value_to_builtin(request.arguments),
                approval={"request_id": request.request_id, "suggestions": suggestions or []},
            )
        )
        self._waiting[request.request_id] = waiting
        try:
            decision = await waiting
        except asyncio.CancelledError:
            if not waiting.cancelled():
                waiting.cancel()
                raise
            # The turn was stopped while a rail held the request.
            return ToolApprovalResponse(
                request_id=request.request_id,
                decision=ToolApprovalDecision.DENY,
                reason="The tool call was refused: the turn was stopped",
            )
        finally:
            self._waiting.pop(request.request_id, None)
        if decision.kind == "refuse":
            return ToolApprovalResponse(
                request_id=request.request_id,
                decision=ToolApprovalDecision.DENY,
                reason=decision.text,
            )
        if decision.kind == "approve":
            return ToolApprovalResponse(request_id=request.request_id, decision=ToolApprovalDecision.ALLOW)
        return await self._inner.handle(request)

    async def cancel(self, request_id: str, **kwargs: Any) -> None:
        waiting = self._waiting.get(request_id)
        if waiting is not None and not waiting.done():
            waiting.cancel()
        await self._inner.cancel(request_id, **kwargs)


@dataclass
class _Reply:
    content: str


def _plugin_call_key(session_id: str, name: str, arguments: Any) -> tuple[str, str, str]:
    return session_id, name, json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)


def _pre_tool_answer(decision: str, reason: str) -> dict[str, Any]:
    output: dict[str, Any] = {"hookEventName": "PreToolUse", "permissionDecision": decision}
    if reason:
        output["permissionDecisionReason"] = reason
    return {"hookSpecificOutput": output}


def codex_hook_hash(event: str, matcher: str | None, command: str, timeout: int) -> str:
    """Return the hash Codex trusts a command hook by: SHA-256 of the hook's group as compact sorted JSON.

    A group without a matcher, such as the prompt's, carries no ``matcher`` key.
    """
    group: dict[str, Any] = {
        "event_name": event,
        "hooks": [{"async": False, "command": command, "timeout": timeout, "type": "command"}],
    }
    if matcher is not None:
        group["matcher"] = matcher
    text = json.dumps(group, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def settings_survive(config: Mapping[str, Any]) -> bool:
    """Whether the provider hands ``config["settings"]`` to the CLI.

    The Claude Code provider replaces the configured settings value with one
    of its own when it injects a model endpoint or settings environment
    (``build_claude_options``): then hooks given through it are not installed.
    """
    if config.get("settings_env"):
        return False
    for key in ("model", "fallback_model"):
        model = config.get(key)
        if isinstance(model, Mapping) and (model.get("api_base") or model.get("api_key")):
            return False
    return True


_RAILS: ExternalHarnessRails | None = None


def external_harness_rails(provider_name: str) -> ExternalHarnessRails | None:
    """Return the rails serving ``provider_name`` sessions, or None when no rail extension is enabled."""
    global _RAILS  # pylint: disable=global-statement
    if provider_name not in SUPPORTED_PROVIDERS:
        return None
    if _RAILS is None:
        _RAILS = ExternalHarnessRails()
    return _RAILS if _RAILS.refresh() else None


async def close_external_harness_session(session_id: str) -> None:
    """End a turn the session's stopped harness left open, and forget the session."""
    rails = _RAILS
    if rails is None or not rails.serves(session_id):
        return
    try:
        await rails.turn_end(session_id, "", kind="aborted")
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("[ExternalHarnessRails] the open turn of session %s did not end", session_id)
    rails.release_session(session_id)
