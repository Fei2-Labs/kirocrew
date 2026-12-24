"""A webhook source may be pinned to a Bot, and its turns run as that Bot.

The management routes take a Bot's name as ``agent``; the inbound route runs a
source pinned to a Bot on that Bot's own execution, refuses a body naming any other
agent, fails closed once the Bot is gone, and never lets an installed agent of the
same name change meaning. ``_bot_destination`` is driven through a real config.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from member_memory_helpers import forget_declared_stores, write_member_home
from webhooks_api_helpers import wired_fixture  # noqa: F401
from webhooks_api_helpers import _payload, _req

from kiro_crew import webhooks
from kiro_crew.dashboard.handlers import hooks as H

_CEO = SimpleNamespace(member_id="ceo", store="member-ceo", template_id="ceo-chat")


@pytest.fixture
def bots(monkeypatch):
    """``ceo`` is a Bot; ``oncall`` is also the name of a Bot, but an installed agent."""
    known = {"ceo": _CEO, "oncall": SimpleNamespace(member_id="oncall", store="member-oncall")}
    monkeypatch.setattr(H, "_bot_destination", lambda name: known.get(name))
    return known


def _deliver(raw: str, body: dict):
    return H.api_hooks_agent(
        _req("POST", "/api/hooks/agent", body, headers={"Authorization": f"Bearer {raw}"})
    )


async def _dispatched(raw: str, body: dict) -> tuple[int, AsyncMock]:
    run = AsyncMock()
    try:
        with patch.object(H, "_run_hook_agent", new=run):
            resp = await _deliver(raw, body)
            await asyncio.sleep(0)
    finally:
        H._hook_inflight_sessions.discard(body.get("sessionKey", ""))
        if H._hook_semaphore._value < H._HOOK_MAX_CONCURRENT:
            H._hook_semaphore.release()
    return resp.status, run


@pytest.mark.asyncio
async def test_the_owner_can_pin_a_source_to_a_bot_and_the_listing_names_the_bots(wired, bots):
    resp = await H.api_webhook_token_create(
        _req("POST", "/api/webhooks/tokens", {"label": "Secretary", "agent": "ceo"})
    )
    assert resp.status == 201, await _payload(resp)
    assert (await _payload(resp))["entry"]["agent"] == "ceo"

    gone = await H.api_webhook_token_create(
        _req("POST", "/api/webhooks/tokens", {"label": "Secretary", "agent": "nobody"})
    )
    assert gone.status == 400
    assert (await _payload(gone))["code"] == "destination_agent_unavailable"

    with patch.object(H, "_webhook_bots", lambda: [{"name": "ceo", "display_name": "CEO"}]):
        listed = await _payload(await H.api_webhooks(_req("GET", "/api/webhooks")))
    assert listed["bots"] == [{"name": "ceo", "display_name": "CEO"}]


@pytest.mark.asyncio
async def test_a_bot_pinned_source_runs_its_turn_as_that_bot(wired, bots):
    raw, _secret, _entry = webhooks.token_store().create("Secretary", False, agent="ceo")
    status, run = await _dispatched(raw, {"message": "go", "sessionKey": "hook:ceo-desk"})
    assert status == 200
    # No template override: the turn runs on the Bot's own execution.
    assert run.await_args.args[4] is None
    assert run.await_args.kwargs["execution_context"] is _CEO

    status, run = await _dispatched(
        raw, {"message": "go", "sessionKey": "hook:ceo-desk", "agent": "ceo"}
    )
    assert status == 200
    assert run.await_args.kwargs["execution_context"] is _CEO


@pytest.mark.asyncio
async def test_a_body_naming_another_agent_or_bot_is_refused(wired, bots):
    raw, _secret, _entry = webhooks.token_store().create("Secretary", False, agent="ceo")
    for other in ("kirocrew", "oncall"):
        resp = await _deliver(raw, {"message": "go", "agent": other})
        assert resp.status == 409
        assert (await _payload(resp))["code"] == "agent_conflict"


@pytest.mark.asyncio
async def test_a_deleted_bot_fails_closed(wired, bots):
    raw, _secret, _entry = webhooks.token_store().create("Secretary", False, agent="ceo")
    del bots["ceo"]
    resp = await _deliver(raw, {"message": "go"})
    assert resp.status == 409
    assert (await _payload(resp))["code"] == "destination_agent_unavailable"


@pytest.mark.asyncio
async def test_a_session_key_registered_to_another_identity_is_refused(wired, bots, monkeypatch):
    raw, _secret, _entry = webhooks.token_store().create("Secretary", False, agent="ceo")
    other = SimpleNamespace(member_id="cto", store="member-cto")
    monkeypatch.setattr(H, "_registered_hook_execution", lambda key: other)
    status, run = await _dispatched(raw, {"message": "go", "sessionKey": "hook:cto-report"})
    assert status == 409
    run.assert_not_awaited()
    assert "hook:cto-report" not in H._hook_inflight_sessions

    monkeypatch.setattr(H, "_registered_hook_execution", lambda key: _CEO)
    status, run = await _dispatched(raw, {"message": "go", "sessionKey": "hook:ceo-report"})
    assert status == 200


@pytest.mark.asyncio
async def test_an_installed_agent_of_the_same_name_keeps_its_pin(wired, bots):
    raw, _secret, _entry = webhooks.token_store().create("Pager", False, agent="oncall")
    status, run = await _dispatched(raw, {"message": "go", "sessionKey": "hook:pager"})
    assert status == 200
    assert run.await_args.args[4] == "oncall"
    assert run.await_args.kwargs["execution_context"] is not bots["oncall"]


def test_bot_destination_resolves_only_a_configured_bot(tmp_path, monkeypatch):
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    write_member_home(tmp_path, "ceo")
    forget_declared_stores(monkeypatch)
    from kiro_crew.dashboard.handlers.hooks_webhook_intake import _bot_destination, _webhook_bots

    execution = _bot_destination("ceo")
    assert execution is not None and execution.member_id == "ceo"
    assert _bot_destination("nobody") is None
    assert _bot_destination("default") is None
    assert [bot["name"] for bot in _webhook_bots()] == ["ceo"]
