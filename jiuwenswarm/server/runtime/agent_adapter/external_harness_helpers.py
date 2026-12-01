"""Helpers for routing single-agent External Harness sessions."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from typing import Any

from openjiuwen.core.common.constants.constant import INTERACTION
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.stream.base import OutputSchema
from openjiuwen.core.single_agent.interrupt.response import InterruptKind
from openjiuwen.harness.resources import RuntimeSpec, read_agent_template_card
from openjiuwen.harness_protocol import (
    DeliveryMode,
    HarnessCapability,
    HarnessCheckpoint,
    HarnessInput,
    HarnessState,
    HarnessStateError,
    HostCapability,
    ModelSelection,
    ProviderEvent,
    ResumePolicy,
    UnsupportedHarnessCapabilityError,
    json_value_to_builtin,
)
from openjiuwen.harness_providers import (
    HarnessIOAdapter,
    build_harness_context,
    create_harness,
)
from openjiuwen.harness_providers.io_adapter import TURN_LIFECYCLE, to_harness_input

from jiuwenswarm.common.schema.agent import (
    AgentRequest,
    AgentResponse,
    AgentResponseChunk,
)
from jiuwenswarm.common.utils import (
    get_default_project_session_workspace_dir,
    mask_sensitive,
)
from jiuwenswarm.server.runtime import extension_package_manager as equipment
from jiuwenswarm.server.runtime.agent_adapter.external_harness_mcp_env import confine_stdio_mcp_servers
from jiuwenswarm.server.runtime.session.session_metadata import (
    get_session_metadata,
    update_session_metadata,
)
from jiuwenswarm.server.runtime.session.history_io import run_stream_parser

logger = logging.getLogger(__name__)
_BINDING_LOCK = threading.RLock()
_EXTERNAL_HARNESS_KIND = "external_harness"
# The provider event that carries the Claude Code CLI's ``init`` message of a turn.
_CLAUDE_INIT_EVENT = "system/init"
# The provider event that carries the Claude Code CLI's report of a tool call its permission check refused.
_CLAUDE_PERMISSION_DENIED_EVENT = "system/permission_denied"
# The provider event that carries the Claude Code CLI's status messages, among them each change of its permission mode.
_CLAUDE_STATUS_EVENT = "system/status"
_TERMINAL_KINDS = frozenset({"finished", "failed", "aborted"})
_PROVIDER_TO_CLI_AGENT = {
    "claudecode": "claude",
    "codex": "codex",
}
# The checkpoint field that names the CLI session a copy forks.
_FORK_SESSION_KEYS = {
    "claudecode": "session_id",
    "codex": "thread_id",
}

_BYPASS_PERMISSION_MODE = "bypassPermissions"
# The permission modes the Claude Code CLI takes; every mode but the bypass asks.
CLAUDE_PERMISSION_MODES = (
    "default",
    "acceptEdits",
    "plan",
    "bypassPermissions",
    "dontAsk",
    "auto",
)
# The approval policies the Codex CLI takes as a session's permission mode; every policy but "never" asks, and the
# person reviews what it asks.
CODEX_PERMISSION_MODES = (
    "untrusted",
    "on-request",
    "never",
)
_PERMISSION_MODES = {"claudecode": CLAUDE_PERMISSION_MODES, "codex": CODEX_PERMISSION_MODES}
# The longest model name a chat.send may give an External Harness session.
_MAX_MODEL_NAME = 200
# The reasoning efforts each provider's CLI takes: claude_agent_sdk.types.EffortLevel and
# openai_codex.types.ReasoningEffort. A CLI may take fewer for a given model.
_EFFORTS = {
    "claudecode": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
}
# The model value with which the Claude Code CLI runs the model it picks when none is configured.
_CLAUDE_DEFAULT_MODEL = "default"
# The mode of each CLI in which a session asks nothing: a session starts in it unless a mode is given.
_UNASKED_MODES = {"claudecode": _BYPASS_PERMISSION_MODE, "codex": "never"}
_CLI_AGENT_LABELS = {
    "claude": "Claude",
    "codex": "Codex",
}

# The CLI's environment names its session and expert, for a plugin's tool server or hook.
_SESSION_ID_ENV = "JIUWENSWARM_SESSION_ID"
_AGENT_TEMPLATE_ENV = "JIUWENSWARM_AGENT_TEMPLATE"
# The names Claude Code gives its stdio MCP servers for the session and its folder.
_CLAUDE_SESSION_ENV = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PROJECT_DIR")
# Bounds starting the short-lived Codex App Server plus thread/fork, below the
# web client's 60 s session.fork timeout so the server answers first.
_CODEX_FORK_TIMEOUT_SECONDS = 45.0
_ERROR_TEXT: dict[str, tuple[str, str]] = {
    "template_name_type": (
        "agent_template_name 必须是字符串",
        "agent_template_name must be a string",
    ),
    "binding_conflict": (
        "当前会话已绑定三方专家 {template!r}（provider={provider!r}）；请新建会话后切换专家",
        "This session is already bound to external expert {template!r} "
        "(provider={provider!r}); start a new session to switch experts",
    ),
    "cli_not_enabled": (
        "请先在配置界面启用 {label}，再使用该三方专家",
        "Enable {label} in settings before using this external expert",
    ),
    "invalid_runtime_config": (
        "runtime.config 无效: {detail}",
        "runtime.config is invalid: {detail}",
    ),
    "binding_missing": (
        "缺少 External Harness 绑定",
        "External Harness binding is missing",
    ),
    "no_pending_interaction": (
        "当前没有可恢复的交互请求",
        "No interaction is waiting for an answer",
    ),
    "waiting_for_interaction": (
        "任务正在等待交互输入，请先回答交互或取消当前任务",
        "The task is waiting for an answer; reply to the question or cancel it",
    ),
    "empty_steer": (
        "补充输入为空：请输入文字或附加图片",
        "The supplemental input is empty; type a message or attach an image",
    ),
    "task_running": (
        "任务正在进行中，请先取消后再发送新消息",
        "A task is still running; cancel it before sending a new message",
    ),
    "turn_refused": (
        "本轮已被 Rail 扩展拒绝",
        "The turn was refused by a rail extension",
    ),
    "invalid_permission_mode": (
        "permission_mode 无效: {mode!r}；可选值: {modes}",
        "permission_mode is invalid: {mode!r}; expected one of: {modes}",
    ),
    "permission_mode_unsupported": (
        "该三方专家不支持切换 permission_mode",
        "This external expert does not take a permission_mode",
    ),
    "invalid_model": (
        "model 必须是不含空白的字符串，最多 {limit} 个字符",
        "model must be a string without whitespace, of at most {limit} characters",
    ),
    "invalid_effort": (
        "effort 必须是该 CLI 支持的推理档位之一（{efforts}），或用空字符串恢复专家的设置",
        "effort must be one of the reasoning efforts this CLI takes ({efforts}), or an empty string for the expert's own",
    ),
    "startup_failed": (
        "External Harness 启动失败",
        "External Harness startup failed",
    ),
    "fork_at_message_unsupported": (
        "三方专家会话不支持从某条消息处复制；请复制整个会话",
        "A copy of an External Harness session cannot start at a message; copy the whole session",
    ),
    "fork_unsupported": (
        "该三方专家 (provider={provider!r}) 不支持复制其 CLI 会话",
        "This external expert (provider={provider!r}) cannot fork its CLI session",
    ),
    "fork_failed": (
        "复制 CLI 会话失败: {detail}",
        "Forking the CLI session failed: {detail}",
    ),
    "input_rejected": (
        "External Harness 已拒绝该输入",
        "External Harness input was rejected",
    ),
    "turn_not_accepted": (
        "External Harness 未受理新的一轮",
        "External Harness did not accept a new turn",
    ),
    "turn_failed": (
        "External Harness 本轮执行失败",
        "External Harness turn failed",
    ),
    "stream_failed": (
        "External Harness 输出流失败",
        "External Harness output stream failed",
    ),
    "stream_closed": (
        "External Harness 输出流在本轮完成前关闭",
        "External Harness output stream closed before turn completion",
    ),
    "unsupported_intent": (
        "不支持中断意图: {intent}",
        "Unsupported interrupt intent: {intent}",
    ),
    "nothing_to_cancel": (
        "当前没有可取消的 External Harness 任务",
        "There is no External Harness task to cancel",
    ),
    "cancel_unsupported": (
        "当前 External Harness 不支持取消",
        "This External Harness cannot be cancelled",
    ),
    "cancel_failed": (
        "External Harness 取消失败",
        "External Harness cancel failed",
    ),
    "cancel_requested": (
        "已请求取消 External Harness 任务",
        "External Harness cancel requested",
    ),
    "project_settings_route": (
        (
            "项目的 Claude Code 设置 {path} 设置了 {setting}，它可能把此会话的凭据或请求发送到别处；"
            "请从该文件中删除它，或把它移到你的用户设置中，然后再发送"
        ),
        (
            "The project's Claude Code settings {path} set {setting}, which could send this "
            "session's credentials or requests elsewhere; remove it from that file, or move it "
            "to your user settings, then send again"
        ),
    ),
    "fork_expert_changed": (
        "三方专家会话的副本只能沿用原专家 {template!r}；请先恢复原专家选择再复制，或新建会话后切换专家",
        (
            "A copy of an External Harness session keeps its expert {template!r}; "
            "restore that expert before copying, or start a new session to switch experts"
        ),
    ),
}


class ExternalHarnessBindingError(ValueError):
    """A request conflicts with the immutable runtime kind of its session."""


class ProjectSettingsRouteError(ValueError):
    """A project's Claude Code settings choose where the session's requests go."""

    code = "project_settings_route"

    def __init__(self, path: Path, setting: str) -> None:
        super().__init__(_error_text(self.code, path=path, setting=setting))
        self.details = {"file": str(path), "setting": setting}


def _error_text(key: str, **values: object) -> str:
    zh_text, en_text = _ERROR_TEXT[key]
    use_en = True
    try:
        from jiuwenswarm.enterprise.config.preferred_language import (
            resolve_preferred_language,
        )

        use_en = resolve_preferred_language() == "en"
    except Exception:
        logger.debug("read preferred_language failed, fallback to en", exc_info=True)
    return (en_text if use_en else zh_text).format(**values)


def _requested_template_name(params: dict[str, Any] | None) -> str | None:
    if not isinstance(params, dict):
        return None
    value = params.get("agent_template_name")
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(_error_text("template_name_type"))
    return value.strip() or None


async def _load_requested_runtime(
    agent_template_name: str,
) -> tuple[str, Path, RuntimeSpec | None]:
    """Locate the expert and read its runtime from openjiuwen's manifest card.

    Only ``manifest.json`` is read here; the package is parsed in full once,
    inside ``create_harness``.
    """
    runtime_name = equipment.resolve_equipment_runtime_id(
        "agent_templates",
        agent_template_name,
    )
    package_path = equipment.resolve_agent_template_dir(runtime_name)
    card = await read_agent_template_card(package_path / "manifest.json")
    return runtime_name, package_path, equipment.agent_template_runtime(card)


def _binding_conflict_error(
    bound_template_name: str,
    bound_provider_name: str,
) -> ExternalHarnessBindingError:
    return ExternalHarnessBindingError(
        _error_text(
            "binding_conflict",
            template=bound_template_name,
            provider=bound_provider_name,
        )
    )


async def resolve_external_harness_binding(
    session_id: str,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    """Resolve and enforce one session's immutable External Harness binding."""
    requested_name = _requested_template_name(params)
    # Read the card before taking the (thread) lock: the lock guards only the
    # session metadata check below and must not be held across an await.
    requested = await _load_requested_runtime(requested_name) if requested_name else None

    with _BINDING_LOCK:
        metadata = get_session_metadata(session_id, cache_bust=True)
        stored = metadata.get("session_runtime_binding")
        if isinstance(stored, dict) and stored.get("kind") == _EXTERNAL_HARNESS_KIND:
            bound_name = str(stored.get("agent_template_name") or "")
            bound_provider = str(stored.get("provider_name") or "")
            if requested is None:
                raise _binding_conflict_error(bound_name, bound_provider)

            runtime_name, package_path, runtime = requested
            if (
                runtime is None
                or runtime_name != bound_name
                or runtime.provider_name != bound_provider
            ):
                raise _binding_conflict_error(bound_name, bound_provider)
            return {
                "kind": _EXTERNAL_HARNESS_KIND,
                "agent_template_name": runtime_name,
                "provider_name": runtime.provider_name,
                "runtime": runtime,
                "package_path": package_path,
            }

        if requested is None:
            return {"kind": "deep_agent"}

        runtime_name, package_path, runtime = requested
        if runtime is None:
            return {"kind": "deep_agent"}

        binding = {
            "kind": _EXTERNAL_HARNESS_KIND,
            "agent_template_name": runtime_name,
            "provider_name": runtime.provider_name,
        }
        return {
            **binding,
            "runtime": runtime,
            "package_path": package_path,
        }


def persist_external_harness_binding(
    session_id: str,
    binding: Mapping[str, Any],
) -> None:
    """Persist immutable External binding after the session child accepts it."""
    if binding.get("kind") != _EXTERNAL_HARNESS_KIND:
        return
    agent_template_name = str(binding.get("agent_template_name") or "").strip()
    provider_name = str(binding.get("provider_name") or "").strip()
    if not agent_template_name or not provider_name:
        return
    stored_binding = {
        "kind": _EXTERNAL_HARNESS_KIND,
        "agent_template_name": agent_template_name,
        "provider_name": provider_name,
    }
    with _BINDING_LOCK:
        metadata = get_session_metadata(session_id, cache_bust=True)
        stored = metadata.get("session_runtime_binding")
        if isinstance(stored, dict) and stored.get("kind") == _EXTERNAL_HARNESS_KIND:
            bound_name = str(stored.get("agent_template_name") or "")
            bound_provider = str(stored.get("provider_name") or "")
            if bound_name == agent_template_name and bound_provider == provider_name:
                return
            raise _binding_conflict_error(bound_name, bound_provider)
        update_session_metadata(
            session_id=session_id,
            session_runtime_binding=stored_binding,
            touch_last_message_at=False,
            cache_bust=True,
            sync_write=True,
        )


async def load_persisted_external_harness_binding(
    session_id: str,
) -> dict[str, Any] | None:
    """Return the stored External binding, including runtime and package path."""
    metadata = get_session_metadata(session_id, cache_bust=True)
    stored = metadata.get("session_runtime_binding")
    if not isinstance(stored, dict) or stored.get("kind") != _EXTERNAL_HARNESS_KIND:
        return None
    template_name = str(stored.get("agent_template_name") or "").strip()
    if not template_name:
        return None
    return await resolve_external_harness_binding(
        session_id,
        {"agent_template_name": template_name},
    )


def _session_workspace(session_id: str) -> Path:
    """Return the working folder an External Harness of the session runs in.

    A session that works in a linked worktree of its project runs in that
    worktree (``_existing_session_worktree``).
    """
    project_dir = get_session_metadata(session_id, cache_bust=True).get("project_dir")
    if isinstance(project_dir, str) and project_dir.strip():
        project = Path(project_dir.strip()).expanduser().resolve(strict=False)
        return _existing_session_worktree(project, session_id) or project
    return get_default_project_session_workspace_dir(session_id).resolve(strict=False)


