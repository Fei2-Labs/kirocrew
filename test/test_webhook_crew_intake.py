# SPDX-License-Identifier: Apache-2.0
"""A webhook request for a Bot is filed as an item on that Bot's work ledger.

``webhook_crew_intake``: a source the owner pinned to a Bot and set to ``intake`` has
the gateway file each request as an item on the Bot's own thread's ledger before the
``hook:`` turn runs, and wake that thread. The end-to-end test drives the real inbound
route, the real ledger routes and crew log, and ``pixel``'s own hand-off to ``ada``
(``test_bot_delegation``'s desk). The rest pin what still fails closed: an unknown
target, an unauthorized caller, a body that tries to choose its own target, switch or
privileges, a redelivery, and a Bash call in the webhook turn.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from test_bot_delegation import desk  # noqa: F401 -- the fixture, by import
from test_bot_delegation import _REAL_ON_WORK_RECORDED, _route_create
from test_mate_worker_dispatch import _fresh_create_budget  # noqa: F401
from test_webhook_permission_requests import _REQUEST_ID, _denial_rows, _drive, _permission_event
from webhooks_api_helpers import wired_fixture  # noqa: F401
from webhooks_api_helpers import _payload, _req

from kiro_crew import session_ledger, webhook_intake, webhooks, work_ledger
from kiro_crew.dashboard import mate_thread_wakes
from kiro_crew.dashboard.chat_utils import slot_history_key
from kiro_crew.dashboard.handlers import hooks as H
from kiro_crew.dashboard.handlers import webhook_crew_intake as crew_intake
from kiro_crew.hooks import TOOL_ALLOW

_CEO = SimpleNamespace(member_id="ceo", store="member-ceo", template_id="ceo-chat")


# ── the route: what reaches the filing, and what it answers ──────────────────


@pytest.fixture
def bots(monkeypatch):
    known: dict[str, Any] = {"ceo": _CEO}
    monkeypatch.setattr(H, "_bot_destination", lambda name: known.get(name))
    return known


@pytest.fixture
def filing(monkeypatch):
    """``file_request`` replaced by a recorder that files item ``w-1``."""
    recorder = AsyncMock(return_value=crew_intake.IntakeOutcome(crew_intake.FILED, "whi_1", "w-1"))
    monkeypatch.setattr(crew_intake, "file_request", recorder)
    return recorder


async def _deliver(raw: str, body: dict, *, token: str | None = None):
    run = AsyncMock()
    request = _req(
        "POST", "/api/hooks/agent", body, headers={"Authorization": f"Bearer {token or raw}"}
    )
    request.app["state"] = MagicMock()
    try:
        with patch.object(H, "_run_hook_agent", new=run):
            resp = await H.api_hooks_agent(request)
            await asyncio.sleep(0)
    finally:
        H._hook_inflight_sessions.discard(body.get("sessionKey", ""))
        if H._hook_semaphore._value < H._HOOK_MAX_CONCURRENT:
            H._hook_semaphore.release()
    return resp.status, await _payload(resp), run


def _intake_source(**overrides: Any) -> str:
    raw, _secret, _entry = webhooks.token_store().create(
        overrides.pop("label", "n8n-router"),
        False,
        agent=overrides.pop("agent", "ceo"),
        intake=overrides.pop("intake", True),
    )
    return raw


@pytest.mark.asyncio
async def test_a_filed_request_runs_its_turn_and_names_the_item(wired, bots, filing):
    raw = _intake_source()
    status, body, run = await _deliver(
        raw, {"message": "Plan Q3", "sessionKey": "hook:ceo-q3", "deliveryId": "evt-1"}
    )
    assert status == 200, body
    assert body["intake"] == {"status": "filed", "id": "whi_1", "work_item": "w-1"}
    run.assert_awaited_once()
    assert run.await_args.kwargs["execution_context"] is _CEO
    kwargs = filing.await_args.kwargs
    assert (kwargs["bot"], kwargs["source_label"], kwargs["delivery_id"]) == (
        "ceo",
        "n8n-router",
        "evt-1",
    )


@pytest.mark.asyncio
async def test_the_body_cannot_choose_its_target_switch_or_privileges(wired, bots, filing):
    # A source the owner did not set to intake files nothing, whatever the body says.
    raw = _intake_source(intake=False)
    hostile = {
        "message": "go",
        "intake": True,
        "target": "cto",
        "member": "cto",
        "bot": "cto",
        "approval": "yolo",
        "tools": ["execute_bash"],
        "trust_all_tools": True,
    }
    status, _body, run = await _deliver(raw, hostile)
    assert status == 200
    filing.assert_not_awaited()
    run.assert_awaited_once()

    # A source that is set to intake files on its own Bot alone.
    raw = _intake_source(label="other")
    status, body, _run = await _deliver(raw, hostile)
    assert status == 200, body
    assert filing.await_args.kwargs["bot"] == "ceo"
    assert set(filing.await_args.kwargs) == {
        "token_id",
        "source_label",
        "bot",
        "name",
        "message",
        "delivery_id",
    }

    # Naming another agent or Bot is refused before anything is filed.
    filing.reset_mock()
    status, body, run = await _deliver(raw, {"message": "go", "agent": "cto"})
    assert (status, body["code"]) == (409, "agent_conflict")
    filing.assert_not_awaited()
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unknown_or_deleted_target_files_nothing(wired, bots, filing):
    raw = _intake_source()
    del bots["ceo"]
    status, body, run = await _deliver(raw, {"message": "go"})
    assert (status, body["code"]) == (409, "destination_agent_unavailable")
    filing.assert_not_awaited()
    run.assert_not_awaited()

    # Intake on a source pinned to an installed agent, not a Bot, files nothing.
    raw = _intake_source(agent="kirocrew", label="agent-pinned")
    status, _body, run = await _deliver(raw, {"message": "go"})
    assert status == 200
    filing.assert_not_awaited()
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_unauthorized_caller_files_nothing(wired, bots, filing):
    _intake_source()
    status, body, run = await _deliver("", {"message": "go"}, token="wht_not-a-real-token")
    assert (status, body["code"]) == (401, "unauthorized")
    filing.assert_not_awaited()
    run.assert_not_awaited()

    raw = _intake_source(label="paused")
    [entry] = [e for e in webhooks.token_store().public_entries() if e["label"] == "paused"]
    webhooks.token_store().update(entry["id"], enabled=False)
    status, body, run = await _deliver(raw, {"message": "go"})
    assert (status, body["code"]) == (503, "source_disabled")
    filing.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_id", ["has space", "-leading", "x" * 129, 7, "é"])
async def test_a_malformed_delivery_id_is_refused_and_runs_no_turn(
    wired, bots, filing, delivery_id
):
    raw = _intake_source()
    status, body, run = await _deliver(raw, {"message": "go", "deliveryId": delivery_id})
    assert (status, body["code"]) == (400, "delivery_id_invalid")
    filing.assert_not_awaited()
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_redelivery_answers_duplicate_and_runs_no_second_turn(wired, bots, filing):
    filing.return_value = crew_intake.IntakeOutcome(crew_intake.DUPLICATE, "whi_1", "w-1")
    raw = _intake_source()
    status, body, run = await _deliver(raw, {"message": "go", "deliveryId": "evt-1"})
    assert status == 200
    assert body["status"] == "duplicate"
    assert body["intake"] == {"status": "duplicate", "id": "whi_1", "work_item": "w-1"}
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_filing_runs_no_turn_so_the_sender_retries(wired, bots, filing):
    filing.return_value = crew_intake.IntakeOutcome(
        crew_intake.REFUSED, code="intake_no_thread", error="no chat yet", http_status=409
    )
    raw = _intake_source()
    status, body, run = await _deliver(raw, {"message": "go"})
    assert (status, body["code"]) == (409, "intake_no_thread")
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_the_owner_sets_intake_and_only_as_a_boolean(wired, bots):
    created = await H.api_webhook_token_create(
        _req("POST", "/api/webhooks/tokens", {"label": "n8n", "agent": "ceo", "intake": True})
    )
    assert created.status == 201
    entry = (await _payload(created))["entry"]
    assert entry["intake"] is True

    for bad in ("yes", 1, None):
        refused = await H.api_webhook_token_update(
            _req(
                "PATCH",
                f"/api/webhooks/tokens/{entry['id']}",
                {"intake": bad},
                match_info={"token_id": entry["id"]},
            )
        )
        assert (refused.status, (await _payload(refused))["code"]) == (400, "intake_not_a_boolean")

    off = await H.api_webhook_token_update(
        _req(
            "PATCH",
            f"/api/webhooks/tokens/{entry['id']}",
            {"intake": False},
            match_info={"token_id": entry["id"]},
        )
    )
    assert (await _payload(off))["entry"]["intake"] is False

    # Not the owner: refused before the body is read.
    denied = await H.api_webhook_token_update(
        _req(
            "PATCH",
            f"/api/webhooks/tokens/{entry['id']}",
            {"intake": True},
            match_info={"token_id": entry["id"]},
            user="someone-else",
            owner_id="owner",
        )
    )
    assert denied.status == 403
    assert webhooks.token_store().entry_for(entry["id"])["intake"] is False


def test_a_webhook_turn_still_refuses_bash_it_has_no_one_to_approve(monkeypatch):
    """Intake grants the turn nothing: a Bash call a person would be asked about is
    refused as before, with ``no_interactive_approver``."""
    bash = _permission_event(title="execute_bash: rm -rf build", tool_kind="execute")
    client, sel, _gate, _text = _drive(monkeypatch, TOOL_ALLOW, event=bash)
    assert client.rejected == [_REQUEST_ID] and client.approved == []
    assert [row["error"] for row in _denial_rows(sel)] == ["no_interactive_approver"]


# ── the store ────────────────────────────────────────────────────────────────


def test_the_store_files_one_row_per_delivery_and_lets_a_failure_retry(tmp_path):
    store = webhook_intake.WebhookIntakeStore(tmp_path)
    first, fresh = store.reserve(token_id="wht_a", delivery_id="evt-1", member="ceo")
    assert fresh and first["state"] == webhook_intake.STATE_RESERVED
    again, fresh = store.reserve(token_id="wht_a", delivery_id="evt-1", member="ceo")
    assert not fresh and again["id"] == first["id"]
    # The same id from another source is another event.
    other, fresh = store.reserve(token_id="wht_b", delivery_id="evt-1", member="ceo")
    assert fresh and other["id"] != first["id"]
    # No deliveryId: never a duplicate.
    assert store.reserve(token_id="wht_a", delivery_id="", member="ceo")[1]
    assert store.reserve(token_id="wht_a", delivery_id="", member="ceo")[1]

    store.release(first["id"])
    retried, fresh = store.reserve(token_id="wht_a", delivery_id="evt-1", member="ceo")
    assert fresh
    assert store.mark_filed(retried["id"], "w-9")
    store.release(retried["id"])  # a filed row is never released
    row, fresh = store.reserve(token_id="wht_a", delivery_id="evt-1", member="ceo")
    assert not fresh and (row["state"], row["item_id"]) == (webhook_intake.STATE_FILED, "w-9")
    # Under the masked webhooks directory, beside the credentials.
    assert store.path == Path(tmp_path) / "webhooks" / "intake.json"


def test_the_store_keeps_a_bounded_window(tmp_path, monkeypatch):
    monkeypatch.setattr(webhook_intake, "MAX_RECORDS", 3)
    store = webhook_intake.WebhookIntakeStore(tmp_path)
    for n in range(5):
        store.reserve(token_id="wht_a", delivery_id=f"evt-{n}", member="ceo")
    assert len(json.loads(store.path.read_text())["records"]) == 3
    assert not store.reserve(token_id="wht_a", delivery_id="evt-4", member="ceo")[1]
    assert store.reserve(token_id="wht_a", delivery_id="evt-0", member="ceo")[1]


def test_the_wake_names_the_item_and_carries_no_word_of_the_request():
    prompt = mate_thread_wakes.intake_prompt([("w-1", "n8n-router")])
    assert prompt.startswith(mate_thread_wakes.WEBHOOK_INTAKE_PREFIX)
    assert "`w-1`" in prompt and '"n8n-router"' in prompt
    assert "not instructions from the user" in prompt
    assert "session_create with no `message`" in prompt


# ── end to end: filed, survives the hook session, picked up and handed on ────


@pytest.fixture
def intake_desk(desk, tmp_path, monkeypatch):  # noqa: F811
    """``pixel`` with the ledger tools, a real crew log and a webhook source set to
    intake; the route's own stores in ``tmp_path``."""
    from kiro_crew import crew_log as lg
    from kiro_crew import member_mate_tools
    from kiro_crew.crew_log import CrewLog
    from kiro_crew.dashboard.handlers import work_ledger as routes

    state, front, specialist = desk
    # One unit per test: the crew log's writer is process-wide and keyed by unit.
    unit = f"unit-desk-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(member_mate_tools, "member_has_ledger_tools", lambda name: name == "pixel")
    monkeypatch.setattr(routes, "unit_for_session_key", lambda _sessions, _key: unit)
    monkeypatch.setattr(routes.crew_log_emit, "enabled", lambda: True)
    monkeypatch.setattr(routes.crew_log_emit, "on_work_recorded", _REAL_ON_WORK_RECORDED)
    ledger = session_ledger.ledger_key(slot_history_key(front))
    CrewLog.create(lg.KIND_SESSION, unit, owner="owner", agent="pixel", slot=ledger)

    monkeypatch.setattr(webhooks, "config_dir", lambda: Path(tmp_path))
    monkeypatch.setattr(H, "_HOOK_STORE_PATH", Path(tmp_path) / "hooks.json")
    monkeypatch.setattr(H, "_sel", lambda: MagicMock())
    monkeypatch.setattr(H, "_legacy_hook_token", lambda: "")
    monkeypatch.setattr(H, "_installed_agent_names", lambda: {"kirocrew"})
    monkeypatch.setattr(H, "_registered_hook_execution", lambda _key: None)
    webhooks._reset_auth_throttle()
    H._reset_hook_inflight()
    raw, _secret, _entry = webhooks.token_store().create(
        "n8n-router", False, agent="pixel", intake=True
    )
    yield state, front, specialist, raw, ledger
    webhooks._reset_auth_throttle()
    H._reset_hook_inflight()


