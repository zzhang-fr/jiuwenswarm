# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The linked worktree a session of a project works in, as session metadata reports it.

``session.get_metadata`` reports it in two fields:

- ``worktree_dir``: the session's own worktree of ``project_dir``, when the
  session works in one.
- ``worktree_invalid`` (``true``) with ``worktree_error`` (a message): the
  session's workspace folder holds a worktree that is not a usable worktree
  of ``project_dir`` (of another repository, or one whose Git directory
  cannot be read). The session's files are then neither there nor in the
  project, and a reader does not fall back to ``project_dir``.

A session with neither field works in ``project_dir`` itself.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from jiuwenswarm.common.utils import default_project_session_workspace_path

logger = logging.getLogger(__name__)


class InvalidSessionWorktree(ValueError):
    """The session's workspace folder holds a worktree that is not a usable worktree of its project."""


def session_worktree_dir(session_id: str, metadata: dict[str, Any]) -> str | None:
    """The session's own worktree of its project (``project_dir``), or None when it has none.

    An External Harness session asked for ``project_worktree`` works in a
    linked Git worktree of its project, made in the session's workspace folder
    (``_existing_session_worktree``). Its files are there, not in
    ``project_dir``. The lookup reads files only and creates no folder, so a
    metadata read stays free of side effects.

    Raises:
        InvalidSessionWorktree: The folder holds a worktree that is not a
            usable worktree of ``project_dir``.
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

    try:
        # Normalizing the project path can fail too: an unknown `~user`, a
        # link loop, a null byte. The worktree is then reported invalid.
        project = Path(project_dir.strip()).expanduser().resolve(strict=False)
        folder = _existing_session_worktree(project, session_id)
    except (OSError, RuntimeError, ValueError) as exc:
        raise InvalidSessionWorktree(str(exc) or type(exc).__name__) from exc
    if folder is None:
        # The folder has a `.git` file, but no Git directory can be read from it.
        raise InvalidSessionWorktree(
            f"the session folder of {session_id} holds a worktree whose Git directory cannot be read"
        )
    return str(folder)


def add_session_worktree(session_id: str, payload: dict[str, Any]) -> None:
    """Adds the worktree fields (module docstring) to a ``session.get_metadata`` payload."""
    try:
        folder = session_worktree_dir(session_id, payload)
    except InvalidSessionWorktree as exc:
        logger.warning("[session_worktree] invalid worktree for session_id=%s: %s", session_id, exc)
        payload["worktree_invalid"] = True
        payload["worktree_error"] = str(exc)[:500]
        return
    if folder is not None:
        payload["worktree_dir"] = folder
