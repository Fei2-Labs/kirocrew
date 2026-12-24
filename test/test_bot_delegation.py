# SPDX-License-Identifier: Apache-2.0
"""A front-desk Bot hands a task to a Bot its owner listed (``delegates_to``).

``rfc-bot-delegates-to-specialist-bots.md``. ``pixel`` lists ``ada``. ``pixel``'s
``session_create`` naming ``ada`` opens ``ada``'s own worker -- created by ``ada``'s
thread, on ``ada``'s memory and identity -- and hands it to ``pixel``, which then
reaches it for the verbs that run a session and gets its reports. Driven through the
real config, resolver, ``create_session`` and create route.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock

import pytest
from chat_test_helpers import _make_state
from member_memory_helpers import forget_declared_stores, write_member_home
from test_mate_worker_dispatch import _fresh_create_budget  # noqa: F401

from kiro_crew.config import loader
from kiro_crew.crew_log import emit as crew_log_emit
from kiro_crew.dashboard import bot_delegation
from kiro_crew.dashboard import session_control as sc
from kiro_crew.dashboard import session_managers
from kiro_crew.dashboard.chat_utils import slot_history_key
from kiro_crew.dashboard.handlers import session_control as handlers_sc
from kiro_crew.dashboard.mate_thread_wakes import (
    closed_handing_desks,
    handed_out,
    handing_desk,
    reporting_creator,
)
from kiro_crew.mate_worker import MATE_CONDUCTOR_AGENT, MATE_WORKER_AGENT

#: Bound before any fixture stubs it, so one test can append for real.
_REAL_ON_WORK_RECORDED = crew_log_emit.on_work_recorded


def _write_config(tmp_path, mutate=None):
    config = write_member_home(tmp_path, "pixel", "ada")
    config["workspaces"] = {"default": {"dir": "workspace"}, "team": {"dir": "workspace-team"}}
    for name in ("pixel", "ada"):
        config["agents"][name]["workspace"] = "team"
        config["agents"][name]["kiro_agent"] = name
    config["agents"]["pixel"]["delegates_to"] = ["ada"]
    if mutate is not None:
        mutate(config)
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    loader._invalidate_config_cache()


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """``pixel`` (the front desk) lists ``ada``; one workspace, both threads open."""
    from kiro_crew import members
    from kiro_crew.config.loader import KiroCrewConfig
    from kiro_crew.dashboard.handlers.members_thread import _member_thread_slot
    from kiro_crew.execution_context import bind_session_execution, resolve_member_execution
    from kiro_crew.history import ConversationLog

    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    _write_config(tmp_path)
    for directory in ("workspace", "workspace-team"):
        (tmp_path / directory).mkdir(exist_ok=True)
    forget_declared_stores(monkeypatch)
    monkeypatch.setattr(
        loader,
        "_MATERIALIZED_AGENTS",
        frozenset({MATE_WORKER_AGENT, MATE_CONDUCTOR_AGENT, "pixel", "ada"}),
    )
    monkeypatch.setattr(loader, "_MATERIALIZED_MATE_ONLY", frozenset({"pixel", "ada"}))
    monkeypatch.setattr(loader, "_MATERIALIZED_AGENTS_READY", True)
    monkeypatch.setattr(sc, "session_control_enabled", lambda: True)
    monkeypatch.setattr(sc, "member_dispatch_enabled", lambda: True)

    state = _make_state(tmp_path)
    state.conversation_log = ConversationLog()
    cfg = KiroCrewConfig.load()
    threads = {}
    for name in ("pixel", "ada"):
        slug = members.member_slug(name, cfg)
        key, store = _member_thread_slot(cfg, name, slug)
        thread = state.get_or_create_slot(key, mode="member")
        thread.workspace = "team"
        thread.agent = name
        execution = resolve_member_execution(cfg, name)
        thread.memory_store = execution.store.legacy_name
        bind_session_execution(slot_history_key(thread), execution, vouch=True)
        members.write_dm_binding(slug, member=name, slot_key=key, memory_store=store)
        threads[name] = thread
    return state, threads["pixel"], threads["ada"]


def _asked(**overrides):
    asked = {
        "agent": "ada",
        "agent_kind": "",
        "folder_id": "",
        "folder_inherited": False,
        "model": "",
        "reasoning_effort": None,
        "autocompact_pct": None,
        "caller_fenced": True,
        "backend": None,
        "trigger_skills": None,
        "context_withheld": frozenset(),
    }
    asked.update(overrides)
    return asked


def _resolve(state, caller, **overrides):
    return asyncio.run(bot_delegation.resolve(state, slot_history_key(caller), _asked(**overrides)))


def _request(state, caller, body: dict):
    request = MagicMock()
    request.app = {"state": state}
    request.path = "/api/session-control/create"
    request.method = "POST"
    request.headers = {"X-Session-Key": slot_history_key(caller)}
    request.get = lambda key, default=None: (
        True if key in ("internal_auth", "peer_verified") else default
    )

    async def _json():
        return body

    request.json = _json
    return request


def _route_create(state, caller, body: dict) -> tuple[int, dict]:
    resp = asyncio.run(handlers_sc.api_session_control_create(_request(state, caller, body)))
    return resp.status, json.loads(resp.body.decode())


def _hand_off(state, front) -> dict:
    status, created = _route_create(state, front, {"title": "draw the logo", "agent": "ada"})
    assert status == 200, created
    return created


def test_the_desk_opens_the_listed_bots_own_worker(desk):
    from kiro_crew.execution_context import read_session_execution

    state, front, specialist = desk
    created = _hand_off(state, front)

    assert created["delegated_to"] == "ada"
    assert created["manager"] == front.key
    worker = state.get_slot(created["target"])
    assert worker is not None
    # Ada's own worker: created by ada's thread, on ada's workspace, memory and
    # identity, exactly as ada's own dispatch opens one.
    assert worker.agent == MATE_WORKER_AGENT
    assert worker._created_by == specialist.key
    assert worker.workspace == "team"
    execution = read_session_execution(slot_history_key(worker), required=True)
    assert execution.member_id == "ada"
    assert execution.template_id == MATE_WORKER_AGENT
    # Handed to the desk, which now manages it and tracks it in its own ledger.
    assert session_managers.holder(worker) == front.key
    assert session_managers.bind_holder(worker) == front.key


def test_the_desk_runs_the_worker_but_cannot_retune_it(desk):
    state, front, _specialist = desk
    worker = state.get_slot(_hand_off(state, front)["target"])

    for operation in ("send", "read", "summary", "stop", "close"):
        reached = sc.authorize_target(
            state,
            caller_session_key=slot_history_key(front),
            target=worker.key,
            operation=operation,
            precomputed_ownership_fenced=True,
        )
        assert reached is worker
    # The verbs that act for the creator stay with ada's thread.
    with pytest.raises(sc.SessionControlError) as refused:
        sc.authorize_target(
            state,
            caller_session_key=slot_history_key(front),
            target=worker.key,
            operation="set_model",
            precomputed_ownership_fenced=True,
        )
    assert refused.value.code == "not_creator"


def test_the_workers_report_goes_to_the_desk(desk):
    state, front, _specialist = desk
    worker = state.get_slot(_hand_off(state, front)["target"])

    assert reporting_creator(state, worker) is front
    # The specialist's Sessions list names the desk the worker was handed to.
    assert handing_desk(state, worker) == "pixel"
    # Once closed, the record alone still names it; a worker no desk manages does not.
    assert closed_handing_desks([worker.key, "chat-unknown"]) == {worker.key: "pixel"}
    # The desk's side: it handed this worker to ada.
    assert handed_out(state, front.key) == {worker.key: "ada"}
    assert handed_out(state, _specialist.key) == {}
    # A desk that is not open gets nothing, and the report does not fall back to the
    # Bot that did not ask for the work.
    state._slots.pop(front.key)
    assert reporting_creator(state, worker) is None


def test_a_bots_own_worker_still_reports_to_its_own_thread(desk):
    state, _front, specialist = desk
    created = asyncio.run(
        sc.create_session(state, caller_session_key=slot_history_key(specialist), title="own")
    )
    worker = state.get_slot(created["target"])
    assert session_managers.holder(worker) == specialist.key
    assert reporting_creator(state, worker) is specialist
    # No desk follows a Bot's own worker.
    assert handing_desk(state, worker) == ""


@pytest.mark.parametrize(
    "field, value, argument",
    [
        ("model", "some-model", "model"),
        ("reasoning_effort", "high", "reasoning_effort"),
        ("backend", "kiro", "backend"),
        # Named by the session_create argument the desk passed, not the route field.
        ("folder_id", "folder-1", "folder"),
    ],
)
def test_the_desk_cannot_set_what_the_owner_set_on_the_bot(desk, field, value, argument):
    state, front, _specialist = desk
    before = set(state._slots)
    with pytest.raises(sc.SessionControlError) as refused:
        _resolve(state, front, **{field: value})
    assert refused.value.code == "delegate_pin_locked"
    assert f"its own {argument}," in refused.value.message
    assert set(state._slots) == before


def test_a_folder_inherited_from_the_desk_is_not_a_pick(desk):
    state, front, specialist = desk
    delegation = _resolve(state, front, folder_id="folder-1", folder_inherited=True)
    assert delegation == bot_delegation.Delegation(front.key, "ada", specialist.key)


def test_a_model_pick_is_refused_at_the_route_and_opens_nothing(desk):
    state, front, _specialist = desk
    before = set(state._slots)
    status, body = _route_create(state, front, {"agent": "ada", "model": "some-model"})
    assert status == 400
    assert body["code"] == "delegate_pin_locked"
    assert set(state._slots) == before


@pytest.mark.parametrize(
    "overrides",
    [
        # A template that shares the Bot's name is a template, not a hand-off.
        {"agent_kind": "template"},
        # The desk's own name is its own worker.
        {"agent": "pixel"},
        # No agent at all is its own worker too.
        {"agent": ""},
        # A Bot the owner did not list keeps the ordinary resolution.
        {"agent": "reviewer"},
    ],
)
def test_anything_else_is_an_ordinary_create(desk, overrides):
    state, front, _specialist = desk
    assert _resolve(state, front, **overrides) is None


def test_only_a_bots_own_thread_hands_on(desk):
    state, front, _specialist = desk
    worker = state.get_slot(_hand_off(state, front)["target"])
    # Ada's worker naming ada is not a front desk handing on.
    assert _resolve(state, worker) is None


def test_an_unlisted_bot_is_not_handed_the_task(desk, tmp_path):
    state, front, _specialist = desk
    _write_config(tmp_path, lambda config: config["agents"]["pixel"].pop("delegates_to"))
    assert _resolve(state, front) is None


def test_a_listed_name_that_is_no_longer_a_bot_is_refused(desk, tmp_path):
    state, front, _specialist = desk
    _write_config(
        tmp_path, lambda config: config["agents"]["pixel"].update(delegates_to=["ada", "ghost"])
    )
    with pytest.raises(sc.SessionControlError) as refused:
        _resolve(state, front, agent="ghost")
    assert refused.value.code == "delegate_not_found"


def test_a_bot_with_no_thread_is_refused(desk):
    from kiro_crew import members
    from kiro_crew.members_parts.dm_bindings import dm_binding_path

    state, front, _specialist = desk
    dm_binding_path(members.member_slug("ada")).unlink()
    with pytest.raises(sc.SessionControlError) as refused:
        _resolve(state, front)
    assert refused.value.code == "delegate_no_thread"


def _edit_config(tmp_path, mutate):
    path = tmp_path / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    mutate(config)
    path.write_text(json.dumps(config), encoding="utf-8")
    loader._invalidate_config_cache()


def _authorize(state, caller, target, operation):
    return sc.authorize_target(
        state,
        caller_session_key=slot_history_key(caller),
        target=target,
        operation=operation,
        precomputed_ownership_fenced=True,
    )


def test_the_desk_follows_a_bot_that_works_in_its_own_workspace(desk, tmp_path):
    """Every Bot gets a workspace of its own by default; the worker runs in the listed
    Bot's, and the desk still runs it there. Nothing else crosses the wall."""
    state, front, specialist = desk
    (tmp_path / "workspace-ada").mkdir()

    def own_workspace(config):
        config["workspaces"]["ada-ws"] = {"dir": "workspace-ada"}
        config["agents"]["ada"]["workspace"] = "ada-ws"

    _edit_config(tmp_path, own_workspace)
    specialist.workspace = "ada-ws"
    worker = state.get_slot(_hand_off(state, front)["target"])

    assert worker.workspace == "ada-ws"
    for operation in ("send", "read", "summary", "stop", "close"):
        assert _authorize(state, front, worker.key, operation) is worker
    # The creator's verbs stay behind the wall, and so does the listed Bot's own thread.
    for target, operation in ((worker.key, "set_model"), (specialist.key, "read")):
        with pytest.raises(sc.SessionControlError) as refused:
            _authorize(state, front, target, operation)
        assert refused.value.code == "workspace_mismatch"
    # A title the desk names resolves to the worker it runs there.
    from kiro_crew.dashboard.session_control_parts.target_authorization import (
        _broadcast_resolution_slots,
    )

    reachable = _broadcast_resolution_slots(
        state, caller_key=front.key, caller_slot=front, ownership_fenced=True
    )
    assert worker in reachable and specialist not in reachable