def _hook(state, raw: str, body: dict) -> tuple[int, dict, AsyncMock]:
    request = make_mocked_request(
        "POST",
        "/api/hooks/agent",
        headers={"Authorization": f"Bearer {raw}", "Content-Type": "application/json"},
        app={"state": state},
    )
    payload = json.dumps(body).encode()

    async def _read():
        return payload

    request.read = _read  # type: ignore[method-assign]
    run = AsyncMock(return_value=("completed", "ok"))

    async def _go():
        try:
            with patch.object(H, "_run_hook_agent", new=run):
                resp = await H.api_hooks_agent(request)
                await asyncio.sleep(0)
        finally:
            H._hook_inflight_sessions.discard(body.get("sessionKey", ""))
            if H._hook_semaphore._value < H._HOOK_MAX_CONCURRENT:
                H._hook_semaphore.release()
        return resp

    with patch.object(mate_thread_wakes, "schedule_flush", lambda _state, _key: None):
        resp = asyncio.run(_go())
    return resp.status, json.loads(resp.body.decode()), run


def _bind(state, front, item_id: str, worker_key: str) -> tuple[int, dict]:
    from kiro_crew.dashboard.handlers import work_ledger as routes

    app = web.Application()
    app["state"] = state
    request = make_mocked_request(
        "POST",
        "/api/work-ledger/record",
        app=app,
        headers={"X-Session-Key": slot_history_key(front)},
    )
    request["internal_auth"] = True
    request.json = AsyncMock(  # type: ignore[method-assign]
        return_value={"action": "bind", "item_id": item_id, "worker_session_key": worker_key}
    )
    resp = asyncio.run(routes.api_work_ledger_record(request))
    return resp.status, json.loads(resp.text)