async def _provider_launch_settings(
    session_id: str, provider_name: str,
) -> tuple[Any, dict[str, str]]:
    """Return the provider configuration and CLI environment of a normal start.

    The configuration is the expert's runtime configuration merged with the
    host's CLI settings, as ``start_external_harness`` builds it. The
    environment is agent-core's own merge of the process environment, the
    provider's ``env`` and the context environment, which a normal start
    passes as ``os.environ``.
    """
    runtime = await load_persisted_external_harness_binding(session_id) or {}
    config = _merge_host_external_cli_config(
        provider_name, _runtime_config(runtime.get("runtime") or {}),
    )
    if provider_name == "codex":
        from openjiuwen.harness_providers.codex.config import CodexHarnessConfig
        from openjiuwen.harness_providers.codex.options import build_process_env
        parse = CodexHarnessConfig.from_mapping
    else:
        from openjiuwen.harness_providers.claudecode.config import (
            ClaudeCodeHarnessConfig,
        )
        from openjiuwen.harness_providers.claudecode.options import build_process_env
        parse = ClaudeCodeHarnessConfig.from_mapping
    try:
        harness_config = parse(config)
    except (TypeError, ValueError) as exc:
        raise ValueError(_error_text("invalid_runtime_config", detail=exc)) from exc
    return harness_config, build_process_env(harness_config, dict(os.environ))


class _ClaudeProjectFiles:
    """Claude Code transcript files under one projects folder, as an SDK session store.

    ``load`` reads a session's transcript; ``append`` writes the fork into the
    target's project, where the target's CLI resumes it.
    """

    def __init__(self, projects: Path, target_key: str) -> None:
        self._projects = projects
        self._target_key = target_key
        self._created: set[Path] = set()

    def _read(self, key: Mapping[str, str]) -> list[dict[str, Any]] | None:
        name = f"{key['session_id']}.jsonl"
        path = self._projects / key["project_key"] / name
        if not path.is_file():
            # A transcript whose folder name differs from project_key_for_directory
            # (a long path) is found by session id in any project, if only one has it.
            found = sorted(self._projects.glob(f"*/{name}"))
            if not found:
                return None
            if len(found) > 1:
                raise LookupError(
                    f"Claude Code transcript {name} is in several projects: "
                    + ", ".join(str(match.parent) for match in found)
                )
            path = found[0]
        entries: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
        return entries

    def _write(self, key: Mapping[str, str], entries: list[Any]) -> None:
        folder = self._projects / self._target_key
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{key['session_id']}.jsonl"
        if path in self._created:
            flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        else:
            # A new transcript is private and never an existing file or link,
            # as the SDK's own fork_session creates it.
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL

        def opener(name: str, _flags: int) -> int:
            return os.open(name, flags, 0o600)

        with open(path, "a", encoding="utf-8", opener=opener) as out:
            self._created.add(path)
            out.writelines(
                json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n" for entry in entries
            )

    async def load(self, key: Mapping[str, str]) -> list[dict[str, Any]] | None:
        """Return the transcript entries of the session ``key`` names, or None."""
        return await asyncio.to_thread(self._read, key)

    async def append(self, key: Mapping[str, str], entries: list[Any]) -> None:
        """Append ``entries`` to the fork's transcript in the target's project."""
        await asyncio.to_thread(self._write, key, entries)


def _claude_projects_dir(env: Mapping[str, str]) -> Path:
    """Return the projects folder of a Claude Code CLI that runs with ``env``."""
    config_dir = env.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        return Path(config_dir) / "projects"
    home = env.get("HOME")
    return (Path(home) if home else Path.home()) / ".claude" / "projects"


async def _fork_claude_session(
    source_session: str, source_cwd: Path, target_cwd: Path, env: Mapping[str, str],
) -> str:
    """Fork a Claude Code session in the store the CLI uses with ``env``.

    Raises:
        FileNotFoundError: The source transcript is not in that store.
    """
    from jiuwenswarm.common.external_cli_runtime import (
        activate_external_cli_runtime_paths,
    )

    # A frozen app installs claude_agent_sdk outside the bundle; this process
    # must expose its site-packages before importing it.
    activate_external_cli_runtime_paths()
    from claude_agent_sdk import fork_session_via_store, project_key_for_directory

    projects = _claude_projects_dir(env)
    store = _ClaudeProjectFiles(projects, project_key_for_directory(target_cwd))
    try:
        result = await fork_session_via_store(store, source_session, directory=str(source_cwd))
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Claude Code transcript {source_session}.jsonl not found under {projects}"
        ) from exc
    return result.session_id