def test_the_desk_may_bind_a_worker_it_was_handed_in_the_listed_bots_workspace(desk, tmp_path):
    """The hand-off gives the desk the right to bind the worker to its own work-ledger
    item; the worker runs in the listed Bot's workspace, and the bind is admitted."""
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request

    from kiro_crew.dashboard.chat_utils import effective_session_key
    from kiro_crew.dashboard.handlers.work_ledger_conductor import _refuse_unowned_worker

    state, front, specialist = desk
    (tmp_path / "workspace-ada").mkdir()

    def own_workspace(config):
        config["workspaces"]["ada-ws"] = {"dir": "workspace-ada"}
        config["agents"]["ada"]["workspace"] = "ada-ws"

    _edit_config(tmp_path, own_workspace)
    specialist.workspace = "ada-ws"
    worker = state.get_slot(_hand_off(state, front)["target"])
    assert worker.workspace != front.workspace

    app = web.Application()
    app["state"] = state
    request = make_mocked_request("POST", "/api/work-ledger/record", app=app)
    assert _refuse_unowned_worker(request, effective_session_key(front), worker.key) is None
    # The listed Bot's own thread created it but handed the bind right on.
    refused = _refuse_unowned_worker(request, effective_session_key(specialist), worker.key)
    assert refused is not None and refused.status == 403