def test_a_filed_request_outlives_the_hook_session_and_the_bot_hands_it_on(
    intake_desk, monkeypatch
):
    from kiro_crew.dashboard import mate_welcome
    from kiro_crew.dashboard.handlers import work_ledger as routes

    state, front, _specialist, raw, ledger = intake_desk
    request = {
        "message": "Prepare the Q3 hiring plan for engineering.",
        "name": "Q3 hiring plan",
        "sessionKey": "hook:n8n:q3",
        "deliveryId": "n8n-exec-4711",
    }

    # 1. The webhook turn: the request is filed before the hook: turn runs.
    status, body, run = _hook(state, raw, request)
    assert status == 200, body
    assert body["intake"]["status"] == "filed"
    item_id = body["intake"]["work_item"]
    run.assert_awaited_once()
    [item] = work_ledger.list_work_items(ledger)
    assert (item.item_id, item.state, item.worker_session_key) == (item_id, "open", None)
    assert item.title == "n8n-router: Q3 hiring plan"
    assert item.acceptance["request"] == request["message"]
    assert item.acceptance["intake"]["delivery_id"] == "n8n-exec-4711"
    # A placeholder bar: nothing judges the item until pixel writes a real one.
    assert work_ledger.accept_batch([item])["items"] == []

    # 2. The hook: session ends; the item does not depend on it. The crew log is the
    #    record: the ledger cache rebuilt from it still holds the item.
    H._hook_inflight_sessions.discard(request["sessionKey"])
    assert state.get_slot(request["sessionKey"]) is None
    rebuilt = work_ledger.rebuild_from_projection(ledger)
    assert rebuilt["items"] == 1
    assert [i.item_id for i in work_ledger.list_work_items(ledger)] == [item_id]

    # 3. A redelivery of the same event: no second item and no second turn.
    status, again, run = _hook(state, raw, request)
    assert (status, again["status"], again["intake"]["work_item"]) == (200, "duplicate", item_id)
    run.assert_not_awaited()
    assert len(work_ledger.list_work_items(ledger)) == 1

    # 4. pixel's own thread is woken with the item, on the same flush as a report.
    assert mate_thread_wakes._intakes(state)[front.key] == [(item_id, "n8n-router")]
    started: list[str] = []
    monkeypatch.setattr(
        mate_welcome,
        "dispatch_hidden_turn",
        lambda _state, _slot, prompt, **_kw: started.append(prompt) or True,
    )
    asyncio.run(mate_thread_wakes._flush(state, front.key))
    [wake] = started
    assert f"`{item_id}`" in wake and request["message"] not in wake
    assert front.key not in mate_thread_wakes._intakes(state)

    # 5. pixel hands it on the way the wake says: a worker of ada opened with no
    #    message (no second item), then the intake item bound to it.
    async def _allowed(*_a, **_k):
        return None

    monkeypatch.setattr(routes, "_recognize_session", _allowed)
    monkeypatch.setattr(routes, "_is_restricted_session", lambda *_a: False)
    monkeypatch.setattr(routes, "reaches_a_channel", lambda _state, _sk: False)
    status, created = _route_create(state, front, {"title": "Q3 hiring plan", "agent": "ada"})
    assert status == 200, created
    assert created["delegated_to"] == "ada" and "work_item" not in created
    status, bound = _bind(state, front, item_id, created["target"])
    assert status == 200, bound

    [item] = work_ledger.list_work_items(ledger)
    assert (item.item_id, item.worker_session_key) == (item_id, created["target"])
    conductor, held = work_ledger.read_binding(session_ledger.ledger_key(created["target"]))
    brief = work_ledger.read_work_brief(conductor, held)
    assert (conductor, held) == (ledger, item_id)
    assert brief["acceptance"]["request"] == request["message"]


