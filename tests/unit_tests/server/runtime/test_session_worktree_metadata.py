# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""``session.get_metadata`` names the worktree a session of a project works in."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from jiuwenswarm.common.schema.agent import AgentRequest
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server.control.repositories import session_repository
from jiuwenswarm.server.runtime.agent_adapter import external_harness_helpers
from jiuwenswarm.server.runtime.gateway_adapter import session_adapter
from jiuwenswarm.server.runtime.session import session_worktree

_GIT = shutil.which("git")
needs_git = pytest.mark.skipif(_GIT is None, reason="git is not installed")


@pytest.fixture
def isolated_git(tmp_path, monkeypatch):
    """Keep the runner's global Git configuration and ``GIT_*`` variables out of the tests."""
    home = tmp_path / "home"
    home.mkdir()
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    return home


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(
        [_GIT, "-C", str(folder), *args],
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout.strip()


def _repository(folder: Path) -> Path:
    folder.mkdir(parents=True)
    _git(folder, "init", "-q")
    (folder / "README.md").write_text("fixture\n", encoding="utf-8")
    _git(folder, "add", "-A")
    _git(
        folder,
        "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
        "commit", "-qm", "first",
    )
    return folder


@pytest.fixture
def sessions(tmp_path, monkeypatch) -> Path:
    """Session workspace folders under ``tmp_path/sessions``, for both lookups."""
    root = tmp_path / "sessions"

    def created(session_id: str) -> Path:
        (root / session_id).mkdir(parents=True, exist_ok=True)
        return root / session_id

    monkeypatch.setattr(
        session_worktree, "default_project_session_workspace_path",
        lambda session_id: root / session_id,
    )
    monkeypatch.setattr(
        external_harness_helpers, "get_default_project_session_workspace_dir", created,
    )
    return root


def _worktree(project: Path, folder: Path) -> Path:
    folder.parent.mkdir(parents=True, exist_ok=True)
    _git(project, "worktree", "add", "-q", "--detach", str(folder))
    return folder.resolve()


@needs_git
def test_a_session_in_a_worktree_of_its_project_names_the_worktree(
    tmp_path, sessions, isolated_git
):
    project = _repository(tmp_path / "repo")
    folder = _worktree(project, sessions / "s1")

    assert session_worktree.session_worktree_dir("s1", {"project_dir": str(project)}) == str(folder)


@needs_git
def test_a_session_without_a_worktree_names_none_and_creates_no_folder(
    tmp_path, sessions, isolated_git
):
    project = _repository(tmp_path / "repo")

    assert session_worktree.session_worktree_dir("s2", {"project_dir": str(project)}) is None
    assert session_worktree.session_worktree_dir("s2", {}) is None
    assert session_worktree.session_worktree_dir("s2", {"project_dir": "  "}) is None
    assert not (sessions / "s2").exists()


@needs_git
def test_a_worktree_of_another_repository_is_reported_invalid(tmp_path, sessions, isolated_git):
    project = _repository(tmp_path / "repo")
    other = _repository(tmp_path / "other")
    _worktree(other, sessions / "s3")
    payload = {"session_id": "s3", "project_dir": str(project)}

    session_worktree.add_session_worktree("s3", payload)

    assert payload["worktree_invalid"] is True
    assert "another repository" in payload["worktree_error"]
    assert "worktree_dir" not in payload


@needs_git
def test_a_worktree_whose_git_directory_cannot_be_read_is_reported_invalid(
    tmp_path, sessions, isolated_git
):
    project = _repository(tmp_path / "repo")
    (sessions / "s6").mkdir(parents=True)
    (sessions / "s6" / ".git").write_text("not a pointer\n", encoding="utf-8")
    payload = {"session_id": "s6", "project_dir": str(project)}

    session_worktree.add_session_worktree("s6", payload)

    assert payload["worktree_invalid"] is True
    assert "worktree_dir" not in payload


@pytest.mark.parametrize(
    "project_dir, failure",
    [
        ("~no-such-user-for-worktree-tests/repo", None),
        ("/work/re\x00po", None),
        ("/work/repo", OSError("resolve failed")),
        ("/work/repo", RuntimeError("Symlink loop")),
    ],
)
def test_a_project_path_that_does_not_resolve_is_reported_invalid(
    sessions, monkeypatch, project_dir, failure
):
    (sessions / "s8").mkdir(parents=True)
    (sessions / "s8" / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    if failure is not None:
        def resolve(self, strict=False):
            raise failure

        monkeypatch.setattr(session_worktree.Path, "resolve", resolve)
    payload = {"session_id": "s8", "project_dir": project_dir}

    session_worktree.add_session_worktree("s8", payload)

    assert payload["worktree_invalid"] is True
    assert payload["worktree_error"]
    assert "worktree_dir" not in payload


@needs_git
@pytest.mark.asyncio
async def test_both_metadata_handlers_report_the_worktree(
    tmp_path, sessions, isolated_git, monkeypatch
):
    project = _repository(tmp_path / "repo")
    folder = _worktree(project, sessions / "s4")
    other = _repository(tmp_path / "other")
    _worktree(other, sessions / "s7")
    records = {
        "s4": {"session_id": "s4", "project_dir": str(project)},
        "s5": {"session_id": "s5", "project_dir": str(project)},
        "s7": {"session_id": "s7", "project_dir": str(project)},
    }
    def lookup(session_id, **_kwargs):
        return dict(records[session_id])

    monkeypatch.setattr(session_repository, "get_session_metadata", lookup)
    monkeypatch.setattr(session_adapter, "get_session_metadata", lookup)
    monkeypatch.setattr(session_repository, "_guard_session_request", lambda _request: None)
    adapter = object.__new__(session_adapter.SessionAdapter)

    for sid, expected, invalid in (("s4", str(folder), None), ("s5", None, None), ("s7", None, True)):
        request = AgentRequest(
            request_id=f"req-{sid}", channel_id="web",
            req_method=ReqMethod.SESSION_GET_METADATA, params={"session_id": sid},
        )
        for response in (
            session_repository._load_metadata(request),
            await adapter._handle_get_metadata(request),
        ):
            assert response.ok
            assert response.payload["project_dir"] == str(project)
            assert response.payload.get("worktree_dir") == expected
            assert response.payload.get("worktree_invalid") is invalid