class TestDelegatedReach:
    """The workspace waiver holds for a Bot's thread on a session handed to it, only."""

    def _slots(self, monkeypatch, *, manager="desk-key", creator="spec-key", mode=None):
        from types import SimpleNamespace

        from kiro_crew import members

        caller = SimpleNamespace(
            key="desk-key", agent="pixel", mode=mode or members.DM_SLOT_MODE, executor=""
        )
        target = SimpleNamespace(key="worker-key", _created_by=creator, _tab_id="t")
        monkeypatch.setattr(session_managers, "holder", lambda slot: manager)
        return caller, target

    def _reach(self, caller, target, operation="send"):
        from kiro_crew.dashboard.session_control_parts.caller_access import _delegated_reach

        return _delegated_reach(caller, target, caller.key, operation)

    def test_a_bots_thread_reaches_a_session_handed_to_it(self, monkeypatch):
        assert self._reach(*self._slots(monkeypatch))

    def test_only_the_verbs_a_handoff_moves(self, monkeypatch):
        assert not self._reach(*self._slots(monkeypatch), operation="set_model")

    def test_not_a_session_it_does_not_manage(self, monkeypatch):
        assert not self._reach(*self._slots(monkeypatch, manager="someone-else"))

    def test_not_a_session_it_created(self, monkeypatch):
        assert not self._reach(*self._slots(monkeypatch, creator="desk-key"))

    def test_not_an_unowned_session(self, monkeypatch):
        assert not self._reach(*self._slots(monkeypatch, creator=""))

    def test_not_a_caller_that_is_not_a_bots_thread(self, monkeypatch):
        assert not self._reach(*self._slots(monkeypatch, mode="chat"))


