# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The linked worktree a session of a project works in, as session metadata reports it."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from jiuwenswarm.common.utils import default_project_session_workspace_path

logger = logging.getLogger(__name__)


def session_worktree_dir(session_id: str, metadata: dict[str, Any]) -> str | None:
    """The session's own worktree of its project (``project_dir``), or None.

    An External Harness session asked for ``project_worktree`` works in a
    linked Git worktree of its project, made in the session's workspace folder
    (``_existing_session_worktree``). Its files are there, not in
    ``project_dir``. The lookup reads files only and creates no folder, so a
    metadata read stays free of side effects.
    """
    project_dir = metadata.get("project_dir")
    if not isinstance(project_dir, str) or not project_dir.strip():
        return None
    if not (default_project_session_workspace_path(session_id) / ".git").is_file():
        return None
    # Imported here: the helper module loads the External Harness runtime.
    from jiuwenswarm.server.runtime.agent_adapter.external_harness_helpers import (
        _existing_session_worktree,
    )

    project = Path(project_dir.strip()).expanduser().resolve(strict=False)
    try:
        folder = _existing_session_worktree(project, session_id)
    except (OSError, ValueError) as exc:
        logger.debug("[session_worktree] no worktree for session_id=%s: %s", session_id, exc)
        return None
    return str(folder) if folder is not None else None


def add_session_worktree(session_id: str, payload: dict[str, Any]) -> None:
    """Adds ``worktree_dir`` to a ``session.get_metadata`` payload when the session has one."""
    folder = session_worktree_dir(session_id, payload)
    if folder is not None:
        payload["worktree_dir"] = folder