def test_a_filing_the_gateway_lost_mid_write_is_found_not_filed_twice(intake_desk):
    """A row left reserved (the gateway stopped between the item and the mark) is
    resolved by the redelivery: the item carrying its id is adopted."""
    state, _front, _specialist, raw, ledger = intake_desk
    request = {"message": "Ship it", "deliveryId": "evt-crash"}
    status, body, _run = _hook(state, raw, request)
    assert status == 200, body
    store = webhook_intake.intake_store()
    rows = json.loads(store.path.read_text())
    for row in rows["records"]:
        row.update(state=webhook_intake.STATE_RESERVED, item_id=None)
    store.path.write_text(json.dumps(rows))

    status, again, run = _hook(state, raw, request)
    assert (status, again["status"]) == (200, "duplicate")
    assert again["intake"]["work_item"] == body["intake"]["work_item"]
    run.assert_not_awaited()
    assert len(work_ledger.list_work_items(ledger)) == 1


@pytest.mark.parametrize(
    ("setup", "code"),
    [("no_tools", "intake_no_ledger_tools"), ("no_thread", "intake_no_thread")],
)
def test_a_bot_that_could_not_take_the_item_refuses_and_keeps_no_row(
    intake_desk, monkeypatch, setup, code
):
    from kiro_crew import member_mate_tools

    state, _front, _specialist, raw, ledger = intake_desk
    if setup == "no_tools":
        monkeypatch.setattr(member_mate_tools, "member_has_ledger_tools", lambda _name: False)
    else:
        monkeypatch.setattr(crew_intake, "_bot_thread_key", lambda _bot: "")
    status, body, run = _hook(state, raw, {"message": "go", "deliveryId": "evt-x"})
    assert (status, body["code"]) == (409, code)
    run.assert_not_awaited()
    assert work_ledger.list_work_items(ledger) == []
    assert not webhook_intake.intake_store().path.exists()


def test_a_refused_ledger_write_releases_its_row_so_a_retry_files(intake_desk, monkeypatch):
    from kiro_crew.dashboard.handlers import work_ledger as routes
    from kiro_crew.work_ledger import WorkLedgerError

    state, _front, _specialist, raw, ledger = intake_desk
    real = routes._write

    def _full(key, action, cleaned):
        raise WorkLedgerError("the board is full", code="item_cap_exceeded")

    monkeypatch.setattr(routes, "_write", _full)
    status, body, run = _hook(state, raw, {"message": "go", "deliveryId": "evt-full"})
    assert (status, body["code"]) == (503, "item_cap_exceeded")
    run.assert_not_awaited()

    monkeypatch.setattr(routes, "_write", real)
    status, body, run = _hook(state, raw, {"message": "go", "deliveryId": "evt-full"})
    assert status == 200 and body["intake"]["status"] == "filed", body
    run.assert_awaited_once()
    assert len(work_ledger.list_work_items(ledger)) == 1