@pytest.mark.parametrize(
    ("caller", "overrides", "reason"),
    [
        (1, {"agent": ""}, "names no agent"),
        (1, {"agent_kind": "template"}, "or an agent_kind"),
        (0, {}, "not a Bot's own thread"),
        (1, {"agent": "pixel"}, "the caller is that Bot"),
        (2, {"agent": "pixel"}, "delegates_to list"),
    ],
)
def test_an_ordinary_create_logs_why_it_is_no_hand_off(desk, caplog, caller, overrides, reason):
    state = desk[0]
    slot = desk[caller] if caller else state.get_or_create_slot("chat-plain")
    with caplog.at_level("INFO", logger=bot_delegation.__name__):
        assert _resolve(state, slot, **overrides) is None
    assert reason in caplog.text


def test_a_dry_run_previews_the_bots_worker_and_hands_nothing(desk):
    state, front, _specialist = desk
    before = set(state._slots)
    status, body = _route_create(state, front, {"agent": "ada", "dry_run": True})
    assert status == 200, body
    assert body["delegated_to"] == "ada"
    assert "manager" not in body
    assert set(state._slots) == before
    assert session_managers.load() == {}


def test_a_desk_on_a_harness_that_keeps_its_shell_hands_nothing_on(desk, monkeypatch):
    """A list that outlived a harness switch: the desk could still do the work, so the
    hand-off is refused and nothing is created (``bot_desk_tools``)."""
    from kiro_crew import bot_desk_tools

    state, front, _specialist = desk
    monkeypatch.setattr(bot_desk_tools, "bot_backend", lambda cfg, name: "codex")
    before = set(state._slots)
    with pytest.raises(sc.SessionControlError) as refused:
        _resolve(state, front)
    assert refused.value.code == "delegate_desk_harness"
    assert refused.value.status == 409
    assert set(state._slots) == before


