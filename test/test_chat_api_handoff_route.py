"""``POST /api/chat/handoff``: what the route maps, refuses and passes through.

The route is deliberately thin; every decision lives in ``dashboard.handoff``.
What is pinned here is the seam between them: the body's fields reach the
chokepoint with the right defaults, a 400 refusal stays a 400, every other
refusal (the operator opt-in above all) is a 403, and a body that is not a JSON
object never reaches the chokepoint at all.

The handler is called directly with a minimal request stand-in, the way
``test_json_object_body_guard`` does: the owner middleware is not the subject.
Like every ``chat_api`` owner, the route runs on ``chat_handlers``' globals,
which is where the names it imports only for type checking are bound.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest import mock

import pytest
from aiohttp.streams import StreamReader
from aiohttp.test_utils import make_mocked_request

from kiro_crew import workflow_policy
from kiro_crew.dashboard import chat_handlers, handoff
from kiro_crew.dashboard.chat_api import handoff as route
from kiro_crew.dashboard.handlers import _shared as shared


def _req(payload, *, content_type: str = "application/json", raw: bytes | None = None):
    """A real ``web.Request`` whose body stream carries *payload* (or raw bytes)."""
    data = raw if raw is not None else json.dumps(payload).encode("utf-8")
    stream = StreamReader(mock.Mock(_reading_paused=False), 2**16, loop=asyncio.get_running_loop())
    stream.feed_data(data)
    stream.feed_eof()
    return make_mocked_request(
        "POST",
        "/api/chat/handoff",
        headers={"Content-Type": content_type, "Content-Length": str(len(data))},
        payload=stream,
        app={"state": SimpleNamespace(tag="state")},
    )


@pytest.fixture
def chokepoint(monkeypatch):
    """Replace ``start_handoff`` with a recorder; ``result`` / ``raises`` steer it."""
    box = SimpleNamespace(calls=[], result={"slot": "chat-1", "started": True}, raises=None)

    async def _start(state, **kwargs):
        box.calls.append((state, kwargs))
        if box.raises is not None:
            raise box.raises
        return box.result

    monkeypatch.setattr(handoff, "start_handoff", _start)
    return box


def test_the_route_runs_on_the_chat_facade_where_its_body_reader_is_bound():
    """The route imports ``read_bounded_json`` only for type checking; it resolves at
    run time because ``chat_handlers`` composes every owner onto its own globals."""
    assert route.api_chat_handoff.__globals__ is vars(chat_handlers)
    assert chat_handlers.read_bounded_json is shared.read_bounded_json


@pytest.mark.asyncio
async def test_a_full_body_reaches_the_chokepoint_field_for_field(chokepoint):
    req = _req(
        {
            "origin": "claude_code",
            "prompt": "finish the migration",
            "project": "/work/app",
            "agent": "builder",
            "model": "auto",
            "title": "Migration",
            "start": False,
        }
    )
    resp = await route.api_chat_handoff(req)
    assert resp.status == 200
    assert json.loads(resp.text) == chokepoint.result
    [(state, kwargs)] = chokepoint.calls
    assert state is req.app["state"]
    assert kwargs == {
        "origin": "claude_code",
        "prompt": "finish the migration",
        "project": "/work/app",
        "agent": "builder",
        "model": "auto",
        "title": "Migration",
        "start": False,
    }


@pytest.mark.asyncio
async def test_optional_fields_default_to_empty_and_the_turn_starts(chokepoint):
    await route.api_chat_handoff(_req({"origin": "codex", "prompt": "go"}))
    [(_, kwargs)] = chokepoint.calls
    assert kwargs == {
        "origin": "codex",
        "prompt": "go",
        "project": "",
        "agent": "",
        "model": "",
        "title": "",
        "start": True,
    }


@pytest.mark.asyncio
async def test_null_optional_fields_are_treated_as_empty(chokepoint):
    body = {"origin": "codex", "prompt": "go", "project": None, "agent": None}
    body.update(model=None, title=None)
    await route.api_chat_handoff(_req(body))
    [(_, kwargs)] = chokepoint.calls
    assert (kwargs["project"], kwargs["agent"], kwargs["model"], kwargs["title"]) == ("",) * 4


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, 1, "false", None, "no"])
async def test_only_a_literal_false_parks_the_session(chokepoint, value):
    await route.api_chat_handoff(_req({"origin": "codex", "prompt": "go", "start": value}))
    assert chokepoint.calls[0][1]["start"] is True


@pytest.mark.asyncio
async def test_missing_origin_and_prompt_are_passed_as_empty_for_the_chokepoint_to_refuse(
    chokepoint,
):
    await route.api_chat_handoff(_req({}))
    [(_, kwargs)] = chokepoint.calls
    assert kwargs["origin"] == "" and kwargs["prompt"] == ""


@pytest.mark.asyncio
async def test_a_bad_request_refusal_is_a_400_with_its_code(chokepoint):
    chokepoint.raises = handoff.HandoffRefused("empty_prompt", "prompt must be set", status=400)
    resp = await route.api_chat_handoff(_req({"origin": "codex", "prompt": " "}))
    assert resp.status == 400
    assert json.loads(resp.text) == {"error": "prompt must be set", "code": "empty_prompt"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 500, 409])
async def test_every_other_refusal_status_is_collapsed_to_403(chokepoint, status):
    chokepoint.raises = handoff.HandoffRefused("project_denied", "access denied", status=status)
    resp = await route.api_chat_handoff(_req({"origin": "codex", "prompt": "go"}))
    assert resp.status == 403
    assert json.loads(resp.text) == {"error": "access denied", "code": "project_denied"}


@pytest.mark.asyncio
async def test_the_default_policy_refuses_with_handoff_not_permitted(tmp_path, monkeypatch):
    """No stub: the keystone opt-in is off by default, so the real chokepoint refuses 403."""
    monkeypatch.setattr(workflow_policy, "workflow_policy_path", lambda: tmp_path / "wp.json")
    resp = await route.api_chat_handoff(_req({"origin": "claude_code", "prompt": "do it"}))
    assert resp.status == 403
    body = json.loads(resp.text)
    assert body["code"] == "handoff_not_permitted"
    assert "off" in body["error"]


@pytest.mark.asyncio
async def test_an_unknown_origin_is_a_400_before_the_policy_is_read(tmp_path, monkeypatch):
    def _unread():  # pragma: no cover - must not run
        raise AssertionError("the ceiling must not be read for a malformed request")

    monkeypatch.setattr(workflow_policy, "allow_external_handoff", _unread)
    resp = await route.api_chat_handoff(_req({"origin": "evil", "prompt": "do it"}))
    assert resp.status == 400
    assert json.loads(resp.text)["code"] == "unknown_origin"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [[], "text", 5, True, None])
async def test_a_body_that_is_not_an_object_is_a_400_and_starts_nothing(chokepoint, payload):
    resp = await route.api_chat_handoff(_req(payload))
    assert resp.status == 400
    assert json.loads(resp.text)["code"] == "body_not_object"
    assert chokepoint.calls == []


@pytest.mark.asyncio
async def test_an_unparseable_body_is_a_400_and_starts_nothing(chokepoint):
    resp = await route.api_chat_handoff(_req(None, raw=b"{not json"))
    assert resp.status == 400
    assert json.loads(resp.text)["code"] == "invalid_json"
    assert chokepoint.calls == []


@pytest.mark.asyncio
async def test_a_body_without_a_json_content_type_is_refused_and_starts_nothing(chokepoint):
    resp = await route.api_chat_handoff(
        _req({"origin": "codex", "prompt": "go"}, content_type="text/plain")
    )
    assert resp.status == 415
    assert chokepoint.calls == []


def test_the_route_is_registered_at_an_unstable_gated_access_row():
    from kiro_crew.dashboard.route_access import ROUTES

    row = ROUTES[("POST", "/api/chat/handoff")]
    assert row.action == "chat.handoff.start"


@pytest.mark.asyncio
async def test_an_oversized_body_is_refused_413_and_starts_nothing(chokepoint):
    huge = {"origin": "codex", "prompt": "x" * (shared._MAX_BODY_BYTES + 1)}
    resp = await route.api_chat_handoff(_req(huge))
    assert resp.status == 413
    assert json.loads(resp.text)["code"] == "payload_too_large"
    assert chokepoint.calls == []
