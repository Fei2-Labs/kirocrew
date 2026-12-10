"""``session_handoff``: the MCP tool that posts a handoff to the dashboard route.

The tool decides nothing itself (the operator opt-in, the origin set and the
project vetting live behind ``POST /api/chat/handoff``). What is pinned here is
the wire request it builds, the validation that happens before anything is
sent, and the words the caller is shown for each outcome. ``mcp_core._post`` is
replaced, so no request leaves the process.
"""

from __future__ import annotations

import pytest

from kiro_crew import mcp_core
from kiro_crew.mcp_tools import control
from kiro_crew.validation import ValidationError


@pytest.fixture
def posted(monkeypatch):
    """Capture ``_post`` calls; set ``reply`` to steer the dashboard's answer."""
    box = {"calls": [], "reply": {"slot": "chat-7-1", "started": True}}

    def _post(path, body):
        box["calls"].append((path, body))
        return box["reply"]

    monkeypatch.setattr(mcp_core, "_post", _post)
    return box


def _call(**args):
    return control.HANDLERS["session_handoff"]("session_handoff", args)


def test_the_request_is_posted_to_the_handoff_route_with_every_field(posted):
    _call(
        origin="claude_code",
        prompt="finish it",
        project="",
        title="T",
        agent="builder",
        model="auto",
        start=False,
    )
    assert posted["calls"] == [
        (
            "/api/chat/handoff",
            {
                "origin": "claude_code",
                "prompt": "finish it",
                "project": "",
                "title": "T",
                "agent": "builder",
                "model": "auto",
                "start": False,
            },
        )
    ]


def test_omitted_optionals_are_sent_empty_and_the_turn_defaults_to_starting(posted):
    _call(origin="codex", prompt="go")
    [(path, body)] = posted["calls"]
    assert path == "/api/chat/handoff"
    assert body == {
        "origin": "codex",
        "prompt": "go",
        "project": "",
        "title": "",
        "agent": "",
        "model": "",
        "start": True,
    }


def test_an_absolute_project_path_is_forwarded_untouched(posted, tmp_path):
    _call(origin="openclaw", prompt="go", project=str(tmp_path))
    assert posted["calls"][0][1]["project"] == str(tmp_path)


def test_a_started_session_is_reported_as_running_and_names_its_slot(posted):
    out = _call(origin="codex", prompt="go")
    assert out.startswith("Handed over to Kiro Crew session chat-7-1 — running now.")
    assert " in " not in out.split(" — ")[0]


def test_the_report_names_the_project_when_the_dashboard_returns_one(posted, tmp_path):
    posted["reply"] = {"slot": "chat-7-1", "started": True, "project": str(tmp_path)}
    out = _call(origin="codex", prompt="go")
    assert f"session chat-7-1 in {tmp_path} — running now." in out


def test_a_queued_handoff_says_it_waits_behind_the_current_turn(posted):
    posted["reply"] = {"slot": "chat-7-1", "started": False, "queued": True}
    assert "queued behind the session's current turn" in _call(origin="codex", prompt="go")


def test_a_parked_session_says_nothing_was_sent(posted):
    posted["reply"] = {"slot": "chat-7-1", "started": False, "queued": False}
    out = _call(origin="codex", prompt="go", start=False)
    assert "created and parked (nothing sent)" in out
    assert "running now" not in out


def test_every_success_says_it_grants_no_extra_approval_and_points_at_the_session(posted):
    out = _call(origin="codex", prompt="go")
    assert "approval grants already in place" in out
    assert "will stop at any tool they do not cover" in out
    assert "open that session in Kiro Crew" in out


def test_a_dashboard_refusal_is_surfaced_verbatim_as_an_error(posted):
    message = "external session handoff is off. Turn it on in Settings > Security > Rules."
    posted["reply"] = {"error": message, "code": "handoff_not_permitted"}
    assert _call(origin="codex", prompt="go") == f"Error: {message}"


@pytest.mark.parametrize(
    "args",
    [
        {"prompt": "go"},
        {"origin": "codex"},
        {"origin": "evil", "prompt": "go"},
        {"origin": "codex", "prompt": "x" * 16_001},
        {"origin": "codex", "prompt": "go", "project": "relative/dir"},
        {"origin": "codex", "prompt": "go", "start": "yes"},
        {"origin": "codex", "prompt": "go", "surprise": 1},
    ],
    ids=[
        "no-origin",
        "no-prompt",
        "unknown-origin",
        "oversized-prompt",
        "relative-project",
        "non-bool-start",
        "unknown-field",
    ],
)
def test_an_invalid_request_is_rejected_before_anything_is_sent(posted, args):
    with pytest.raises(ValidationError):
        control.HANDLERS["session_handoff"]("session_handoff", args)
    assert posted["calls"] == []


def test_a_non_object_argument_is_rejected_before_anything_is_sent(posted):
    with pytest.raises(ValidationError):
        control.HANDLERS["session_handoff"]("session_handoff", ["origin"])
    assert posted["calls"] == []