def _decided(monkeypatch, *, pick="ada", p=0.9, fits=0.9, answered=True):
    """Stand in for the decision model: ``bot.route`` answers *pick* with *p* and *fits*."""
    from kiro_crew.decisions.points import bot_route
    from kiro_crew.decisions.types import Answer

    asked: list = []
    recorded: list = []

    async def _decide(point, state, questions, **kwargs):
        asked.append((point, state, [q.id for q in questions], kwargs.get("session_key")))
        if not answered:
            return None
        return {
            "pick": Answer("pick", pick, p),
            "fits": Answer("fits", fits, max(fits, 1 - fits)),
        }

    monkeypatch.setattr(bot_route.core, "decide", _decide)
    monkeypatch.setattr(bot_route, "record_outcome", lambda key, decided: recorded.append(decided))
    return asked, recorded


def test_auto_hands_the_task_to_the_bot_the_model_picks(desk, monkeypatch):
    state, front, specialist = desk
    asked, recorded = _decided(monkeypatch)
    delegation = asyncio.run(
        bot_delegation.resolve(
            state, slot_history_key(front), _asked(agent="auto"), task=("Logo", "Draw a logo")
        )
    )
    assert delegation is not None and delegation.bot == "ada"
    assert delegation.thread_key == specialist.key
    point, sent, questions, session_key = asked[0]
    assert point == "bot.route" and questions == ["pick", "fits"]
    assert sent["task"] == "Logo\n\nDraw a logo"
    assert [entry["name"] for entry in sent["roster"]] == ["ada"]
    assert session_key == front.key
    assert recorded and recorded[0].routed


@pytest.mark.parametrize(
    "p, fits",
    [(0.4, 0.9), (0.9, 0.2)],
    ids=["unsure-which", "none-fits"],
)
def test_auto_below_the_thresholds_asks_the_desk_to_name_one(desk, monkeypatch, p, fits):
    state, front, _specialist = desk
    _asked_, recorded = _decided(monkeypatch, p=p, fits=fits)
    before = set(state._slots)
    with pytest.raises(sc.SessionControlError) as refused:
        _resolve(state, front, agent="auto")
    assert refused.value.code == "route_unsure"
    assert "best guess: ada" in refused.value.message and "ada" in refused.value.message
    assert recorded and not recorded[0].routed
    assert set(state._slots) == before