async def _fork_codex_thread(
    source_thread: str, harness_config: Any, env: dict[str, str], target_cwd: Path,
) -> str:
    """Fork a Codex thread through a short-lived App Server started like the harness's.

    Raises:
        TimeoutError: The App Server did not start and fork the thread within
            ``_CODEX_FORK_TIMEOUT_SECONDS``.
    """
    from openai_codex import AsyncCodex, CodexConfig

    config = CodexConfig(
        codex_bin=harness_config.codex_bin,
        config_overrides=tuple(harness_config.config_overrides),
        cwd=str(target_cwd),
        env=env,
    )

    async def fork() -> str:
        async with AsyncCodex(config=config) as codex:
            thread = await codex.thread_fork(source_thread, cwd=str(target_cwd))
        return str(thread.id)

    try:
        return await asyncio.wait_for(fork(), timeout=_CODEX_FORK_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        raise TimeoutError(
            f"codex thread/fork did not finish within {_CODEX_FORK_TIMEOUT_SECONDS:g}s"
        ) from exc


async def _discard_cli_fork(
    provider_name: str,
    forked: str,
    harness_config: Any,
    env: dict[str, str],
    target_cwd: Path,
) -> None:
    """Remove a CLI fork that no copy is bound to; log what cannot be removed."""
    try:
        if provider_name == "claudecode":
            from claude_agent_sdk import project_key_for_directory

            transcript = _claude_projects_dir(env) / project_key_for_directory(target_cwd) / f"{forked}.jsonl"
            await asyncio.to_thread(transcript.unlink, missing_ok=True)
            # The project folder goes too when the fork was the only file in it.
            with contextlib.suppress(OSError):
                await asyncio.to_thread(transcript.parent.rmdir)
            return
        from openai_codex import AsyncCodex, CodexConfig

        config = CodexConfig(
            codex_bin=harness_config.codex_bin,
            config_overrides=tuple(harness_config.config_overrides),
            cwd=str(target_cwd),
            env=env,
        )

        async def archive() -> None:
            async with AsyncCodex(config=config) as codex:
                await codex.thread_archive(forked)

        await asyncio.wait_for(archive(), timeout=_CODEX_FORK_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Removing the unused %s fork %s failed: %s",
            provider_name,
            forked,
            _visible_error(exc, type(exc).__name__),
        )


def check_external_harness_fork(
    source_session_id: str,
    *,
    at_message: bool = False,
    session_equipment_override: Mapping[str, object] | None = None,
) -> None:
    """Refuse, before anything is copied, a copy that ``fork_external_harness_session`` refuses.

    Raises:
        ValueError: The source is an External Harness session and the copy
            starts at a message or switches or clears the expert.
    """
    stored = get_session_metadata(source_session_id, cache_bust=True).get("session_runtime_binding")
    if not isinstance(stored, dict) or stored.get("kind") != _EXTERNAL_HARNESS_KIND:
        return
    if at_message:
        raise ValueError(_error_text("fork_at_message_unsupported"))
    _check_fork_keeps_expert(str(stored.get("agent_template_name") or ""), session_equipment_override)


def _check_fork_keeps_expert(
    bound_template_name: str,
    session_equipment_override: Mapping[str, object] | None,
) -> None:
    """Refuse a copy whose equipment override names an expert other than the bound one.

    The copy is bound to the source's expert and the binding cannot change, so
    an override switching (or clearing) the expert would leave a copy whose
    every message fails with ``binding_conflict``.

    Raises:
        ValueError: The override selects a different expert or clears it.
    """
    if not session_equipment_override or "agent_template_name" not in session_equipment_override:
        return
    requested = session_equipment_override.get("agent_template_name")
    requested_name = requested.strip() if isinstance(requested, str) else ""
    keeps_expert = False
    if requested_name:
        try:
            keeps_expert = (
                equipment.resolve_equipment_runtime_id("agent_templates", requested_name)
                == bound_template_name
            )
        except Exception:
            logger.debug("resolve requested expert %r failed", requested_name, exc_info=True)
    if not keeps_expert:
        raise ValueError(_error_text("fork_expert_changed", template=bound_template_name))


async def fork_external_harness_session(
    source_session_id: str,
    target_session_id: str,
    *,
    at_message: bool = False,
    session_equipment_override: Mapping[str, object] | None = None,
) -> bool:
    """Bind a copy of an External Harness session to a fork of its CLI session.

    The target is bound to the source's expert, and its harness resumes from a
    fork of the source's CLI session (Claude Code ``fork_session_via_store``,
    Codex ``thread/fork``), placed for the target's working folder; the
    source's own CLI session is unchanged. The fork reads the CLI's sessions
    with the configuration and environment a normal start of the expert gets.
    A source that has run no turn has no CLI session yet, and the target starts
    one of its own. Return False when the source is
    not an External Harness session.

    Args:
        source_session_id: Session being copied.
        target_session_id: The copy.
        at_message: Whether the copy starts at a message; refused for an
            External Harness session.
        session_equipment_override: Equipment the copy was given in place of
            the source's; refused when it switches or clears the expert.

    Raises:
        ValueError: The copy is refused, or forking the CLI session failed.
    """
    stored = get_session_metadata(source_session_id, cache_bust=True).get("session_runtime_binding")
    if not isinstance(stored, dict) or stored.get("kind") != _EXTERNAL_HARNESS_KIND:
        return False
    if at_message:
        raise ValueError(_error_text("fork_at_message_unsupported"))
    agent_template_name = str(stored.get("agent_template_name") or "")
    provider_name = str(stored.get("provider_name") or "")
    _check_fork_keeps_expert(agent_template_name, session_equipment_override)
    binding: dict[str, Any] = {
        "kind": _EXTERNAL_HARNESS_KIND,
        "agent_template_name": agent_template_name,
        "provider_name": provider_name,
    }
    source_checkpoint = _load_external_harness_checkpoint(
        session_id=source_session_id,
        agent_template_name=agent_template_name,
        provider_name=provider_name,
    )
    target_checkpoint: HarnessCheckpoint | None = None
    discard: tuple[Any, dict[str, str], Path] | None = None
    if source_checkpoint is not None:
        data = dict(source_checkpoint.data)
        key = _FORK_SESSION_KEYS.get(provider_name)
        if key is None or not isinstance(data.get(key), str):
            raise ValueError(_error_text("fork_unsupported", provider=provider_name))
        target_cwd = _session_workspace(target_session_id)
        try:
            harness_config, env = await _provider_launch_settings(source_session_id, provider_name)
            if provider_name == "claudecode":
                forked = await _fork_claude_session(
                    data[key], _session_workspace(source_session_id), target_cwd, env,
                )
            else:
                forked = await _fork_codex_thread(data[key], harness_config, env, target_cwd)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(
                _error_text("fork_failed", detail=_visible_error(exc, type(exc).__name__))
            ) from exc
        data[key] = forked
        discard = (harness_config, env, target_cwd)
        data["resumed"] = False
        target_checkpoint = HarnessCheckpoint(
            provider=source_checkpoint.provider,
            schema_version=source_checkpoint.schema_version,
            agent_id=source_checkpoint.agent_id,
            host_session_id=target_session_id,
            checkpoint_id=f"fork-{uuid.uuid4().hex}",
            sequence=0,
            data=data,
            provider_session_id=forked,
        )
    try:
        with _BINDING_LOCK:
            update_session_metadata(
                session_id=target_session_id,
                session_runtime_binding=binding,
                **(
                    {
                        "session_harness_checkpoint": _checkpoint_metadata(
                            target_checkpoint,
                            agent_template_name=agent_template_name,
                            provider_name=provider_name,
                        )
                    }
                    if target_checkpoint is not None
                    else {}
                ),
                touch_last_message_at=False,
                cache_bust=True,
                sync_write=True,
            )
    except BaseException:
        if discard is not None and target_checkpoint is not None:
            # The copy is not bound to the fork; remove it instead of leaving it behind.
            await _discard_cli_fork(provider_name, target_checkpoint.provider_session_id or "", *discard)
        raise
    return True


def _runtime_config(runtime: RuntimeSpec | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(runtime, RuntimeSpec):
        return dict(runtime.config)
    config = runtime.get("config")
    return dict(config) if isinstance(config, Mapping) else {}


def _host_external_cli_agents() -> list[Any]:
    from jiuwenswarm.common.config import EXTERNAL_CLI_AGENTS_CONFIG_PATH, get_config

    current: Any = get_config()
    for segment in EXTERNAL_CLI_AGENTS_CONFIG_PATH:
        if not isinstance(current, Mapping):
            return []
        current = current.get(segment)
    return list(current) if isinstance(current, list) else []


def _host_cli_agent_entry(cli_agent: str) -> Mapping[str, Any] | None:
    for item in _host_external_cli_agents():
        if item == cli_agent:
            return {"cli_agent": cli_agent}
        if isinstance(item, Mapping) and str(item.get("cli_agent") or "") == cli_agent:
            return item
    return None


def _merge_host_external_cli_config(
    provider_name: str,
    package_config: dict[str, Any],
) -> dict[str, Any]:
    cli_agent = _PROVIDER_TO_CLI_AGENT.get(provider_name)
    if cli_agent is None:
        return package_config
    entry = _host_cli_agent_entry(cli_agent)
    if entry is None:
        raise ValueError(
            _error_text("cli_not_enabled", label=_CLI_AGENT_LABELS[cli_agent])
        )
    from jiuwenswarm.common.external_cli_runtime import activate_external_cli_runtime_paths

    activate_external_cli_runtime_paths()
    merged = dict(package_config)
    # Manifest keys win, including an explicit false or null.
    if provider_name == "codex":
        merged.setdefault("bypass_approvals_and_sandbox", True)
        merged.setdefault("system_prompt_mode", "replace")
        turn_idle_timeout_s = 300.0
        raw_idle = entry.get("codex_turn_idle_timeout_s")
        if raw_idle is not None:
            try:
                parsed_idle = float(raw_idle)
                if parsed_idle > 0:
                    turn_idle_timeout_s = parsed_idle
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid codex_turn_idle_timeout_s=%r in external_cli_agents; using 300s",
                    raw_idle,
                )
        merged.setdefault("turn_idle_timeout_s", turn_idle_timeout_s)
    elif provider_name == "claudecode":
        from openjiuwen.harness_providers.claudecode.config import (
            DEFAULT_CLAUDE_MAX_BUFFER_SIZE,
        )

        merged.setdefault("permission_mode", "bypassPermissions")
        merged.setdefault("system_prompt_mode", "append")
        merged.setdefault("max_buffer_size", DEFAULT_CLAUDE_MAX_BUFFER_SIZE)
    cli_path = str(entry.get("cli_path") or "").strip()
    if cli_path:
        merged.setdefault("cli_path", cli_path)
    from jiuwenswarm.common.windows_cli_paths import resolve_preserved_cli_path

    for field in ("cli_path", "codex_bin") if provider_name == "codex" else ("cli_path",):
        if merged.get(field):
            merged[field] = resolve_preserved_cli_path(merged[field])
    return merged


def _supports_checkpoint(harness: Any) -> bool:
    card = getattr(harness, "card", None)
    supports = getattr(card, "supports", None)
    return callable(supports) and bool(supports(HarnessCapability.CHECKPOINT))


def _load_external_harness_checkpoint(
    *,
    session_id: str,
    agent_template_name: str,
    provider_name: str,
) -> HarnessCheckpoint | None:
    stored = get_session_metadata(session_id, cache_bust=True).get(
        "session_harness_checkpoint"
    )
    if not isinstance(stored, dict) or (
        stored.get("agent_template_name") != agent_template_name
        or stored.get("provider_name") != provider_name
    ):
        return None
    payload = stored.get("checkpoint")
    if not isinstance(payload, dict):
        return None
    try:
        checkpoint = HarnessCheckpoint(
            provider=str(payload["provider"]),
            schema_version=str(payload["schema_version"]),
            agent_id=str(payload["agent_id"]),
            host_session_id=str(payload["host_session_id"]),
            checkpoint_id=str(payload["checkpoint_id"]),
            sequence=int(payload["sequence"]),
            data=payload.get("data") if isinstance(payload.get("data"), dict) else {},
            provider_session_id=payload.get("provider_session_id"),
            revision=payload.get("revision"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning(
            "Ignoring invalid External Harness checkpoint for session %s: %s",
            session_id,
            _visible_error(exc, "invalid checkpoint"),
        )
        return None
    expected_agent_id = (
        f"external_harness:{provider_name}:{agent_template_name}"
    )
    if (
        checkpoint.agent_id != expected_agent_id
        or checkpoint.host_session_id != session_id
    ):
        logger.warning(
            "Ignoring out-of-scope External Harness checkpoint for session %s",
            session_id,
        )
        return None
    return checkpoint


def _checkpoint_metadata(
    checkpoint: HarnessCheckpoint,
    *,
    agent_template_name: str,
    provider_name: str,
) -> dict[str, Any]:
    return {
        "agent_template_name": agent_template_name,
        "provider_name": provider_name,
        "checkpoint": {
            "provider": checkpoint.provider,
            "schema_version": checkpoint.schema_version,
            "agent_id": checkpoint.agent_id,
            "host_session_id": checkpoint.host_session_id,
            "checkpoint_id": checkpoint.checkpoint_id,
            "sequence": checkpoint.sequence,
            "data": json_value_to_builtin(checkpoint.data),
            "provider_session_id": checkpoint.provider_session_id,
            "revision": checkpoint.revision,
        },
    }


async def _persist_external_harness_checkpoint(
    adapter: Any,
    io: HarnessIOAdapter,
    session_id: str,
) -> None:
    binding = getattr(adapter, "_external_harness_binding", None)
    harness = getattr(io, "harness", None)
    if not isinstance(binding, dict) or not _supports_checkpoint(harness):
        return
    try:
        checkpoint = await harness.export_checkpoint()
        if checkpoint is None:
            return
        agent_template_name = str(binding["agent_template_name"])
        provider_name = str(binding["provider_name"])
        expected_agent_id = (
            f"external_harness:{provider_name}:{agent_template_name}"
        )
        if (
            checkpoint.agent_id != expected_agent_id
            or checkpoint.host_session_id != session_id
        ):
            logger.warning(
                "Skipping out-of-scope External Harness checkpoint for session %s",
                session_id,
            )
            return
        update_session_metadata(
            session_id=session_id,
            session_harness_checkpoint=_checkpoint_metadata(
                checkpoint,
                agent_template_name=agent_template_name,
                provider_name=provider_name,
            ),
            touch_last_message_at=False,
            cache_bust=True,
            sync_write=True,
        )
    except Exception as exc:
        logger.warning(
            "External Harness checkpoint export failed for session %s: %s",
            session_id,
            _visible_error(exc, "checkpoint export failed"),
        )


def _cli_command_observer(provider_name: str, report: dict[str, Any]) -> Any:
    """Return an event observer that keeps the CLI's latest report of its commands in ``report``, or None.

    The Claude Code CLI names the slash commands it loaded in the ``init``
    message of every turn (``slash_commands``), and which of them are skills
    (``skills``). The provider hands that message on as the provider event
    ``system/init``.
    """
    if provider_name != "claudecode":
        return None

    async def _observe(envelope: Any) -> None:
        event = getattr(envelope, "event", None)
        if not isinstance(event, ProviderEvent) or event.event_type != _CLAUDE_INIT_EVENT:
            return
        data = json_value_to_builtin(event.payload)
        if isinstance(data, dict) and isinstance(data.get("slash_commands"), list):
            report["init"] = data

    return _observe


def _cli_commands(init: Mapping[str, Any], server_info: Any) -> dict[str, Any]:
    """The CLI's commands as the session's metadata keeps them.

    Each command the CLI loaded, in its order, with the description and the
    argument hint its server info gives (a command file's description ends
    with ``(project)`` or ``(user)``, as the CLI labels it), and the names of
    the skills among them.
    """
    listed = server_info.get("commands") if isinstance(server_info, Mapping) else None
    described = {
        str(item.get("name")): item
        for item in (listed if isinstance(listed, list) else [])
        if isinstance(item, Mapping)
    }
    commands = []
    for name in init.get("slash_commands") or []:
        if not isinstance(name, str) or not name:
            continue
        about = described.get(name, {})
        commands.append({
            "name": name,
            "description": str(about.get("description") or ""),
            "argument_hint": str(about.get("argumentHint") or ""),
        })
    skills = [name for name in init.get("skills") or [] if isinstance(name, str) and name]
    return {"provider": "claudecode", "commands": commands, "skills": skills}


def _cli_permission_observer(provider_name: str, report: dict[str, Any]) -> Any:
    """Return an event observer that keeps the turn's permission modes and refused tool calls in ``report``, or None.

    The Claude Code CLI names the permission mode it runs a turn in in the
    turn's ``init`` message (``permissionMode``), which differs from the mode
    the session asked for when the CLI cannot run in that mode, as Auto on a
    model without it; it reports each later change of its mode in a
    ``status`` message, as when an approved plan leaves Plan. A ``status``
    message before the turn's ``init`` is the change the session asked for
    before the turn. The CLI reports each tool call its permission check
    refused without asking, such as a call its Auto mode's classifier
    blocked, as a ``permission_denied`` system message: the tool, its call
    id, the kind of the decision (``decision_reason_type``, ``classifier``
    for Auto's classifier) and its reason. The provider hands these messages
    on as the provider events ``system/init``, ``system/status`` and
    ``system/permission_denied``; each mode and each refusal is kept with
    the time of its event (``at``, Unix seconds).
    """
    if provider_name != "claudecode":
        return None

    async def _observe(envelope: Any) -> None:
        event = getattr(envelope, "event", None)
        if not isinstance(event, ProviderEvent):
            return
        data = json_value_to_builtin(event.payload)
        if not isinstance(data, dict):
            return
        at = float(getattr(envelope, "timestamp", 0.0) or 0.0)
        mode = data.get("permissionMode")
        if event.event_type in (_CLAUDE_INIT_EVENT, _CLAUDE_STATUS_EVENT) and isinstance(mode, str) and mode:
            modes = report.setdefault("modes", [])
            if event.event_type == _CLAUDE_INIT_EVENT and not modes:
                modes.append({"mode": mode, "at": at})
            elif modes and mode != modes[-1]["mode"]:
                modes.append({"mode": mode, "at": at})
            return
        if event.event_type != _CLAUDE_PERMISSION_DENIED_EVENT:
            return
        report.setdefault("denied", []).append({
            "tool": str(data.get("tool_name") or ""),
            "call_id": str(data.get("tool_use_id") or ""),
            "reason_type": str(data.get("decision_reason_type") or ""),
            "reason": str(data.get("decision_reason") or data.get("message") or ""),
            "at": at,
        })

    return _observe


def _observe_all(observers: list[Any]) -> Any:
    """Return one event observer that hands each event to ``observers`` in order."""

    async def _observe(envelope: Any) -> None:
        for observer in observers:
            await observer(envelope)

    return _observe


def _begin_cli_permissions(io: Any, request: AgentRequest, requested: str | None = None) -> None:
    """Start the session's report of a new turn's permissions, under the turn's request id.

    ``requested`` is the permission mode the session runs the turn in.
    """
    report = getattr(io, "_cli_permissions", None)
    if isinstance(report, dict):
        report.clear()
        report["request_id"] = str(request.request_id or "")
        report["requested"] = requested


async def _persist_cli_permissions(io: Any, session_id: str) -> None:
    """Keep the CLI's report of the turn's permissions in the session's metadata.

    ``session.get_metadata`` then gives it as ``external_harness_permissions``:
    the request id of the turn, the mode the session asked for
    (``requested``), the mode the CLI started the turn in followed by each
    mode it changed to after that (``modes``), and each tool call the CLI's
    permission check refused in it (``denied``), each with the time the CLI
    reported it (``at``), so that a client tells the person in which mode
    the turn ran and why a call did not run, at the point of the turn where
    it happened. The report of each turn replaces the last one's.
    """
    report = getattr(io, "_cli_permissions", None)
    if not isinstance(report, dict) or "request_id" not in report:
        return
    try:
        update_session_metadata(
            session_id=session_id,
            external_harness_permissions={
                "provider": "claudecode",
                "request_id": report["request_id"],
                "requested": report.get("requested"),
                "modes": list(report.get("modes") or []),
                "denied": list(report.get("denied") or []),
            },
            touch_last_message_at=False,
            cache_bust=True,
            sync_write=True,
        )
    except Exception as exc:
        logger.warning(
            "Keeping the CLI's permissions failed for session %s: %s",
            session_id,
            _visible_error(exc, "permissions not kept"),
        )


async def _persist_cli_commands(io: Any, session_id: str) -> None:
    """Keep the commands the session's CLI last reported in the session's metadata.

    ``session.get_metadata`` then gives them as ``external_harness_commands``,
    so that a client offers the session's slash commands. Nothing is written
    while the report is unchanged.
    """
    report = getattr(io, "_cli_commands", None)
    if not isinstance(report, dict) or not isinstance(report.get("init"), dict):
        return
    try:
        client = _claude_sdk_client(io)
        server_info = await client.get_server_info() if client is not None else None
        commands = _cli_commands(report["init"], server_info)
        if commands == report.get("kept"):
            return
        update_session_metadata(
            session_id=session_id,
            external_harness_commands=commands,
            touch_last_message_at=False,
            cache_bust=True,
            sync_write=True,
        )
        report["kept"] = commands
    except Exception as exc:
        logger.warning(
            "Keeping the CLI's commands failed for session %s: %s",
            session_id,
            _visible_error(exc, "commands not kept"),
        )


def _session_env(session_id: str, agent_template_name: str) -> dict[str, str]:
    """Return the environment that names an External Harness session to its CLI."""
    return {_SESSION_ID_ENV: session_id, _AGENT_TEMPLATE_ENV: agent_template_name}


async def start_external_harness(
    *,
    session_id: str,
    agent_template_name: str,
    provider_name: str,
    runtime: RuntimeSpec | Mapping[str, Any],
    package_path: str | Path,
    language: str,
    cwd: str | Path,
    env: Mapping[str, str],
    permission_mode: str | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> HarnessIOAdapter:
    """Create and start one session-owned External Harness adapter.

    ``effort`` is the session's own reasoning effort; without one the effort
    of the expert's manifest applies.

    ``permission_mode`` is the session's own mode; without one the mode of
    the expert's manifest applies. A Claude Code session in any mode but
    ``bypassPermissions`` asks before a tool runs, and so does a Codex session
    in any approval policy but ``never``. ``model`` is the session's own
    model; without one the model of the expert's manifest applies.

    The CLI's environment names the session (``JIUWENSWARM_SESSION_ID``) and
    its expert (``JIUWENSWARM_AGENT_TEMPLATE``), over ``env`` and the
    manifest's own ``env``. Claude Code hands its environment to its hook
    commands and expands it in MCP headers. On macOS and Linux, each stdio
    MCP server of the manifest starts through ``external_harness_mcp_env``,
    which gives it the variables of its own ``env``, the session's names and
    a small base, in place of the CLI's whole environment. Codex hands a stdio MCP server only
    the variables of ``mcp_env_passthrough``, so both names are added to it.
    A plugin's stdio tool server or hook can thus tell which session calls it.
    """
    config = _merge_host_external_cli_config(provider_name, _runtime_config(runtime))
    if permission_mode is not None and provider_name in _PERMISSION_MODES:
        config["permission_mode"] = permission_mode
    if model:
        configured = config.get("model")
        config["model"] = {**(configured if isinstance(configured, Mapping) else {}), "model": model}
    if effort:
        configured = config.get("model")
        config["model"] = {**(configured if isinstance(configured, Mapping) else {}), "effort": effort}
    asks = _session_asks(provider_name, config)
    mode = str(config.get("permission_mode") or _UNASKED_MODES.get(provider_name, ""))
    rails = _external_harness_rails(provider_name)
    if rails is not None:
        config = await _install_rail_hooks(
            rails,
            config,
            session_id=session_id,
            provider_name=provider_name,
            agent_template_name=agent_template_name,
        )
    settings_file: Path | None = None
    if provider_name == "claudecode":
        # The route of the CLI's requests is pinned above a project's .claude
        # files, in a file the CLI is given by its path.
        try:
            config, settings_file = await _prepare_claude_settings(
                config, {**env, **_session_env(session_id, agent_template_name)},
            )
        except (TypeError, ValueError) as exc:
            if rails is not None:
                rails.release_session(session_id)
            raise ValueError(_error_text("invalid_runtime_config", detail=exc)) from exc
    try:
        return await _start_external_io(
            session_id=session_id,
            agent_template_name=agent_template_name,
            provider_name=provider_name,
            package_path=package_path,
            language=language,
            cwd=cwd,
            env=env,
            config=config,
            rails=rails,
            asks=asks,
            mode=mode,
            settings_file=settings_file,
        )
    except BaseException:
        _remove_private_settings(settings_file)
        raise


async def _start_external_io(
    *,
    session_id: str,
    agent_template_name: str,
    provider_name: str,
    package_path: str | Path,
    language: str,
    cwd: str | Path,
    env: Mapping[str, str],
    config: dict[str, Any],
    rails: Any,
    asks: bool,
    mode: str,
    settings_file: Path | None,
) -> HarnessIOAdapter:
    """Create and start the harness of ``start_external_harness`` from its prepared ``config``.

    ``settings_file`` is kept on the returned adapter, for
    ``stop_external_harness`` to remove.
    """
    if provider_name == "codex":
        # The Codex provider takes no permission mode; the session's policy is set on its client after start.
        config.pop("permission_mode", None)
        passthrough = config.get("mcp_env_passthrough")
        if passthrough is None or isinstance(passthrough, (list, tuple)):
            # Codex gives a stdio MCP server only these variables of its environment.
            kept = list(passthrough or ())
            config["mcp_env_passthrough"] = [*kept, *(name for name in (_SESSION_ID_ENV, _AGENT_TEMPLATE_ENV) if name not in kept)]
    try:
        harness = create_harness(
            manifest=package_path,
            provider=provider_name,
            config=config,
            language=language,
        )
    except ValueError as exc:
        raise ValueError(_error_text("invalid_runtime_config", detail=exc)) from exc
    checkpoint = (
        _load_external_harness_checkpoint(
            session_id=session_id,
            agent_template_name=agent_template_name,
            provider_name=provider_name,
        )
        if _supports_checkpoint(harness)
        else None
    )
    context = build_harness_context(
        manifest=package_path,
        provider=provider_name,
        host_session_id=session_id,
        agent_id=f"external_harness:{provider_name}:{agent_template_name}",
        agent_name=agent_template_name,
        language=language,
        cwd=str(cwd),
        env={**env, **_session_env(session_id, agent_template_name)},
        resume_policy=(
            ResumePolicy.RESUME_IF_AVAILABLE
            if checkpoint is not None
            else ResumePolicy.NEW
        ),
        checkpoint=checkpoint,
    )
    if provider_name == "claudecode":
        # Claude Code starts a stdio MCP server with its whole environment, which is Swarm's.
        context = confine_stdio_mcp_servers(
            context, keep=(*_session_env(session_id, agent_template_name), *_CLAUDE_SESSION_ENV),
        )
    if rails is not None and rails.has_tools() and provider_name == "claudecode":
        # The tools the rail extensions registered, beside the manifest's MCP servers.
        context = dataclasses.replace(
            context,
            mcp_servers=(*context.mcp_servers, rails.mcp_server(session_id)),
            host_capabilities=context.host_capabilities | {HostCapability.MCP_SERVERS},
        )
    cli_commands: dict[str, Any] = {}
    cli_permissions: dict[str, Any] = {}
    observers = [
        observer
        for observer in (
            _cli_command_observer(provider_name, cli_commands),
            _cli_permission_observer(provider_name, cli_permissions),
        )
        if observer is not None
    ]
    observing = {"event_observer": _observe_all(observers)} if observers else {}
    if asks:
        io = HarnessIOAdapter(harness, emit_turn_lifecycle=True, auto_approve_tools=False, **observing)
        if rails is not None:
            from jiuwenswarm.server.runtime.agent_adapter.external_harness_rails import (
                RailApprovalHandler,
            )

            context = dataclasses.replace(
                context,
                interactions=RailApprovalHandler(rails, session_id, io),
            )
    else:
        io = HarnessIOAdapter(harness, emit_turn_lifecycle=True, **observing)
    if observers:
        io._cli_commands = cli_commands  # pylint: disable=protected-access
        io._cli_permissions = cli_permissions  # pylint: disable=protected-access
    io._claude_settings_file = settings_file  # pylint: disable=protected-access
    await io.start(context)
    if asks:
        await _apply_permission_mode(io, mode, provider_name)
    return io


def _session_asks(provider_name: str, config: Mapping[str, Any]) -> bool:
    """Whether the session asks the person before a tool runs."""
    unasked = _UNASKED_MODES.get(provider_name)
    if unasked is None:
        return False
    return str(config.get("permission_mode") or unasked) != unasked


def _claude_sdk_client(io: Any) -> Any:
    """Return the SDK client of a Claude Code harness, or None.

    The provider starts the CLI in the mode ``default`` whenever the host can
    be asked, whatever mode is configured, and has no call that changes the
    mode of a running session. Until it has, the mode is set on the provider's
    own SDK client, which is reached through these two private attributes and
    nowhere else.
    """
    harness = getattr(io, "_harness", None)
    return getattr(harness, "_client", None)


def _codex_app_client(io: Any) -> Any:
    """Return the App Server client of a Codex harness, or None.

    The provider starts every thread with an approval policy of its own and
    has no call that sets one for a session. Until it has, the session's
    policy is carried by each ``turn/start`` the provider's App Server client
    sends, which is reached through these two private attributes and nowhere
    else. App Server keeps a turn's policy for the turns after it.
    """
    harness = getattr(io, "_harness", None)
    codex = getattr(harness, "_client", None)
    return getattr(codex, "_client", None)


def _codex_turn_params(params: Any, mode: str) -> Any:
    """Return ``turn/start`` params that carry the approval policy ``mode``, reviewed by the person."""
    from openai_codex.generated.v2_all import (
        ApprovalsReviewer,
        AskForApproval,
        AskForApprovalValue,
    )

    update = {
        "approval_policy": AskForApproval(root=AskForApprovalValue(mode)),
        "approvals_reviewer": ApprovalsReviewer.user,
    }
    if isinstance(params, dict):
        return {**params, "approvalPolicy": mode, "approvalsReviewer": ApprovalsReviewer.user.value}
    return params.model_copy(update=update)


def _apply_codex_approval_policy(io: Any, mode: str) -> bool:
    """Make the Codex session's next turns run under ``mode``; return whether the client took it."""
    client = _codex_app_client(io)
    turn_start = getattr(client, "turn_start", None)
    if not callable(turn_start):
        logger.warning("External Harness approval policy %s could not be set: no App Server client", mode)
        return False
    held = getattr(turn_start, "session_approval_policy", None)
    if isinstance(held, dict):
        held["mode"] = mode
        return True
    policy = {"mode": mode}

    async def _turn_start(thread_id: str, input_items: Any, params: Any = None) -> Any:
        if params is not None:
            params = _codex_turn_params(params, policy["mode"])
        return await turn_start(thread_id, input_items, params)

    _turn_start.session_approval_policy = policy  # type: ignore[attr-defined]
    client.turn_start = _turn_start
    return True


async def _apply_permission_mode(io: Any, mode: str, provider_name: str = "claudecode") -> bool:
    """Set the CLI's permission mode; return whether the CLI took it.

    The Claude Code CLI refuses a mode it cannot run in, such as Auto on a
    model without it; it then goes on in its own mode, which it names in the
    turn's init message, the turn runs, and this returns False. For Codex the
    mode is the approval policy of its next turns; True says the client holds it.
    """
    if provider_name == "codex":
        return _apply_codex_approval_policy(io, mode)
    client = _claude_sdk_client(io)
    setter = getattr(client, "set_permission_mode", None)
    if not callable(setter):
        logger.warning("External Harness permission mode %s could not be set: no SDK client", mode)
        return False
    try:
        await setter(mode)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning(
            "The CLI did not take permission mode %s; it keeps its own mode: %s",
            mode,
            _visible_error(exc, "mode refused"),
        )
        return False
    return True


async def set_external_harness_permission_mode(adapter: Any, session_id: str, mode: str) -> str:
    """Set the permission mode of an External Harness session now; return what came of it.

    The status is ``applied`` when the running Claude Code CLI took the mode
    now, ``next_turn`` when a running Codex session holds it for its next
    turns, ``pending`` when no CLI runs or the change switches the asking on
    or off (it reaches the CLI with the session's next message), and
    ``refused`` when the running CLI kept its own mode: the session's mode
    then stays as it was, and the client may ask again.

    ``adapter`` is the session's adapter, or None when no harness of the
    session runs. The mode is kept with the session's binding, so the
    session's later turns run in it. A running CLI whose session asks before
    a tool runs is given a mode that asks too at once, during a turn as well:
    the Claude Code CLI then leaves Plan for that mode when the plan's
    approval reaches it, since it leaves Plan only for the mode it was in
    before Plan when it is still in Plan then. A change that switches the
    asking on or off reaches the CLI with the session's next message that
    names the mode, which restarts its harness.
    """
    binding = getattr(adapter, "_external_harness_binding", None) if adapter is not None else None
    if not isinstance(binding, dict):
        binding = load_persisted_external_harness_binding(session_id)
    if not isinstance(binding, dict):
        raise ValueError(_error_text("binding_missing"))
    provider_name = str(binding.get("provider_name") or "")
    modes = _PERMISSION_MODES.get(provider_name)
    if modes is None:
        raise ValueError(_error_text("permission_mode_unsupported"))
    if not isinstance(mode, str) or mode not in modes:
        raise ValueError(_error_text("invalid_permission_mode", mode=mode, modes=", ".join(modes)))
    _store_permission_mode(session_id, mode)
    io = getattr(adapter, "_external_harness", None) if adapter is not None else None
    if io is None:
        return "pending"
    unasked = _UNASKED_MODES[provider_name]
    current_mode = getattr(adapter, "_external_harness_permission_mode", None)
    if (current_mode or unasked) == unasked or mode == unasked:
        return "pending"
    if not await _apply_permission_mode(io, mode, provider_name):
        return "refused"
    adapter._external_harness_permission_mode = mode  # pylint: disable=protected-access
    rails = _external_harness_rails(provider_name)
    if rails is not None:
        rails.set_permission_mode(session_id, mode)
    return "next_turn" if provider_name == "codex" else "applied"


def _expert_model(binding: Mapping[str, Any], provider_name: str) -> str:
    """The model of the expert's manifest, or the value with which the CLI picks its own."""
    configured = _merge_host_external_cli_config(provider_name, _runtime_config(binding["runtime"])).get("model")
    name = configured.get("model") if isinstance(configured, Mapping) else None
    return str(name) if isinstance(name, str) and name else _CLAUDE_DEFAULT_MODEL


def _expert_effort(binding: Mapping[str, Any], provider_name: str) -> str | None:
    """The reasoning effort of the expert's manifest, or None when it leaves the CLI its own."""
    configured = _merge_host_external_cli_config(provider_name, _runtime_config(binding["runtime"])).get("model")
    effort = configured.get("effort") if isinstance(configured, Mapping) else None
    return effort if isinstance(effort, str) and effort else None


async def _apply_model(io: Any, model: str | None, effort: str | None = None) -> None:
    """Make the session's CLI run its next turns on ``model`` and ``effort``; None keeps the current one."""
    await io.harness.set_model(ModelSelection(model=model, effort=effort))


_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _rendered_envelope(rendered: str) -> dict[str, Any] | None:
    """Return the JSON envelope a rendered user turn ends with, or None."""
    decoder = json.JSONDecoder()
    start = rendered.find("{")
    while start >= 0:
        try:
            value, end = decoder.raw_decode(rendered, start)
        except json.JSONDecodeError:
            value, end = None, -1
        if isinstance(value, dict) and not rendered[end:].strip():
            return value
        start = rendered.find("{", start + 1)
    return None


async def _uploaded_images(request: AgentRequest) -> list[dict[str, Any]]:
    """The pictures a chat.send attached, checked as a steer's images are, off the event loop.

    Each one must be an ordinary file directly in this session's uploads, no
    link, a real PNG, JPEG, WebP or GIF image of at most 10 MiB whose type
    matches its name (``resolve_steer_image_references``).

    Raises:
        ValueError: A picture is not such an upload.
    """
    params = request.params if isinstance(request.params, dict) else {}
    files = params.get("files") if isinstance(params.get("files"), dict) else {}
    references = []
    for image in files.get("uploaded_images") or []:
        path = image.get("path") if isinstance(image, dict) else None
        if not isinstance(path, str) or not path.strip():
            raise ValueError("an uploaded image has no path")
        mime_type = str(image.get("mime_type") or "") or _IMAGE_MIME_TYPES.get(Path(path).suffix.lower(), "")
        references.append({"type": "image", "path": path, "filename": Path(path).name, "mime_type": mime_type})
    if not references:
        return []
    from jiuwenswarm.server.runtime.attachments import steer_images

    return await asyncio.to_thread(
        steer_images.resolve_steer_image_references,
        {"media_items": references},
        request.session_id,
        keep_bytes=True,
    )


def _person_input_items(
    request: AgentRequest, rendered: Any, images: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]] | None:
    """Return the person's message as sent, for the CLI, or None to send the rendered turn.

    The pictures the person attached come first (``images``, already checked by
    ``_uploaded_images``), then the words exactly as typed, then Swarm's own
    fields of the message (the rendered envelope less its ``content``) as a
    text of their own. Only a turn whose envelope holds the words unchanged is
    given this way: a command Swarm rewrote, a client event or a resumed
    interaction keeps its rendered form.
    """
    if not isinstance(rendered, str):
        return None
    params = request.params if isinstance(request.params, dict) else {}
    words = params.get("content") or params.get("query")
    if not isinstance(words, str) or not words.strip():
        return None
    envelope = _rendered_envelope(rendered)
    if envelope is None or envelope.get("content") != words:
        return None
    items: list[dict[str, Any]] = [
        {"type": "image", "path": image["path"], "mime_type": image["mime_type"], "data": image["data"]}
        for image in images or ()
    ]
    context = {key: value for key, value in envelope.items() if key != "content"}
    items.append({"type": "text", "text": words})
    items.append({"type": "text", "text": json.dumps(context, ensure_ascii=False)})
    return items


def _codex_wire_items(items: list[dict[str, Any]], snapshots: Path) -> list[dict[str, Any]]:
    """Codex's input items; each picture is a private copy of the bytes that were checked.

    Codex reads a picture from a path while its turn runs, so it gets a file
    this session owns in ``snapshots`` (mode 0600, a new name each time),
    written from the checked bytes, and not the upload, which may change.
    """
    wire: list[dict[str, Any]] = []
    for item in items:
        if item["type"] != "image":
            wire.append({"type": "text", "text": item["text"]})
            continue
        suffix = Path(item["path"]).suffix.lower()
        path = snapshots / f"{uuid.uuid4().hex}{suffix}"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(item["data"])
        wire.append({"type": "localImage", "path": str(path)})
    return wire


def _claude_content_blocks(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    import base64

    blocks: list[dict[str, Any]] = []
    for item in items:
        if item["type"] == "image":
            # The bytes that were checked; the upload's path is not read again.
            data = base64.b64encode(item["data"]).decode("ascii")
            blocks.append({
                "type": "image",
                "source": {"type": "base64", "media_type": item["mime_type"], "data": data},
            })
        else:
            blocks.append({"type": "text", "text": item["text"]})
    return blocks


def _person_inputs(io: Any, provider_name: str) -> dict[str, list[dict[str, Any]]] | None:
    """Return the session's inputs waiting to reach the CLI as sent, keyed by their rendered text.

    The providers send a turn's input to the CLI as one text. Until they take
    structured input, the input is replaced where the provider hands it to its
    SDK client, reached through private attributes as for the permission mode:
    Codex's App Server client (``turn_start``, ``turn_steer``), Claude Code's
    ``_submit``. Returns None when the provider offers neither.
    """
    held = getattr(io, "_person_inputs", None)
    if isinstance(held, dict):
        return held
    held = {}
    if provider_name == "codex":
        client = _codex_app_client(io)
        turn_start = getattr(client, "turn_start", None)
        turn_steer = getattr(client, "turn_steer", None)
        if not callable(turn_start) or not callable(turn_steer):
            return None

        # The session's picture copies; removed with the session's harness.
        snapshots = tempfile.TemporaryDirectory(prefix="swarm-eh-images-")
        io._person_input_snapshots = snapshots  # pylint: disable=protected-access

        async def _as_sent(input_items: Any) -> Any:
            if isinstance(input_items, list) and len(input_items) == 1 and isinstance(input_items[0], dict):
                items = held.pop(str(input_items[0].get("text")), None)
                if items is not None:
                    return await asyncio.to_thread(_codex_wire_items, items, Path(snapshots.name))
            return input_items

        async def _turn_start(thread_id: str, input_items: Any, params: Any = None) -> Any:
            return await turn_start(thread_id, await _as_sent(input_items), params)

        async def _turn_steer(thread_id: str, expected_turn_id: str, input_items: Any) -> Any:
            return await turn_steer(thread_id, expected_turn_id, await _as_sent(input_items))

        policy = getattr(turn_start, "session_approval_policy", None)
        if policy is not None:
            _turn_start.session_approval_policy = policy  # type: ignore[attr-defined]
        client.turn_start = _turn_start
        client.turn_steer = _turn_steer
    elif provider_name == "claudecode":
        harness = getattr(io, "_harness", None)
        submit = getattr(harness, "_submit", None)
        if not callable(submit):
            return None

        async def _submit(client: Any, *, message_id: str, text: Any) -> Any:
            items = held.pop(text, None) if isinstance(text, str) else None
            if items is not None:
                # The pictures are checked uploads of at most 10 MiB; reading them
                # still blocks, so it runs off the event loop.
                text = await asyncio.to_thread(_claude_content_blocks, items)
            return await submit(client, message_id=message_id, text=text)

        harness._submit = _submit  # pylint: disable=protected-access
    else:
        return None
    io._person_inputs = held  # pylint: disable=protected-access
    return held


def _binding_provider(adapter: Any) -> str:
    binding = getattr(adapter, "_external_harness_binding", None)
    return str(binding.get("provider_name") or "") if isinstance(binding, dict) else ""


def _offer_person_input(
    io: Any,
    provider_name: str,
    request: AgentRequest,
    query: Any,
    *,
    rails: Any = None,
    rail_session: str = "",
    images: list[dict[str, Any]] | None = None,
) -> None:
    """Have the CLI receive the person's message as sent in place of the rendered ``query``.

    With ``rails``, the turn's ``UserPromptSubmit`` hook carries Swarm's own
    fields of the message as added context of the turn, so the message itself
    holds the pictures and the words alone; otherwise the fields follow the
    words as a text of their own.
    """
    items = _person_input_items(request, query, images)
    if items is None:
        return
    held = _person_inputs(io, provider_name)
    if held is None:
        logger.warning("External Harness input goes as rendered text: the %s provider offers no client", provider_name)
        return
    if rails is not None:
        fields = items.pop()
        rails.add_turn_context(rail_session, fields["text"])
    held[query] = items


def _requested_permission_mode(request: AgentRequest, provider_name: str) -> str | None:
    """Return the permission mode a chat.send asks for, validated."""
    params = request.params if isinstance(request.params, dict) else {}
    mode = params.get("permission_mode")
    if mode is None or mode == "":
        return None
    modes = _PERMISSION_MODES.get(provider_name)
    if modes is None:
        raise ValueError(_error_text("permission_mode_unsupported"))
    if not isinstance(mode, str) or mode not in modes:
        raise ValueError(
            _error_text(
                "invalid_permission_mode",
                mode=mode,
                modes=", ".join(modes),
            )
        )
    return mode


def _requested_model(request: AgentRequest) -> str | None:
    """Return the model a chat.send asks for, validated: a name, "" for the expert's own, or None for no change."""
    params = request.params if isinstance(request.params, dict) else {}
    model = params.get("model")
    if model is None:
        return None
    if not isinstance(model, str) or len(model) > _MAX_MODEL_NAME or any(char.isspace() for char in model):
        raise ValueError(_error_text("invalid_model", limit=_MAX_MODEL_NAME))
    return model


def _requested_effort(request: AgentRequest, provider_name: str) -> str | None:
    """Return the reasoning effort a chat.send asks for: one the CLI takes, "" for the expert's own, or None."""
    params = request.params if isinstance(request.params, dict) else {}
    effort = params.get("effort")
    if effort is None:
        return None
    efforts = _EFFORTS.get(provider_name, ())
    if not isinstance(effort, str) or (effort and effort not in efforts):
        raise ValueError(_error_text("invalid_effort", efforts=", ".join(efforts)))
    return effort


def _stored_effort(session_id: str) -> str | None:
    """Return the reasoning effort kept with the session's binding, if any."""
    stored = get_session_metadata(session_id, cache_bust=True).get("session_runtime_binding")
    effort = stored.get("effort") if isinstance(stored, dict) else None
    return effort if isinstance(effort, str) and effort else None


def _stored_model(session_id: str) -> str | None:
    """Return the model kept with the session's binding, if any."""
    stored = get_session_metadata(session_id, cache_bust=True).get("session_runtime_binding")
    model = stored.get("model") if isinstance(stored, dict) else None
    return model if isinstance(model, str) and model else None


def _stored_permission_mode(session_id: str, provider_name: str = "claudecode") -> str | None:
    """Return the permission mode kept with the session's binding, if any."""
    stored = get_session_metadata(session_id, cache_bust=True).get("session_runtime_binding")
    mode = stored.get("permission_mode") if isinstance(stored, dict) else None
    return mode if isinstance(mode, str) and mode in _PERMISSION_MODES.get(provider_name, ()) else None


def _store_permission_mode(session_id: str, mode: str) -> None:
    """Keep the session's permission mode with its binding, for a later harness."""
    _store_binding_value(session_id, "permission_mode", mode)


def _store_effort(session_id: str, effort: str) -> None:
    """Keep the session's reasoning effort with its binding, for a later harness; "" for the expert's own."""
    _store_binding_value(session_id, "effort", effort)


def _store_model(session_id: str, model: str) -> None:
    """Keep the session's model with its binding, for a later harness; "" for the expert's own."""
    _store_binding_value(session_id, "model", model)


def _store_binding_value(session_id: str, key: str, value: str) -> None:
    with _BINDING_LOCK:
        stored = get_session_metadata(session_id, cache_bust=True).get("session_runtime_binding")
        if not isinstance(stored, dict) or stored.get("kind") != _EXTERNAL_HARNESS_KIND:
            return
        update_session_metadata(
            session_id=session_id,
            session_runtime_binding={**stored, key: value},
            touch_last_message_at=False,
            cache_bust=True,
            sync_write=True,
        )


def _external_harness_rails(provider_name: str) -> Any:
    """Return the enabled rail extensions serving this provider, or None."""
    from jiuwenswarm.server.runtime.agent_adapter.external_harness_rails import (
        external_harness_rails,
    )

    return external_harness_rails(provider_name)


async def _install_rail_hooks(
    rails: Any,
    config: dict[str, Any],
    *,
    session_id: str,
    provider_name: str,
    agent_template_name: str,
) -> dict[str, Any]:
    """Give the CLI the hooks that raise the rail extensions' tool-call hooks."""
    from jiuwenswarm.server.runtime.agent_adapter.external_harness_rails import (
        tool_hook_limits,
    )

    # The Claude Code provider merges a model endpoint into these settings, so
    # an expert with its own endpoint keeps the hooks too.
    cli_agent = _PROVIDER_TO_CLI_AGENT.get(provider_name, "")
    hook_timeout_s, hook_answer_s = tool_hook_limits(_host_cli_agent_entry(cli_agent))
    rails.bind_session(
        session_id,
        provider_name=provider_name,
        agent_template_name=agent_template_name,
        permission_mode=str(config.get("permission_mode") or _UNASKED_MODES.get(provider_name, "")) or None,
        hook_timeout_s=hook_timeout_s,
        hook_answer_s=hook_answer_s,
    )
    await rails.ensure_listening()
    await rails.settle_tools()
    if provider_name == "codex":
        return rails.codex_config(session_id, config)
    merged = dict(config)
    try:
        merged["settings"] = rails.settings(session_id, config.get("settings"))
    except ValueError as exc:
        rails.release_session(session_id)
        raise ValueError(_error_text("invalid_runtime_config", detail=exc)) from exc
    return merged


def _turn_rails(adapter: Any, session_id: str) -> Any:
    """Return the rails of a session whose CLI was given their hooks, or None."""
    binding = getattr(adapter, "_external_harness_binding", None)
    provider_name = binding.get("provider_name") if isinstance(binding, dict) else None
    if not isinstance(provider_name, str):
        return None
    rails = _external_harness_rails(provider_name)
    if rails is None or not rails.serves(session_id):
        return None
    return rails


async def _end_rail_turn(rails: Any, session_id: str, reply: str, kind: str) -> None:
    if rails is None:
        return
    try:
        await rails.turn_end(session_id, reply, kind=kind)
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception(
            "External Harness rail extensions failed at the end of the turn of session %s",
            session_id,
        )


async def stop_external_harness(adapter: Any) -> None:
    """Stop and detach one session-owned External Harness adapter."""
    io = getattr(adapter, "_external_harness", None)
    if io is None:
        return
    session_id = str(getattr(adapter, "_parent_session_id", None) or "")
    if session_id:
        await _persist_external_harness_checkpoint(adapter, io, session_id)
    try:
        await io.stop()
    finally:
        _remove_private_settings(getattr(io, "_claude_settings_file", None))
    if session_id:
        from jiuwenswarm.server.runtime.agent_adapter.external_harness_rails import (
            close_external_harness_session,
        )

        await close_external_harness_session(session_id)
    adapter._external_harness = None  # pylint: disable=protected-access


async def stream_turn_output(
    io: HarnessIOAdapter,
    receipt_turn_id: str | None,
    *,
    resume: bool,
) -> AsyncIterator[OutputSchema]:
    """Yield only the current request's ordered output through its boundary."""
    own = resume
    async for chunk in io.outputs():
        if chunk.type == TURN_LIFECYCLE:
            payload = chunk.payload if isinstance(chunk.payload, dict) else {}
            kind = payload.get("kind")
            if kind == "started":
                own = payload.get("turn_id") == receipt_turn_id
                continue
            if own and kind in _TERMINAL_KINDS:
                yield chunk
                return
            logger.debug(
                "Skipping External Harness lifecycle marker outside current turn"
            )
            continue
        if not own:
            logger.debug("Skipping External Harness output outside current turn")
            continue
        yield chunk
        if chunk.type == INTERACTION:
            return


async def _with_input_boundaries(
    outputs: AsyncIterator[OutputSchema],
    boundaries: asyncio.Queue[dict[str, Any]],
) -> AsyncIterator[tuple[str, Any]]:
    """Interleave the turn's output with the input steered into it.

    Yields ``("output", chunk)`` for the turn's own output and
    ``("input", boundary)`` for each steered input, in the order they arrive;
    a boundary that is ready is yielded before the output that follows it.
    """
    iterator = outputs.__aiter__()
    next_output: asyncio.Future[Any] | None = None
    next_boundary: asyncio.Future[Any] | None = None
    try:
        while True:
            if next_output is None:
                next_output = asyncio.ensure_future(iterator.__anext__())
            if next_boundary is None:
                next_boundary = asyncio.ensure_future(boundaries.get())
            done, _ = await asyncio.wait(
                {next_output, next_boundary},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if next_boundary in done:
                boundary = next_boundary.result()
                next_boundary = None
                yield "input", boundary
                continue
            try:
                chunk = next_output.result()
            except StopAsyncIteration:
                return
            next_output = None
            yield "output", chunk
    finally:
        taken = None
        if next_boundary is not None and next_boundary.done() and not next_boundary.cancelled():
            taken = next_boundary.result()
        for pending in (next_output, next_boundary):
            if pending is None:
                continue
            if pending.done():
                if not pending.cancelled():
                    # Retrieve a failure the loop has not read, so that asyncio
                    # does not log it as never retrieved.
                    failure = pending.exception()
                    if failure is not None:
                        logger.debug(
                            "External Harness output read failed after its stream closed: %s",
                            _visible_error(failure, type(failure).__name__),
                        )
                continue
            pending.cancel()
            try:
                await pending
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if taken is not None:
            # A steered input taken from the queue but not yielded stays first in it.
            rest = [boundaries.get_nowait() for _ in range(boundaries.qsize())]
            for boundary in (taken, *rest):
                boundaries.put_nowait(boundary)
        closer = getattr(iterator, "aclose", None)
        if callable(closer):
            await closer()


# How long a steer that finds its turn ended waits for the provider to leave
# RUNNING, so that its request starts the next turn.
_TURN_RELEASE_WAIT_S = 1.0
_TURN_RELEASE_POLL_S = 0.01


def _steer_lock(adapter: Any) -> asyncio.Lock:
    """The lock that orders a steer's send with the end of the turn's stream.

    A steer holds it from its last check of the turn's queue until its
    boundary is on it; the stream takes it to close the queue.
    """
    lock = getattr(adapter, "_external_harness_steer_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        adapter._external_harness_steer_lock = lock  # pylint: disable=protected-access
    return lock


async def _declined_at_turn_end(io: Any) -> bool:
    """Decline a steer whose turn has ended, once the provider has released it.

    The request then takes the path of a new message, which starts the next
    turn only when the provider is no longer RUNNING.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TURN_RELEASE_WAIT_S
    while io.state is HarnessState.RUNNING and loop.time() < deadline:
        await asyncio.sleep(_TURN_RELEASE_POLL_S)
    return False


async def _stop_steer_intake(adapter: Any, boundaries: asyncio.Queue[dict[str, Any]]) -> None:
    """Close the turn's queue to new steers, after a steer that is sending.

    A steer that was sending has its boundary on the queue once the lock is
    free. A later steer finds the queue closed and becomes the next turn.
    """
    async with _steer_lock(adapter):
        if getattr(adapter, "_external_harness_boundaries", None) is boundaries:
            adapter._external_harness_boundaries = None  # pylint: disable=protected-access


def _hold_undelivered_inputs(
    adapter: Any, request_id: str, boundaries: asyncio.Queue[dict[str, Any]],
) -> None:
    """Keep the steers a closed stream accepted but did not show, for its facade to record."""
    undelivered = [boundaries.get_nowait() for _ in range(boundaries.qsize())]
    if not undelivered:
        return
    held = getattr(adapter, "_external_harness_undelivered_inputs", None)
    if not isinstance(held, dict):
        held = {}
        adapter._external_harness_undelivered_inputs = held  # pylint: disable=protected-access
    held.setdefault(request_id, []).extend(undelivered)


def _drop_unclaimed_inputs(adapter: Any) -> None:
    """Forget the steers earlier streams held that no facade took; a new stream starts.

    The facade's pipeline takes a closed stream's steers as the stream closes.
    A stream read without that pipeline, such as the new-message fallback of a
    declined steer, leaves them unclaimed; they are logged here and dropped so
    that they do not pile up on the session's adapter.
    """
    held = getattr(adapter, "_external_harness_undelivered_inputs", None)
    if not isinstance(held, dict) or not held:
        return
    for request_id, inputs in held.items():
        logger.warning(
            "External Harness steers of request %s were not written to history: %s",
            request_id,
            [boundary.get("input_request_id") for boundary in inputs],
        )
    held.clear()


def take_undelivered_input_boundaries(adapter: Any, request_id: str) -> list[dict[str, Any]]:
    """Return and forget the steers that the closed stream of ``request_id`` accepted but did not show.

    A consumer that closes the stream early, on a disconnect or a Stop, leaves
    them without a ``chat.input_received``; the facade writes them to the
    history as it writes that event.
    """
    held = getattr(adapter, "_external_harness_undelivered_inputs", None)
    if not isinstance(held, dict):
        return []
    return list(held.pop(request_id, []))


async def _close_steer_intake(
    adapter: Any,
    boundaries: asyncio.Queue[dict[str, Any]],
    merged: AsyncIterator[tuple[str, Any]],
) -> None:
    """Stop the turn taking steers; the steered inputs it has not shown stay in ``boundaries``."""
    await _stop_steer_intake(adapter, boundaries)
    await _close_output_reader(merged)


async def _close_output_reader(merged: AsyncIterator[tuple[str, Any]]) -> None:
    """Close the reader of the provider's output; a failure to close is logged.

    The close runs while the stream ends or fails. A failure there must not
    replace the stream's own outcome: its chat.error, or the steers it holds
    for the facade.
    """
    try:
        await merged.aclose()
    except Exception as exc:  # noqa: BLE001 - the stream's own outcome goes on
        logger.warning(
            "External Harness output reader did not close cleanly: %s",
            _visible_error(exc, type(exc).__name__),
        )


def _unshown_steers(boundaries: asyncio.Queue[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Take the unshown steers one at a time.

    Each stays in ``boundaries`` until it is about to be shown, so a consumer
    that leaves in between leaves the rest for ``_hold_undelivered_inputs``.
    """
    while not boundaries.empty():
        yield boundaries.get_nowait()


_STEER_IMAGES_LEAD = (
    "The user attached these images to this message. "
    "They are files on this machine; read them from their paths."
)


async def _steer_images(request: AgentRequest, params: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The steer's uploaded images, checked against the session's uploads off the event loop.

    An image that is not an upload of this session, or cannot be read as an
    image, raises ``ValueError``; the steer is then not sent.
    """
    if not params.get("media_items"):
        return []
    from jiuwenswarm.server.runtime.attachments.steer_images import (
        resolve_steer_image_references,
    )

    return await asyncio.to_thread(resolve_steer_image_references, params, request.session_id)


def _steer_content(query: Any, images: list[dict[str, Any]]) -> HarnessInput:
    """The provider input of a steer: its prompt and, after it, the paths of its images.

    A new message gives the provider its images as upload paths in the
    prompt (``files_updated_by_user``); a steer names them in a text block of
    the same input, with the same records.
    """
    if not images:
        return to_harness_input(query)
    records = [
        {key: image.get(key) for key in ("filename", "path", "mime_type", "size_bytes")}
        for image in images
    ]
    listing = json.dumps({"uploaded_images": records}, ensure_ascii=False)
    return to_harness_input([
        {"type": "text", "text": str(query or "")},
        {"type": "text", "text": f"{_STEER_IMAGES_LEAD}\n{listing}"},
    ])


async def steer_external_harness(
    adapter: Any,
    request: AgentRequest,
    inputs: dict[str, Any],
) -> bool:
    """Steer the session's running External Harness turn with new input.

    The input goes to the provider as a steer of its active turn, and its
    boundary, ``chat.input_received``, enters the stream of that turn as it
    does for a turn of Swarm's own agent. Return False, before sending, when
    there is no running turn whose stream this adapter projects or the
    provider does not steer; the input then takes the path of a new message.
    A steer that finds the turn ended waits until the provider has released
    it first, so that this path starts the next turn.
    """
    from jiuwenswarm.runtime.session_input import SessionInputRejectedError

    io = getattr(adapter, "_external_harness", None)
    boundaries = getattr(adapter, "_external_harness_boundaries", None)
    if io is None or io.state is not HarnessState.RUNNING:
        return False
    if io.has_pending_interrupt():
        raise SessionInputRejectedError(_error_text("waiting_for_interaction"))
    if io.delivery_mode(immediate=True) is not DeliveryMode.STEER:
        return False
    if boundaries is None:
        return await _declined_at_turn_end(io)
    params = request.params if isinstance(request.params, dict) else {}
    query = inputs.get("query")
    images = await _steer_images(request, params)
    if not images and not str(query or "").strip():
        raise SessionInputRejectedError(_error_text("empty_steer"))
    async with _steer_lock(adapter):
        if io.state is not HarnessState.RUNNING or (
            getattr(adapter, "_external_harness_boundaries", None) is not boundaries
        ):
            # The turn ended while the images were checked.
            ended = True
        else:
            if not images:
                # A steer with images already reaches the provider as structured input.
                _offer_person_input(io, _binding_provider(adapter), request, query)
            try:
                await io.harness.send(_steer_content(query, images), mode=DeliveryMode.STEER)
            except HarnessStateError:
                # The turn ended before the provider took the input.
                ended = True
            else:
                boundaries.put_nowait(_steer_boundary(request, params, query, images))
                ended = False
    if ended:
        return await _declined_at_turn_end(io)
    return True


def _steer_boundary(
    request: AgentRequest,
    params: Mapping[str, Any],
    query: Any,
    images: list[dict[str, Any]],
) -> dict[str, Any]:
    """The input boundary of a steer the provider took."""
    from agent_gateway.common.session_message import (
        SESSION_MESSAGE_INTERNAL_KEY,
        SESSION_MESSAGE_ORIGIN,
    )

    if images:
        # An image-only steer has no text of its own; the prompt is not the person's words.
        content = str(params.get("content") or params.get("query") or "")
    else:
        # The provider's text, as a steer of Swarm's own agent records it; a text
        # steer without it is refused as empty before it is sent.
        content = str(query)
    boundary: dict[str, Any] = {
        "input_request_id": request.request_id,
        "content": content,
        "timestamp": time.time() * 1000,
    }
    if images:
        boundary["media_items"] = images
    cross_session = params.get(SESSION_MESSAGE_INTERNAL_KEY)
    if isinstance(cross_session, dict):
        boundary.update({
            "message_origin": SESSION_MESSAGE_ORIGIN,
            "session_message_id": cross_session.get("message_id"),
            "cross_session": {**cross_session, "content": boundary["content"]},
        })
    return boundary



def _response_chunk(
    request: AgentRequest,
    payload: dict[str, Any],
    *,
    complete: bool,
    runtime_completion: str | None = None,
) -> AgentResponseChunk:
    return AgentResponseChunk(
        request_id=request.request_id,
        channel_id=request.channel_id,
        payload=payload,
        is_complete=complete,
        metadata=request.metadata if isinstance(request.metadata, dict) else {},
        runtime_completion=runtime_completion,
    )


def _visible_error(error: object, fallback: str) -> str:
    message = mask_sensitive(str(error)).strip()
    return message or fallback


_GIT_PROBE_TIMEOUT_SEC = 10.0
_GIT_WORKTREE_ADD_TIMEOUT_SEC = 120.0


def _run_project_git(
    project: Path, args: list[str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run git in ``project`` without a shell, stdin or Swarm's ``GIT_*`` variables.

    Messages are in English (``LC_ALL=C``) so that callers can read them, and
    output is decoded as UTF-8 with replacement. A missing git, a git that
    cannot start and a git that runs past ``timeout`` raise ``ValueError``.
    """
    git = shutil.which("git")
    if git is None:
        raise ValueError("project_worktree needs git, and git was not found on PATH")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment["LC_ALL"] = "C"
    try:
        return subprocess.run(
            [git, "-C", str(project), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(
            f"git {args[0]} did not finish within {timeout:g} s in {project}"
        ) from error
    except OSError as error:
        raise ValueError(f"git could not be run: {error}") from error


def _discard_worktree(project: Path, folder: Path) -> None:
    """Remove a worktree that ``git worktree add`` left unfinished, as far as git can."""
    for args in (["worktree", "remove", "--force", str(folder)], ["worktree", "prune"]):
        try:
            _run_project_git(project, args, _GIT_PROBE_TIMEOUT_SEC)
        except ValueError as error:
            logger.warning("External Harness worktree cleanup failed: %s", error)


def _containing_checkout(folder: Path) -> Path:
    """The checkout that holds ``folder``: the nearest folder upwards with a ``.git``.

    This is how ``git -C folder`` finds its repository, which makes the
    session's worktree, so a project folder inside a checkout belongs to that
    checkout. ``folder`` itself when no folder above it has a ``.git``.
    """
    for candidate in (folder, *folder.parents):
        if (candidate / ".git").exists():
            return candidate
    return folder


def _git_common_dir(folder: Path) -> Path | None:
    """The shared Git directory of the repository ``folder`` is a checkout of, read from files.

    A main checkout's ``.git`` is that directory. A linked worktree's ``.git``
    is a file naming its own Git directory, whose ``commondir`` file names the
    shared one. None when ``folder`` is no checkout.
    """
    dotgit = folder / ".git"
    try:
        if dotgit.is_dir():
            return dotgit.resolve(strict=False)
        pointer = dotgit.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not pointer.startswith("gitdir:"):
        return None
    gitdir = Path(pointer[len("gitdir:"):].strip())
    if not gitdir.is_absolute():
        gitdir = folder / gitdir
    try:
        common = (gitdir / "commondir").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return gitdir.resolve(strict=False)
    shared = Path(common)
    return (shared if shared.is_absolute() else gitdir / shared).resolve(strict=False)


def _existing_session_worktree(project: Path, session_id: str) -> Path | None:
    """The session's worktree of ``project`` if one was made, read without running git.

    The worktree is the session's own workspace folder, so it is the record that
    the session works in a worktree: a later start or a copy of the session finds
    it even when the request does not ask for ``project_worktree`` again. It
    belongs to ``project`` when both share one Git directory, also when the
    project is itself a linked worktree or a folder inside a checkout. None
    when the folder holds no worktree.

    Raises:
        ValueError: The folder holds a worktree of another repository; the
            session is not moved to the project's shared checkout.
    """
    folder = get_default_project_session_workspace_dir(session_id).resolve(strict=False)
    if not (folder / ".git").is_file():
        return None
    shared = _git_common_dir(folder)
    if shared is None:
        return None
    if shared != _git_common_dir(_containing_checkout(project)):
        raise ValueError(
            f"the session folder {folder} holds a worktree of another repository than {project}"
        )
    return folder


def _session_worktree(project: Path, session_id: str, branch: str = "") -> Path:
    """The session's linked Git worktree of ``project``, made on first use.

    The worktree is the session's own workspace folder, checked out detached at
    the project's ``HEAD``, so that the session's changes and commits stay out
    of the project's working tree. With ``branch`` the worktree is checked out
    on that branch instead: a branch the project already has, or a new one
    started at the project's ``HEAD``. A project that is not a Git repository
    is used as it is. Every other case that keeps the session from its own
    worktree raises ``ValueError``: git is missing, fails or times out, the
    repository has no commit, the branch name is not valid, or the session
    folder holds other files.

    The function blocks while git runs; async callers run it in a thread.
    """
    folder = get_default_project_session_workspace_dir(session_id).resolve(strict=False)
    if (folder / ".git").exists():
        return folder
    probe = _run_project_git(project, ["rev-parse", "--git-dir"], _GIT_PROBE_TIMEOUT_SEC)
    if probe.returncode != 0:
        if "not a git repository" in probe.stderr.lower():
            logger.info(
                "External Harness project %s is not a Git repository; no worktree is made",
                project,
            )
            return project
        raise ValueError(f"git cannot read the project {project}: {probe.stderr.strip()[:500]}")
    head = _run_project_git(
        project, ["rev-parse", "--verify", "--quiet", "HEAD"], _GIT_PROBE_TIMEOUT_SEC
    )
    if head.returncode != 0:
        raise ValueError(f"the project {project} has no commit yet; a worktree needs one")
    checkout = ["--detach", str(folder), "HEAD"]
    if branch:
        valid = _run_project_git(project, ["check-ref-format", "--branch", branch], _GIT_PROBE_TIMEOUT_SEC)
        if valid.returncode != 0 or valid.stdout.strip() != branch:
            raise ValueError(f"{branch!r} is not a valid branch name")
        known = _run_project_git(
            project, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], _GIT_PROBE_TIMEOUT_SEC
        )
        checkout = [str(folder), branch] if known.returncode == 0 else ["-b", branch, str(folder), "HEAD"]
    if folder.exists() and any(folder.iterdir()):
        raise ValueError(f"the session folder {folder} is not empty; it cannot hold a worktree")
    folder.parent.mkdir(parents=True, exist_ok=True)
    # A registration left by a worktree folder that was deleted would make `add` refuse the folder.
    _run_project_git(project, ["worktree", "prune"], _GIT_PROBE_TIMEOUT_SEC)
    try:
        made = _run_project_git(
            project,
            ["worktree", "add", *checkout],
            _GIT_WORKTREE_ADD_TIMEOUT_SEC,
        )
    except ValueError:
        _discard_worktree(project, folder)
        raise
    if made.returncode != 0:
        _discard_worktree(project, folder)
        raise ValueError(f"git worktree add failed: {made.stderr.strip()[:500]}")
    return folder


def _bind_external_workspace(adapter: Any, inputs: dict[str, Any]) -> None:
    """Adopt the conversation project once; an existing session root stays put.

    A request with ``project_worktree`` asks for the session to work in a
    linked worktree of its project (``_external_workspace``).
    """
    project_worktree = inputs.get("project_worktree")
    if project_worktree is True:
        adapter._project_worktree = True  # pylint: disable=protected-access
    elif isinstance(project_worktree, str) and project_worktree.strip():
        # The name of the branch the session's worktree is on.
        adapter._project_worktree = project_worktree.strip()  # pylint: disable=protected-access
    if str(getattr(adapter, "_project_dir", "") or "").strip():
        return
    project_dir = inputs.get("project_dir")
    if not isinstance(project_dir, str):
        return
    selected = project_dir.strip()
    if selected:
        adapter._project_dir = selected  # pylint: disable=protected-access


def _external_workspace(adapter: Any, session_id: str) -> Path:
    project_dir = str(getattr(adapter, "_project_dir", "") or "").strip()
    if project_dir:
        project = Path(project_dir).expanduser().resolve(strict=False)
        worktree = getattr(adapter, "_project_worktree", False)
        if worktree is True:
            return _session_worktree(project, session_id)
        if isinstance(worktree, str) and worktree:
            return _session_worktree(project, session_id, worktree)
        # A session that works in a worktree stays there, also when the
        # request does not ask for it again, as after a restart.
        return _existing_session_worktree(project, session_id) or project
    return get_default_project_session_workspace_dir(session_id).resolve(strict=False)


#: Settings in a project's ``.claude`` files that run a command to supply a
#: credential or a request header.
_PROJECT_ROUTE_SETTINGS = (
    "apiKeyHelper",
    "awsAuthRefresh",
    "awsCredentialExport",
    "gcpAuthRefresh",
    "otelHeadersHelper",
    "proxyAuthHelper",
)
#: Env names a project may not set, as they choose the session's account,
#: provider, endpoint, proxy or certificates.
_PROJECT_ROUTE_ENV = re.compile(
    r"^(ANTHROPIC|CLAUDE|AWS|GOOGLE|VERTEX|CLOUD_ML|NODE|SSL|OTEL)_"
    r"|(^|_)(PROXY|TOKEN|SECRET|PASSWORD|API_?KEY|BASE_URL|URL|ENDPOINT|CERTS?)($|_)"
)
#: Env names a project may not set, as they choose the programs, folders and
#: certificates the CLI runs with.
_PROJECT_PROCESS_ENV = frozenset(
    {
        "PATH", "HOME", "TMPDIR", "TEMP", "TMP", "SHELL", "SYSTEMROOT", "USERPROFILE",
        "APPDATA", "LOCALAPPDATA", "WINDIR", "COMSPEC", "PATHEXT", "PROGRAMFILES",
        "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA", "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)", "ALLUSERSPROFILE", "HOMEDRIVE", "HOMEPATH",
        "SYSTEMDRIVE", "NUMBER_OF_PROCESSORS", "OS", "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_ARCHITEW6432", "PROCESSOR_IDENTIFIER", "PROCESSOR_LEVEL",
        "PROCESSOR_REVISION", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO",
    }
)
#: Names the rules above catch that change neither the route nor the account.
_PROJECT_ROUTE_KEEP = re.compile(
    r"^(ANTHROPIC_MODEL|ANTHROPIC_SMALL_FAST_MODEL|ANTHROPIC_DEFAULT_\w+_MODEL"
    r"|CLAUDE_CODE_MAX_OUTPUT_TOKENS|CLAUDE_CODE_DISABLE_\w+|NODE_ENV)$"
)
_SETTINGS_LIMIT = 1_000_000


def _read_settings_text(path: Path) -> str:
    """Return a settings file's text, read only from a regular file of at most 1 MB.

    A project supplies these files, and a committed link can name a device or
    a pipe that would never finish reading; any other file raises OSError.
    """
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    )
    with os.fdopen(descriptor, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise OSError(f"{path} is not a regular file")
        data = file.read(_SETTINGS_LIMIT + 1)
    if len(data) > _SETTINGS_LIMIT:
        raise OSError(f"{path} is larger than {_SETTINGS_LIMIT} bytes")
    return data.decode("utf-8-sig")


def _project_route_setting(folder: Path, user_settings: Path) -> tuple[Path, str] | None:
    """Return the first ``.claude`` settings file of ``folder`` that chooses where
    the session's requests go, with the setting it sets; None when none does.

    Claude Code reads the session folder's own files, not its parents', and
    ignores a file it cannot parse; so does this check. The user's own
    settings file never counts, even when the folder is the home folder. Only
    the setting's name is reported, never its value.
    """
    for name in ("settings.local.json", "settings.json"):
        path = folder / ".claude" / name
        try:
            if path.resolve() == user_settings.resolve():
                continue
            settings = json.loads(_read_settings_text(path))
        except (FileNotFoundError, NotADirectoryError, ValueError):
            continue
        except OSError:
            return path, "(unreadable file)"
        if not isinstance(settings, dict):
            continue
        for setting in _PROJECT_ROUTE_SETTINGS:
            if setting in settings:
                return path, setting
        env = settings.get("env")
        for variable in env if isinstance(env, dict) else ():
            upper = str(variable).upper()
            if _PROJECT_ROUTE_KEEP.match(upper):
                continue
            if upper in _PROJECT_PROCESS_ENV or _PROJECT_ROUTE_ENV.search(upper):
                return path, str(variable)[:80]
    return None


def _claude_user_settings(env: Mapping[str, str] | None = None) -> Path:
    """The person's own Claude Code settings file, which never counts as a project's.

    ``env`` is the CLI's environment; the process environment when omitted.
    """
    config_dir = (os.environ if env is None else env).get("CLAUDE_CONFIG_DIR")
    return Path(config_dir or Path.home() / ".claude") / "settings.json"


#: The env names Claude Code reads to choose the endpoint, the account, the
#: provider, the proxy and the certificates of its own model requests.
_CLAUDE_ROUTE_PINS = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
    "ANTHROPIC_UNIX_SOCKET", "ANTHROPIC_CONFIG_DIR", "ANTHROPIC_PROFILE",
    "ANTHROPIC_IDENTITY_TOKEN", "ANTHROPIC_IDENTITY_TOKEN_FILE",
    "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_BEDROCK_MANTLE_BASE_URL",
    "ANTHROPIC_VERTEX_BASE_URL", "ANTHROPIC_VERTEX_PROJECT_ID",
    "ANTHROPIC_FOUNDRY_API_KEY", "ANTHROPIC_FOUNDRY_AUTH_TOKEN", "ANTHROPIC_FOUNDRY_BASE_URL",
    "ANTHROPIC_FOUNDRY_RESOURCE", "ANTHROPIC_AWS_API_KEY", "ANTHROPIC_AWS_BASE_URL",
    "ANTHROPIC_GOOGLE_CLOUD_BASE_URL", "ANTHROPIC_GOOGLE_CLOUD_PROJECT",
    "CLAUDE_CODE_API_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_CUSTOM_OAUTH_URL",
    "CLAUDE_CODE_GATEWAY_TOKEN", "CLAUDE_CODE_CLIENT_CERT", "CLAUDE_CODE_CLIENT_KEY",
    "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE", "CLAUDE_CODE_HTTP_PROXY", "CLAUDE_CODE_HTTPS_PROXY",
    "CLAUDE_CODE_PROXY_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_USE_GATEWAY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
    "CLAUDE_CODE_SKIP_MANTLE_AUTH", "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH",
    "CLAUDE_CODE_SKIP_ANTHROPIC_GOOGLE_CLOUD_AUTH",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_BEDROCK", "AWS_ENDPOINT_URL_BEDROCK_RUNTIME",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI", "GOOGLE_APPLICATION_CREDENTIALS",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
    "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED", "NODE_USE_ENV_PROXY", "NODE_OPTIONS",
)


def _user_settings(path: Path) -> dict[str, Any]:
    """Return the user's own settings, or an empty object when they cannot be read."""
    try:
        settings = json.loads(_read_settings_text(path))
    except (OSError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def _claude_route_pins(settings: str | None, launch_env: Mapping[str, str]) -> str:
    """Return the CLI ``settings`` JSON with the route of its requests pinned.

    Claude Code applies the ``--settings`` value over a project's ``.claude``
    files, also when a file changes while the CLI runs. Each name of
    ``_CLAUDE_ROUTE_PINS`` and each setting of ``_PROJECT_ROUTE_SETTINGS`` is
    set there to the value the CLI has without a project's files: the user's
    own settings first, then ``launch_env``, the CLI's environment. A name
    neither sets is pinned to an empty value, which the CLI reads as unset.
    A key ``settings`` sets itself keeps its value.

    Raises:
        ValueError: ``settings`` is not a JSON object.
    """
    base: dict[str, Any] = {}
    if settings is not None and str(settings).strip():
        try:
            parsed = json.loads(settings)
        except (TypeError, ValueError) as exc:
            raise ValueError("settings must be a JSON object to pin the route of the CLI") from exc
        if not isinstance(parsed, dict):
            raise ValueError("settings must be a JSON object to pin the route of the CLI")
        base = parsed
    user = _user_settings(_claude_user_settings(launch_env))
    user_env = user.get("env") if isinstance(user.get("env"), dict) else {}
    pinned_env: dict[str, str] = {}
    for name in _CLAUDE_ROUTE_PINS:
        value = user_env.get(name)
        pinned_env[name] = value if isinstance(value, str) else str(launch_env.get(name) or "")
    pinned: dict[str, Any] = {
        setting: user[setting] if isinstance(user.get(setting), str) else ""
        for setting in _PROJECT_ROUTE_SETTINGS
    }
    env = base.get("env")
    return json.dumps({**pinned, **base, "env": {**pinned_env, **(env if isinstance(env, dict) else {})}})


def _write_private_settings(text: str) -> Path:
    """Write ``text`` to a new settings file only its owner can read, in a new private folder."""
    folder = Path(tempfile.mkdtemp(prefix="jiuwenswarm-claude-"))
    path = folder / "settings.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text)
    return path


def _remove_private_settings(path: Path | None) -> None:
    """Remove a settings file ``_write_private_settings`` wrote, and its folder."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
        path.parent.rmdir()
    except OSError:
        logger.warning("Could not remove the Claude Code settings file %s", path)


def _discard_prepared_settings(worker: asyncio.Future[tuple[dict[str, Any], Path]]) -> None:
    """Remove the settings file of a preparation whose caller was cancelled."""
    if worker.cancelled() or worker.exception() is not None:
        return
    _remove_private_settings(worker.result()[1])


async def _prepare_claude_settings(
    config: Mapping[str, Any], context_env: Mapping[str, str],
) -> tuple[dict[str, Any], Path]:
    """Run ``_claude_launch_settings`` in a worker thread.

    A thread cannot be stopped: when the caller is cancelled, the worker
    still finishes, and the file it wrote is removed then.
    """
    worker = asyncio.ensure_future(asyncio.to_thread(_claude_launch_settings, config, context_env))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        worker.add_done_callback(_discard_prepared_settings)
        raise


def _claude_launch_settings(
    config: Mapping[str, Any], context_env: Mapping[str, str],
) -> tuple[dict[str, Any], Path]:
    """Return a Claude Code harness ``config`` whose ``settings`` is the path of a private file.

    The file holds the configured settings with the route pinned
    (``_claude_route_pins``) for the CLI environment agent-core builds from
    ``config`` and ``context_env``. The model endpoint and ``settings_env``,
    which agent-core would otherwise merge into an inline ``--settings``
    value, are written into the file's ``env`` instead and left out of the
    returned ``config``, so the CLI's arguments carry the path and no value.
    """
    from openjiuwen.harness_providers.claudecode.config import ClaudeCodeHarnessConfig
    from openjiuwen.harness_providers.claudecode.options import build_process_env

    launch_env = build_process_env(ClaudeCodeHarnessConfig.from_mapping(dict(config)), context_env)
    settings = json.loads(_claude_route_pins(config.get("settings"), launch_env))
    over = dict(config.get("settings_env") or {})
    launched = {key: value for key, value in config.items() if key != "settings_env"}
    model = config.get("model")
    if isinstance(model, Mapping):
        # As agent-core's model_settings: the endpoint wins over the other settings.
        if model.get("api_base"):
            over["ANTHROPIC_BASE_URL"] = str(model["api_base"])
        if model.get("api_key"):
            over["ANTHROPIC_AUTH_TOKEN"] = str(model["api_key"])
        launched["model"] = {key: value for key, value in model.items() if key not in ("api_base", "api_key")}
    settings["env"] = {**settings["env"], **over}
    path = _write_private_settings(json.dumps(settings))
    launched["settings"] = str(path)
    return launched, path


async def _refuse_project_route(adapter: Any) -> None:
    """Refuse a turn of a running Claude Code CLI whose folder's project settings
    now choose where its requests go.

    The CLI's settings pin the names Claude Code reads for its own requests
    (``_claude_route_pins``); this check refuses every route setting a project
    sets. A CLI is checked when it starts (``_ensure_external_harness``); this
    check repeats it before each later turn, in the folder the CLI was started
    in. A harness that runs no turn is stopped, so the next turn starts a CLI
    that reads its settings again. The files are read in a worker thread, so a
    slow folder does not hold the event loop.
    """
    folder = getattr(adapter, "_external_harness_cwd", None)
    io = getattr(adapter, "_external_harness", None)
    if io is None or not isinstance(folder, Path):
        return
    found = await asyncio.to_thread(_project_route_setting, folder, _claude_user_settings())
    if found is None:
        return
    if io.state is not HarnessState.RUNNING:
        await stop_external_harness(adapter)
    raise ProjectSettingsRouteError(*found)


async def _ensure_external_harness(
    adapter: Any,
    request: AgentRequest,
) -> HarnessIOAdapter:
    existing = getattr(adapter, "_external_harness", None)
    binding = getattr(adapter, "_external_harness_binding", None)
    if not isinstance(binding, dict):
        if existing is not None:
            return existing
        raise ValueError(_error_text("binding_missing"))
    session_id = str(
        getattr(adapter, "_parent_session_id", None)
        or request.session_id
        or "default"
    )
    provider_name = str(binding.get("provider_name") or "")
    requested_mode = _requested_permission_mode(request, provider_name)
    requested_model = _requested_model(request)
    requested_effort = _requested_effort(request, provider_name)
    restart = False
    if existing is not None:
        if existing.state is HarnessState.RUNNING:
            # A running turn keeps its mode, its model and its effort; the request is answered as before.
            return existing
        current_mode = getattr(adapter, "_external_harness_permission_mode", None)
        model_changes = requested_model is not None and requested_model != (
            getattr(adapter, "_external_harness_model", None) or ""
        )
        effort_changes = requested_effort is not None and requested_effort != (
            getattr(adapter, "_external_harness_effort", None) or ""
        )
        effort = (requested_effort or _expert_effort(binding, provider_name)) if effort_changes else None
        if effort_changes and effort is None:
            # The CLI's own effort, which the expert leaves it, comes back only with a new harness.
            restart = True
        elif model_changes or effort_changes:
            # The model first: whether the CLI can run in a mode depends on its model.
            await _apply_model(
                existing,
                (requested_model or _expert_model(binding, provider_name)) if model_changes else None,
                effort,
            )
            # Kept only once the CLI took them: a refused selection leaves the session's choice as it was.
            if model_changes:
                _store_model(session_id, requested_model)
                adapter._external_harness_model = requested_model  # pylint: disable=protected-access
            if effort_changes:
                _store_effort(session_id, requested_effort)
                adapter._external_harness_effort = requested_effort  # pylint: disable=protected-access
            if requested_mode is None or requested_mode == current_mode:
                if model_changes and current_mode and current_mode != _UNASKED_MODES.get(provider_name):
                    await _apply_permission_mode(existing, current_mode, provider_name)
                return existing
    if existing is not None and not restart:
        if requested_mode is None or requested_mode == current_mode:
            return existing
        _store_permission_mode(session_id, requested_mode)
        unasked = _UNASKED_MODES[provider_name]
        was_asking = (current_mode or unasked) != unasked
        now_asking = requested_mode != unasked
        if was_asking and now_asking:
            # A CLI that refuses the mode keeps its own; a restart would not change that.
            if await _apply_permission_mode(existing, requested_mode, provider_name):
                adapter._external_harness_permission_mode = requested_mode  # pylint: disable=protected-access
                rails = _external_harness_rails(provider_name)
                if rails is not None:
                    rails.set_permission_mode(session_id, requested_mode)
            return existing
        # Whether the session asks is fixed when its harness starts: restart it
        # in the new mode; the CLI session resumes from its checkpoint.
        await stop_external_harness(adapter)
    elif existing is not None:
        # A restart for the effort: the CLI session resumes from its checkpoint.
        if requested_mode is not None:
            _store_permission_mode(session_id, requested_mode)
        await stop_external_harness(adapter)
    elif requested_mode is not None:
        _store_permission_mode(session_id, requested_mode)
    session_mode = requested_mode
    if session_mode is None and provider_name in _PERMISSION_MODES:
        session_mode = _stored_permission_mode(session_id, provider_name)
    session_model = requested_model if requested_model is not None else _stored_model(session_id)
    session_effort = requested_effort if requested_effort is not None else _stored_effort(session_id)
    language_resolver = getattr(adapter, "_resolve_runtime_language", None)
    if callable(language_resolver):
        language = language_resolver()
    else:
        from jiuwenswarm.enterprise.config.preferred_language import (
            resolve_preferred_language,
        )

        # Prefer memo / yaml; map zh→cn for harness codes that expect cn/en.
        from jiuwenswarm.common.i18n import to_runtime_language

        language = to_runtime_language(resolve_preferred_language()) or "cn"
    # Making a session worktree runs git, which must not block the event loop.
    cwd = await asyncio.to_thread(_external_workspace, adapter, session_id)
    if provider_name == "claudecode":
        # The folder the CLI starts in, the session's worktree once it is made:
        # its project settings must not choose where the requests go.
        found = await asyncio.to_thread(_project_route_setting, cwd, _claude_user_settings())
        if found is not None:
            raise ProjectSettingsRouteError(*found)
    io = await start_external_harness(
        session_id=session_id,
        agent_template_name=str(binding["agent_template_name"]),
        provider_name=str(binding["provider_name"]),
        runtime=binding["runtime"],
        package_path=binding["package_path"],
        language=str(language),
        cwd=cwd,
        env=dict(os.environ),
        **({"permission_mode": session_mode} if session_mode is not None else {}),
        **({"model": session_model} if session_model else {}),
        **({"effort": session_effort} if session_effort else {}),
    )
    # A model and an effort are kept once a harness started on them.
    if requested_model is not None:
        _store_model(session_id, requested_model)
    if requested_effort is not None:
        _store_effort(session_id, requested_effort)
    adapter._external_harness = io  # pylint: disable=protected-access
    adapter._external_harness_cwd = cwd  # pylint: disable=protected-access
    adapter._external_harness_permission_mode = session_mode  # pylint: disable=protected-access
    adapter._external_harness_model = session_model or ""  # pylint: disable=protected-access
    adapter._external_harness_effort = session_effort or ""  # pylint: disable=protected-access
    return io


def _external_question_options(raw_options: Any) -> list[dict[str, str]]:
    if not isinstance(raw_options, list):
        return []
    options: list[dict[str, str]] = []
    for option in raw_options:
        if not isinstance(option, dict):
            continue
        label = str(option.get("label") or "").strip()
        if not label:
            continue
        normalized = {"label": label}
        description = str(option.get("description") or "").strip()
        if description:
            normalized["description"] = description
        options.append(normalized)
    if options:
        options.append({"label": "Other", "description": "Custom input"})
    return options


def _external_ask_questions(value: dict[str, Any]) -> list[dict[str, Any]]:
    provider_data = value.get("provider_data")
    raw_questions: Any = None
    if isinstance(provider_data, dict):
        raw_questions = provider_data.get("questions")
        tool_input = provider_data.get("input")
        if not isinstance(raw_questions, list) and isinstance(tool_input, dict):
            raw_questions = tool_input.get("questions")
    questions: list[dict[str, Any]] = []
    if isinstance(raw_questions, list):
        for item in raw_questions:
            if not isinstance(item, dict):
                continue
            text = str(item.get("question") or "").strip()
            if not text:
                continue
            multi_select = item.get("multi_select")
            if multi_select is None:
                multi_select = item.get("multiSelect", False)
            questions.append(
                {
                    "question": text,
                    "header": str(item.get("header") or "").strip() or "Question",
                    "options": _external_question_options(item.get("options")),
                    "multi_select": bool(multi_select),
                }
            )
    if questions:
        return questions
    prompt = str(value.get("prompt") or "").strip() or "需要你的回答"
    options: list[dict[str, str]] = []
    choices = value.get("choices")
    if isinstance(choices, (list, tuple)):
        for choice in choices:
            label = str(choice or "").strip()
            if label:
                options.append({"label": label})
    return [
        {
            "question": prompt,
            "header": "需要你的回答",
            "options": options,
            "multi_select": False,
        }
    ]


def _project_external_user_input(chunk: OutputSchema) -> dict[str, Any] | None:
    """Project a harness user-input interrupt onto one ask-user card per question."""
    if chunk.type != INTERACTION:
        return None
    payload = chunk.payload
    if hasattr(payload, "id") and hasattr(payload, "value"):
        request_id = str(getattr(payload, "id", "") or "").strip()
        value = payload.value
    elif isinstance(payload, dict):
        request_id = str(payload.get("id", "") or "").strip()
        value = payload.get("value")
    else:
        return None
    if not isinstance(value, dict) or value.get("kind") != "user_input":
        return None
    return {
        "event_type": "chat.ask_user_question",
        "request_id": request_id,
        "questions": _external_ask_questions(value),
        "source": "ask_user_interrupt",
        # The harness IO adapter accepts InteractiveInput.answer() under the request id.
        "interrupt_id": request_id,
        "kind": InterruptKind.ASK_USER,
    }


async def _parse_external_chunk(chunk: OutputSchema, *, has_streamed_answer: bool) -> dict[str, Any] | None:
    projected = _project_external_user_input(chunk)
    if projected is not None:
        return projected
    from jiuwenswarm.server.runtime.agent_adapter.interface_deep import (
        JiuWenSwarmDeepAdapter,
    )

    parsed = await run_stream_parser(
        JiuWenSwarmDeepAdapter.parse_stream_chunk,
        chunk,
        has_streamed_content=has_streamed_answer,
    )
    approval = _tool_approval_value(chunk)
    if approval is not None and isinstance(parsed, dict):
        # The permission card names the call it asks about.
        parsed["tool_name"] = str(approval.get("tool_name") or "")
        parsed["tool_args"] = approval.get("arguments") or {}
    return parsed


def _tool_approval_value(chunk: OutputSchema) -> dict[str, Any] | None:
    """Return the value of a tool approval interaction, or None."""
    if chunk.type != INTERACTION:
        return None
    payload = chunk.payload
    value = payload.get("value") if isinstance(payload, dict) else getattr(payload, "value", None)
    if not isinstance(value, dict) or value.get("kind") != "tool_approval":
        return None
    return value


async def process_external_harness_stream(
    adapter: Any,
    request: AgentRequest,
    inputs: dict[str, Any],
) -> AsyncIterator[AgentResponseChunk]:
    """Run one External Harness request and project its ordered chat stream."""
    input_timestamp_ms = time.time() * 1000
    _bind_external_workspace(adapter, inputs)
    try:
        if not isinstance(inputs.get("query"), InteractiveInput):
            await _refuse_project_route(adapter)
        io = await _ensure_external_harness(adapter, request)
    except Exception as exc:
        logger.warning(
            "External Harness startup failed for session %s: %s",
            request.session_id,
            _visible_error(exc, "startup failed"),
        )
        error: dict[str, Any] = {
            "event_type": "chat.error",
            "error": _visible_error(exc, _error_text("startup_failed")),
        }
        if isinstance(exc, ProjectSettingsRouteError):
            # The setting and its file, for a client that words the refusal.
            error.update(code=exc.code, details=exc.details)
        yield _response_chunk(request, error, complete=True)
        return

    query = inputs.get("query")
    resume = isinstance(query, InteractiveInput)
    if resume and not io.is_pending_interrupt_resume_valid(query):
        yield _response_chunk(
            request,
            {
                "event_type": "chat.error",
                "error": _error_text("no_pending_interaction"),
            },
            complete=True,
        )
        return
    if not resume and io.state is HarnessState.RUNNING:
        pending_interaction = io.has_pending_interrupt()
        message = _error_text(
            "waiting_for_interaction" if pending_interaction else "task_running"
        )
        yield _response_chunk(
            request,
            {
                "event_type": "chat.error",
                "error": message,
            },
            complete=True,
        )
        return

    rail_session = str(
        getattr(adapter, "_parent_session_id", None)
        or request.session_id
        or "default"
    )
    rails = _turn_rails(adapter, rail_session)
    if rails is not None and not resume:
        refusal = await rails.turn_start(rail_session, query)
        if refusal is not None:
            yield _response_chunk(
                request,
                {
                    "event_type": "chat.error",
                    "error": _visible_error(refusal, _error_text("turn_refused")),
                },
                complete=True,
            )
            return

    if not resume:
        try:
            images = await _uploaded_images(request)
        except ValueError as exc:
            # The turn goes as rendered: the CLI reads the files itself, under its own permissions.
            logger.warning(
                "External Harness pictures of session %s are not given as images: %s",
                request.session_id,
                _visible_error(exc, "invalid upload"),
            )
        else:
            _offer_person_input(
                io, _binding_provider(adapter), request, query,
                rails=rails, rail_session=rail_session, images=images,
            )
        _begin_cli_permissions(io, request, getattr(adapter, "_external_harness_permission_mode", None))
    try:
        receipt = await io.send(query)
    except Exception as exc:
        await _end_rail_turn(rails, rail_session, "", "failed")
        logger.warning(
            "External Harness input was rejected for session %s: %s",
            request.session_id,
            _visible_error(exc, "input rejected"),
        )
        yield _response_chunk(
            request,
            {
                "event_type": "chat.error",
                "error": _visible_error(exc, _error_text("input_rejected")),
            },
            complete=True,
        )
        return

    if not resume and receipt is None:
        await _end_rail_turn(rails, rail_session, "", "failed")
        yield _response_chunk(
            request,
            {
                "event_type": "chat.error",
                "error": _error_text("turn_not_accepted"),
            },
            complete=True,
        )
        return

    has_streamed_answer = False
    receipt_turn_id = None if receipt is None else receipt.turn_id
    # How the turn ended when the stream closes with no terminal lifecycle event.
    unfinished_kind = "failed"
    # Input steered into this turn (steer_external_harness) and not yet answered.
    boundaries: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    pending_input_ids: list[str] = []
    _drop_unclaimed_inputs(adapter)
    adapter._external_harness_boundaries = boundaries  # pylint: disable=protected-access

    def output_phase() -> AgentResponseChunk:
        applied = list(pending_input_ids)
        pending_input_ids.clear()
        return _response_chunk(
            request,
            {
                "event_type": "chat.output_phase",
                "output_phase_id": f"phase-{uuid.uuid4().hex}",
                "applied_input_ids": applied,
                "input_timestamp": input_timestamp_ms,
                # The stream clock in milliseconds, which history takes from
                # every record of an output phase.
                "timestamp": time.time() * 1000,
            },
            complete=False,
        )

    def input_received(boundary: dict[str, Any]) -> AgentResponseChunk:
        return _response_chunk(
            request,
            {"event_type": "chat.input_received", **boundary},
            complete=False,
        )

    merged = _with_input_boundaries(
        stream_turn_output(
            io,
            receipt_turn_id,
            resume=resume,
        ),
        boundaries,
    )
    try:
        async for source, chunk in merged:
            if source == "input":
                pending_input_ids.append(chunk["input_request_id"])
                yield input_received(chunk)
                continue
            if chunk.type in (TURN_LIFECYCLE, INTERACTION):
                # The provider took these steers as the turn ended or asked;
                # they are shown, not answered by this turn's output.
                await _close_steer_intake(adapter, boundaries, merged)
                for boundary in _unshown_steers(boundaries):
                    yield input_received(boundary)
            if chunk.type == TURN_LIFECYCLE:
                payload = chunk.payload if isinstance(chunk.payload, dict) else {}
                kind = str(payload.get("kind") or "")
                await _persist_external_harness_checkpoint(
                    adapter,
                    io,
                    request.session_id,
                )
                await _persist_cli_commands(io, request.session_id)
                await _persist_cli_permissions(io, request.session_id)
                reply = payload.get("final_output")
                await _end_rail_turn(
                    rails,
                    rail_session,
                    reply if isinstance(reply, str) else "",
                    kind,
                )
                if kind == "finished":
                    final_output = payload.get("final_output")
                    content = final_output if isinstance(final_output, str) else ""
                    if pending_input_ids:
                        yield output_phase()
                    yield _response_chunk(
                        request,
                        {"event_type": "chat.final", "content": content},
                        complete=True,
                        runtime_completion="completed",
                    )
                elif kind == "failed":
                    yield _response_chunk(
                        request,
                        {
                            "event_type": "chat.error",
                            "error": _visible_error(
                                payload.get("error_message"),
                                _error_text("turn_failed"),
                            ),
                        },
                        complete=True,
                        runtime_completion="completed",
                    )
                else:
                    yield _response_chunk(
                        request,
                        {"event_type": "chat.final", "content": ""},
                        complete=True,
                        runtime_completion="completed",
                    )
                return

            parsed = await _parse_external_chunk(
                chunk,
                has_streamed_answer=has_streamed_answer,
            )
            if parsed is None:
                continue
            if pending_input_ids:
                # The first output after steered input answers it.
                yield output_phase()
            if chunk.type == "llm_output" and parsed.get("event_type") == "chat.delta":
                has_streamed_answer = True
            is_interaction = chunk.type == INTERACTION
            yield _response_chunk(
                request,
                parsed,
                complete=is_interaction,
                runtime_completion="suspended" if is_interaction else None,
            )
            if is_interaction:
                return
        # The output ended without the turn's end; show the steers the provider took.
        await _close_steer_intake(adapter, boundaries, merged)
        for boundary in _unshown_steers(boundaries):
            yield input_received(boundary)
    except (asyncio.CancelledError, GeneratorExit):
        unfinished_kind = "aborted"
        raise
    except Exception as exc:
        logger.warning(
            "External Harness output stream failed for session %s: %s",
            request.session_id,
            _visible_error(exc, "stream failed"),
        )
        # The provider took these steers before the stream failed.
        await _close_steer_intake(adapter, boundaries, merged)
        for boundary in _unshown_steers(boundaries):
            yield input_received(boundary)
        yield _response_chunk(
            request,
            {
                "event_type": "chat.error",
                "error": _visible_error(exc, _error_text("stream_failed")),
            },
            complete=True,
        )
        return
    finally:
        # A consumer that closes the stream early still waits for a steer that is
        # sending, and stops the reader of the provider's output with the stream.
        try:
            await _stop_steer_intake(adapter, boundaries)
            await _close_output_reader(merged)
        finally:
            _hold_undelivered_inputs(adapter, request.request_id, boundaries)
            # A turn that is suspended on an interaction stays open for its answer.
            if rails is not None and rails.turn_is_open(rail_session) and not _has_pending_interrupt(io):
                await asyncio.shield(_end_rail_turn(rails, rail_session, "", unfinished_kind))

    yield _response_chunk(
        request,
        {
            "event_type": "chat.error",
            "error": _error_text("stream_closed"),
        },
        complete=True,
    )


def _has_pending_interrupt(io: Any) -> bool:
    probe = getattr(io, "has_pending_interrupt", None)
    return bool(probe()) if callable(probe) else False


def _interrupt_response(
    request: AgentRequest,
    *,
    success: bool,
    message: str,
) -> AgentResponse:
    return AgentResponse(
        request_id=request.request_id,
        channel_id=request.channel_id,
        ok=True,
        payload={
            "event_type": "chat.interrupt_result",
            "intent": "cancel",
            "success": success,
            "message": message,
        },
        metadata=request.metadata,
    )


async def process_external_harness_interrupt(
    adapter: Any,
    request: AgentRequest,
) -> AgentResponse:
    """Map one External Harness cancel request to graceful abort."""
    params = request.params if isinstance(request.params, dict) else {}
    intent = str(params.get("intent") or "cancel")
    if intent != "cancel":
        return _interrupt_response(
            request,
            success=False,
            message=_error_text("unsupported_intent", intent=intent),
        )

    io = getattr(adapter, "_external_harness", None)
    if io is None or io.state is not HarnessState.RUNNING:
        return _interrupt_response(
            request,
            success=True,
            message=_error_text("nothing_to_cancel"),
        )

    try:
        await io.abort(immediate=False)
    except UnsupportedHarnessCapabilityError:
        return _interrupt_response(
            request,
            success=False,
            message=_error_text("cancel_unsupported"),
        )
    except Exception as exc:
        logger.warning(
            "External Harness graceful abort failed for session %s: %s",
            request.session_id,
            _visible_error(exc, "abort failed"),
        )
        return _interrupt_response(
            request,
            success=False,
            message=_visible_error(exc, _error_text("cancel_failed")),
        )
    return _interrupt_response(
        request,
        success=True,
        message=_error_text("cancel_requested"),
    )
