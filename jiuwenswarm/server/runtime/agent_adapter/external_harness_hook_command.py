"""The command hook a Codex CLI session runs for the rail extensions' hooks.

The Codex CLI runs a hook as a command: it writes the hook's event as JSON to
the command's standard input and reads the answer from its standard output.
This command hands the event to the agent server's hook listener
(``external_harness_rails``) and prints the listener's answer, so a Codex
session reaches the same listener a Claude Code session reaches through its
HTTP hooks.

Usage: ``python -m jiuwenswarm.server.runtime.agent_adapter.external_harness_hook_command <url> <timeout_s>``

When the listener cannot be reached or answers with something that is not a
JSON object, a ``PreToolUse`` event is answered with a refusal, so a tool call
never runs unseen by the rails; any other event is answered with nothing.
"""

from __future__ import annotations

import json
import sys
import urllib.request

_FAILED_TEXT = "The tool call was refused: its check failed"


def _refusal(event_name: str) -> str:
    if event_name != "PreToolUse":
        return ""
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": _FAILED_TEXT,
            }
        }
    )


def answer(url: str, timeout_s: float, body: bytes) -> str:
    """Return the text to print for one hook event."""
    try:
        event = json.loads(body or b"{}")
        event_name = str(event.get("hook_event_name") or "") if isinstance(event, dict) else ""
    except ValueError:
        return _refusal("PreToolUse")
    try:
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310 - a loopback URL
            reply = json.loads(response.read() or b"{}")
    except Exception:  # noqa: BLE001 - fail closed
        return _refusal(event_name)
    if not isinstance(reply, dict):
        return _refusal(event_name)
    return json.dumps(reply) if reply else ""


def main(argv: list[str]) -> int:
    url, timeout_s = argv[1], float(argv[2])
    text = answer(url, timeout_s, sys.stdin.buffer.read())
    if text:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