def test_auto_without_an_answer_is_unavailable(desk, monkeypatch):
    state, front, _specialist = desk
    _asked_, recorded = _decided(monkeypatch, answered=False)
    with pytest.raises(sc.SessionControlError) as refused:
        _resolve(state, front, agent="auto")
    assert refused.value.code == "route_unavailable"
    assert "ada" in refused.value.message
    assert recorded == []


def test_auto_from_a_bot_with_no_list_is_an_ordinary_create(desk, monkeypatch, tmp_path):
    state, front, _specialist = desk
    _write_config(tmp_path, lambda c: c["agents"]["pixel"].update(delegates_to=[]))
    asked, _recorded = _decided(monkeypatch)
    assert _resolve(state, front, agent="auto") is None
    assert asked == []


def test_auto_asks_nothing_when_the_create_would_be_refused(desk, monkeypatch):
    """A locked field or a desk on a harness that keeps its shell is refused before
    the decision model is asked."""
    from kiro_crew import bot_desk_tools

    state, front, _specialist = desk
    asked, _recorded = _decided(monkeypatch)
    with pytest.raises(sc.SessionControlError) as refused:
        _resolve(state, front, agent="auto", model="some-model")
    assert refused.value.code == "delegate_pin_locked"
    monkeypatch.setattr(bot_desk_tools, "bot_backend", lambda cfg, name: "codex")
    with pytest.raises(sc.SessionControlError) as refused:
        _resolve(state, front, agent="auto")
    assert refused.value.code == "delegate_desk_harness"
    assert asked == []


# ── the desk's work ledger ───────────────────────────────────────────────────


@pytest.fixture
def tracked(desk, monkeypatch):
    """:func:`desk` with the ledger tools mounted, a crew-log unit and a stubbed
    delivery that notes what the worker was bound to when its message arrived."""
    from kiro_crew import member_mate_tools, session_ledger, work_ledger
    from kiro_crew.dashboard.handlers import work_ledger as routes

    state, front, _specialist = desk
    seen = {"recorded": [], "bound_at_delivery": None}
    monkeypatch.setattr(member_mate_tools, "member_has_ledger_tools", lambda name: name == "pixel")
    monkeypatch.setattr(routes, "unit_for_session_key", lambda _sessions, _key: "unit-desk")
    monkeypatch.setattr(routes.crew_log_emit, "enabled", lambda: True)
    monkeypatch.setattr(
        routes.crew_log_emit,
        "on_work_recorded",
        lambda _unit, entry: seen["recorded"].append(entry["action"]) or True,
    )

    async def _deliver(_state, *, target, **_kw):
        seen["bound_at_delivery"] = work_ledger.read_binding(session_ledger.ledger_key(target))
        return {"started": True}

    async def _allowed(*_a, **_k):
        return None

    monkeypatch.setattr(sc, "send_to_target", _deliver)
    monkeypatch.setattr(handlers_sc, "_refuse_unprompted_seed", _allowed)
    return state, front, seen


def _desk_items(front):
    from kiro_crew import session_ledger, work_ledger

    return work_ledger.list_work_items(session_ledger.ledger_key(slot_history_key(front)))


def test_a_task_handed_on_in_its_message_is_an_item_bound_before_the_worker_starts(tracked):
    state, front, seen = tracked
    status, body = _route_create(
        state, front, {"title": "Draw the logo", "agent": "ada", "message": "Draw it in blue."}
    )
    assert status == 200, body
    [item] = _desk_items(front)
    assert body["work_item"] == item.item_id
    assert (item.title, item.state, item.worker_session_key) == (
        "Draw the logo",
        "open",
        body["target"],
    )
    assert seen["bound_at_delivery"][1] == item.item_id
    assert seen["recorded"] == ["create", "bind"]
    # A placeholder bar: nothing judges the item until the desk writes a real one.
    from kiro_crew import work_ledger

    assert work_ledger.accept_batch([item])["items"] == []


