"""The person's message reaches an External Harness CLI as it was sent."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jiuwenswarm.common.schema.agent import AgentRequest
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.server.runtime.agent_adapter import external_harness_helpers as helpers

WORDS = "What shape and colour is in this picture? Reply in a few words."
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)


def _rendered(words: str) -> str:
    envelope = {"source": "web", "timestamp": "2026-11-22 10:00", "content": words, "type": "user input",
                "files_updated_by_user": "{}", "origin_kind": "internal"}
    return "You receive a new message:\n" + json.dumps(envelope, ensure_ascii=False)


def _request(words: str, **params: Any) -> AgentRequest:
    return AgentRequest(
        request_id="r1",
        channel_id="web",
        session_id="s1",
        req_method=ReqMethod.CHAT_SEND,
        params={"content": words, **params},
    )


@pytest.fixture
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from jiuwenswarm.server.runtime.attachments import steer_images

    root = tmp_path / "sessions"
    (root / "s1" / "uploads").mkdir(parents=True)
    monkeypatch.setattr(steer_images, "get_agent_sessions_dir", lambda: root)
    return root


@pytest.fixture
def picture(sessions: Path) -> str:
    path = sessions / "s1" / "uploads" / "circle.png"
    path.write_bytes(PNG)
    return str(path)


async def _checked(request: AgentRequest) -> list[dict[str, Any]]:
    return await helpers._uploaded_images(request)


@pytest.mark.asyncio
async def test_the_message_is_its_pictures_then_its_words_then_swarms_fields(picture: str) -> None:
    request = _request(WORDS, files={"uploaded_images": [{"path": picture, "mime_type": "image/png"}]})
    items = helpers._person_input_items(request, _rendered(WORDS), await _checked(request))
    assert items is not None
    assert items[0] == {"type": "image", "path": picture, "mime_type": "image/png", "data": PNG}
    assert items[1] == {"type": "text", "text": WORDS}
    context = json.loads(items[2]["text"])
    assert "content" not in context and context["source"] == "web"


def test_a_turn_swarm_rewrote_keeps_its_rendered_form() -> None:
    assert helpers._person_input_items(_request("/statusline show"), _rendered("dispatch the subagent")) is None
    assert helpers._person_input_items(_request(WORDS), object()) is None
    assert helpers._person_input_items(_request(WORDS), "plain text") is None


@pytest.mark.asyncio
async def test_a_codex_turn_and_steer_carry_the_message_as_sent(picture: str) -> None:
    sent: list[tuple[str, Any]] = []

    async def turn_start(thread_id: str, input_items: Any, params: Any = None) -> str:
        sent.append(("start", input_items))
        return "started"

    async def turn_steer(thread_id: str, expected_turn_id: str, input_items: Any) -> str:
        sent.append(("steer", input_items))
        return "steered"

    turn_start.session_approval_policy = {"mode": "untrusted"}  # type: ignore[attr-defined]
    client = SimpleNamespace(turn_start=turn_start, turn_steer=turn_steer)
    io = SimpleNamespace(_harness=SimpleNamespace(_client=SimpleNamespace(_client=client)))
    rendered = _rendered(WORDS)
    request = _request(WORDS, files={"uploaded_images": [{"path": picture}]})
    helpers._offer_person_input(io, "codex", request, rendered, images=await _checked(request))

    # The upload changes after it was checked; Codex gets a private copy of the checked bytes.
    Path(picture).write_bytes(b"changed after the check")
    await client.turn_start("t1", [{"type": "text", "text": rendered}], None)
    image, words = sent[0][1][:2]
    assert image["type"] == "localImage" and image["path"] != picture
    assert Path(image["path"]).read_bytes() == PNG
    assert oct(Path(image["path"]).stat().st_mode & 0o777) == "0o600"
    assert words == {"type": "text", "text": WORDS}
    assert client.turn_start.session_approval_policy == {"mode": "untrusted"}

    steer = _rendered("Also add the word BANANA to your reply.")
    helpers._offer_person_input(io, "codex", _request("Also add the word BANANA to your reply."), steer)
    await client.turn_steer("t1", "turn-1", [{"type": "text", "text": steer}])
    assert sent[1][1][0] == {"type": "text", "text": "Also add the word BANANA to your reply."}

    await client.turn_start("t1", [{"type": "text", "text": "other"}], None)
    assert sent[2][1] == [{"type": "text", "text": "other"}]


@pytest.mark.asyncio
async def test_a_claude_code_turn_carries_image_and_text_blocks(picture: str) -> None:
    submitted: list[Any] = []

    async def submit(client: Any, *, message_id: str, text: Any) -> None:
        submitted.append(text)

    io = SimpleNamespace(_harness=SimpleNamespace(_submit=submit))
    rendered = _rendered(WORDS)
    request = _request(WORDS, files={"uploaded_images": [{"path": picture}]})
    helpers._offer_person_input(io, "claudecode", request, rendered, images=await _checked(request))
    # The upload changes after it was checked; Claude Code gets the checked bytes.
    Path(picture).write_bytes(b"changed after the check")
    await io._harness._submit(object(), message_id="m1", text=rendered)
    blocks = submitted[0]
    assert blocks[0]["type"] == "image"
    assert blocks[0]["source"] == {"type": "base64", "media_type": "image/png",
                                   "data": base64.b64encode(PNG).decode("ascii")}
    assert blocks[1] == {"type": "text", "text": WORDS}
    await io._harness._submit(object(), message_id="m2", text=rendered)
    assert submitted[1] == rendered


@pytest.mark.asyncio
async def test_with_rails_swarms_fields_reach_the_turn_as_added_context(picture: str) -> None:
    from jiuwenswarm.server.runtime.agent_adapter.external_harness_rails import ExternalHarnessRails

    submitted: list[Any] = []

    async def submit(client: Any, *, message_id: str, text: Any) -> None:
        submitted.append(text)

    rails = ExternalHarnessRails()
    io = SimpleNamespace(_harness=SimpleNamespace(_submit=submit))
    rendered = _rendered(WORDS)
    await rails.turn_start("s1", rendered)
    rails.add_turn_context("s1", "a rail's text")
    request = _request(WORDS, files={"uploaded_images": [{"path": picture}]})
    helpers._offer_person_input(
        io, "claudecode", request, rendered, rails=rails, rail_session="s1", images=await _checked(request),
    )
    await io._harness._submit(object(), message_id="m1", text=rendered)

    assert [block["type"] for block in submitted[0]] == ["image", "text"]
    assert submitted[0][1] == {"type": "text", "text": WORDS}
    answer = await rails.answer_hook("s1", {"hook_event_name": "UserPromptSubmit"})
    added = answer["hookSpecificOutput"]["additionalContext"]
    rail_text, fields = added.split("\n\n", 1)
    assert rail_text == "a rail's text"
    assert json.loads(fields)["source"] == "web" and "content" not in json.loads(fields)
    assert await rails.answer_hook("s1", {"hook_event_name": "UserPromptSubmit"}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["outside the uploads", "a link", "not an image"])
async def test_a_picture_that_is_no_checked_upload_is_refused(sessions: Path, tmp_path: Path, case: str) -> None:
    uploads = sessions / "s1" / "uploads"
    if case == "outside the uploads":
        path = tmp_path / "elsewhere.png"
        path.write_bytes(PNG)
    elif case == "a link":
        secret = tmp_path / "secret.png"
        secret.write_bytes(PNG)
        path = uploads / "linked.png"
        path.symlink_to(secret)
    else:
        path = uploads / "notes.png"
        path.write_bytes(b"not a picture")

    with pytest.raises(ValueError):
        await _checked(_request(WORDS, files={"uploaded_images": [{"path": str(path), "mime_type": "image/png"}]}))