def test_without_a_title_the_item_is_named_by_the_message(tracked):
    state, front, _seen = tracked
    status, body = _route_create(state, front, {"agent": "ada", "message": "Draw\nit " + "x" * 400})
    assert status == 200, body
    [item] = _desk_items(front)
    assert item.title.startswith("Draw it x") and len(item.title) == 200


def test_a_hand_off_without_its_message_leaves_the_item_to_the_desk(tracked):
    state, front, _seen = tracked
    body = _hand_off(state, front)
    assert "work_item" not in body and "work_item_error" not in body
    assert _desk_items(front) == []


def test_a_desk_without_the_ledger_tools_gets_no_item_it_could_not_close(tracked, monkeypatch):
    from kiro_crew import member_mate_tools

    state, front, _seen = tracked
    monkeypatch.setattr(member_mate_tools, "member_has_ledger_tools", lambda _name: False)
    status, body = _route_create(state, front, {"agent": "ada", "message": "Draw it."})
    assert status == 200 and body["delivery"] == {"started": True}
    assert "work_item" not in body and "work_item_error" not in body
    assert _desk_items(front) == []


@pytest.mark.parametrize("fails_on", ["create", "bind"])
def test_a_task_that_cannot_be_tracked_is_still_handed_on_and_says_so(
    tracked, monkeypatch, fails_on
):
    from kiro_crew.dashboard.handlers import work_ledger as routes
    from kiro_crew.work_ledger import WorkLedgerError

    state, front, _seen = tracked
    real = routes._write

    def _write(key, action, cleaned):
        if action == fails_on:
            raise WorkLedgerError("the board is full", code="item_cap_exceeded")
        return real(key, action, cleaned)

    monkeypatch.setattr(routes, "_write", _write)
    status, body = _route_create(state, front, {"agent": "ada", "message": "Draw it."})
    assert status == 200, body
    assert body["delivery"] == {"started": True}
    assert "work_item" not in body
    assert body["work_item_error"]["code"] == "item_cap_exceeded"
    # An item whose worker was not bound does not stay open as work in flight.
    assert [item.state for item in _desk_items(front)] == (
        ["abandoned"] if fails_on == "bind" else []
    )


def test_the_tracked_task_reaches_the_crew_log_the_worker_and_the_desks_board(tracked, monkeypatch):
    """No stubbed append: the entries land in the desk's own log, the worker's brief
    answers the item, and the Crew API lists it open on a board the desk leads."""
    from kiro_crew import crew_log as lg
    from kiro_crew import session_ledger, work_ledger
    from kiro_crew.crew_log import CrewLog
    from kiro_crew.dashboard import crew_api_boards as boards
    from kiro_crew.dashboard.handlers import work_ledger as routes

    state, front, _seen = tracked
    slot = session_ledger.ledger_key(slot_history_key(front))
    CrewLog.create(lg.KIND_SESSION, "unit-desk", owner="owner", agent="pixel", slot=slot)

    # ``tracked`` stubs the append on the module; this puts the real one back.
    monkeypatch.setattr(routes.crew_log_emit, "on_work_recorded", _REAL_ON_WORK_RECORDED)
    status, body = _route_create(
        state, front, {"title": "Draw the logo", "agent": "ada", "message": "Draw it in blue."}
    )
    assert status == 200 and "work_item_error" not in body, body

    text = "".join(
        path.read_text(encoding="utf-8")
        for path in (work_ledger._work_ledger_root().parent / "crew-log").rglob("*.jsonl")
    )
    assert body["work_item"] in text
    conductor, item_id = work_ledger.read_binding(session_ledger.ledger_key(body["target"]))
    brief = work_ledger.read_work_brief(conductor, item_id)
    assert (conductor, brief["title"]) == (slot, "Draw the logo")
    assert "first message" in brief["acceptance"]["note"]

    [board] = boards._list_boards(None, None, 100)[0]
    assert (board["lead"], board["items"]["open"]) == ("pixel", 1)
    [row] = boards._list_items(None, board["id"], "open", None, 100)[0]
    assert (row["id"], row["worker"]) == (item_id, "ada")
