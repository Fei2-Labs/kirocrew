# SPDX-License-Identifier: Apache-2.0
"""Scoped Slack bot intake for a CEO Bot's bound thread (issue #190).

A verified Slack bot may submit a structured repository + issue work reference to an
owner-granted CEO intake thread. The gate validates the grant scope, deduplicates by
repository and issue, opens an independent CTO Bot worker session through the existing
Bot delegation route, and posts a traceable receipt distinguishing intake from
handoff. Out-of-scope senders and repositories stay denied; an unavailable CTO Bot is a
blocker with no CEO worker fallback.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from chat_test_helpers import _make_state
from member_memory_helpers import forget_declared_stores, write_member_home
from test_mate_worker_dispatch import _fresh_create_budget  # noqa: F401

from kiro_crew.config import loader
from kiro_crew.config.loader import KiroCrewConfig
from kiro_crew.config.section_builders import _build_slack_config
from kiro_crew.config.sections_slack import (
    BOT_INTAKE_GRANTS_MAX,
    normalize_bot_intake_grants,
)
from kiro_crew.dashboard import session_control as sc
from kiro_crew.dashboard import session_managers
from kiro_crew.dashboard.chat_utils import slot_history_key
from kiro_crew.execution_context import read_session_execution
from kiro_crew.mate_worker import MATE_CONDUCTOR_AGENT, MATE_WORKER_AGENT
from kiro_crew.slack import bot_intake, handler

WORKSPACE = "T0WORKSP001"
CHANNEL = "C0INTAKE001"
THREAD = "1700000000.000100"
BOT_ID = "B0SERVICE01"
BOT_USER = "U0SERVICE01"
OWNER = "U0OWNER001"
OTHER_BOT = "B0OTHER001"
OTHER_USER = "U0OTHER001"
REPO = "acme/widget"
ISSUE = 190


def _grant(**overrides):
    grant = {
        "workspace": WORKSPACE,
        "channel": CHANNEL,
        "thread_ts": THREAD,
        "bot_id": BOT_ID,
        "bot_user_id": BOT_USER,
        "ceo_bot": "ceo",
        "cto_bot": "cto",
        "repositories": [REPO],
        "next_check_minutes": 30,
    }
    grant.update(overrides)
    return grant


def _reference(repo: str = REPO, issue: int = ISSUE) -> str:
    return json.dumps({"repository": repo, "issue": issue})


class _Slack:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str, str | None]] = []

    async def post_message(self, channel: str, text: str, thread_ts: str | None = None) -> str:
        self.posts.append((channel, text, thread_ts))
        return f"1700000999.{len(self.posts):06d}"


def _write_config(tmp_path, *, delegates=("cto",), grants=None):
    config = write_member_home(tmp_path, "ceo", "cto")
    config["workspaces"] = {"default": {"dir": "workspace"}, "team": {"dir": "workspace-team"}}
    for name in ("ceo", "cto"):
        config["agents"][name]["workspace"] = "team"
        config["agents"][name]["kiro_agent"] = name
    config["agents"]["ceo"]["delegates_to"] = list(delegates)
    config["slack"] = {"bot_intake": grants if grants is not None else [_grant()]}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    loader._invalidate_config_cache()


@pytest.fixture
def bots(tmp_path, monkeypatch):
    """``ceo`` lists ``cto``; both Bot threads are open; one intake grant is saved."""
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
        frozenset({MATE_WORKER_AGENT, MATE_CONDUCTOR_AGENT, "ceo", "cto"}),
    )
    monkeypatch.setattr(loader, "_MATERIALIZED_MATE_ONLY", frozenset({"ceo", "cto"}))
    monkeypatch.setattr(loader, "_MATERIALIZED_AGENTS_READY", True)
    monkeypatch.setattr(sc, "session_control_enabled", lambda: True)
    monkeypatch.setattr(sc, "member_dispatch_enabled", lambda: True)

    state = _make_state(tmp_path)
    state.conversation_log = ConversationLog()
    cfg = KiroCrewConfig.load()
    threads = {}
    for name in ("ceo", "cto"):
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
    return state, threads["ceo"], threads["cto"], cfg


@pytest.fixture
def deliver(monkeypatch):
    calls: list[dict] = []

    async def _deliver(_state, **kwargs):
        calls.append(kwargs)
        return {"started": True}

    monkeypatch.setattr(sc, "send_to_target", _deliver)
    monkeypatch.setattr(bot_intake, "clock", lambda: 1000.0)
    return calls


def _home():
    from kiro_crew.config.paths import data_home

    return data_home()


def _submit(state, ceo, cfg, text=None, **overrides):
    slack = _Slack()
    kwargs = {
        "text": text if text is not None else _reference(),
        "user_id": BOT_USER,
        "bot_id": BOT_ID,
        "channel": CHANNEL,
        "thread_ts": THREAD,
        "team_id": WORKSPACE,
        "slot": ceo,
        "slack": slack,
        "state": state,
        "cfg": cfg,
        "store": bot_intake.BotIntakeStore(base_dir=_home()),
    }
    kwargs.update(overrides)
    outcome = asyncio.run(bot_intake.handle_intake_message(**kwargs))
    return outcome, slack


# ── parser and config ──


def test_parse_work_reference_accepts_json_with_or_without_a_fence_or_mention():
    assert bot_intake.parse_work_reference(_reference()) == bot_intake.WorkReference(REPO, ISSUE)
    assert bot_intake.parse_work_reference(
        f'<@U0BOT0001> ```json\n{{"repository": "{REPO}", "issue_number": "190"}}\n```'
    ) == bot_intake.WorkReference(REPO, ISSUE)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "please look at acme/widget#190",
        json.dumps({"repository": "not-a-repo", "issue": 1}),
        json.dumps({"repository": REPO, "issue": 0}),
        json.dumps({"repository": REPO, "issue": True}),
        json.dumps({"repository": REPO, "issue": 1}) + " trailing",
    ],
)
def test_parse_work_reference_rejects_anything_but_the_structured_reference(text):
    assert bot_intake.parse_work_reference(text) is None


def test_bot_intake_config_cleans_grants_and_round_trips(tmp_path, monkeypatch):
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    _write_config(
        tmp_path,
        grants=[
            _grant(repositories=[REPO, REPO.lower(), "bad", "acme/api"], next_check_minutes=0),
            {"workspace": "bad"},
        ],
    )
    cfg = loader.KiroCrewConfig.load()
    [grant] = cfg.slack.bot_intake
    assert grant.repositories == [REPO, "acme/api"]
    assert grant.next_check_minutes == 1
    assert _build_slack_config({}).bot_intake == []
    assert len(normalize_bot_intake_grants([_grant()] * (BOT_INTAKE_GRANTS_MAX + 2))) == (
        BOT_INTAKE_GRANTS_MAX
    )


# ── scope ──


def test_grant_scope_is_workspace_thread_bot_and_ceo():
    [grant] = normalize_bot_intake_grants([_grant()])
    ok = dict(
        workspace=WORKSPACE,
        channel=CHANNEL,
        thread_ts=THREAD,
        bot_id=BOT_ID,
        user_id=BOT_USER,
        ceo_bot="ceo",
    )
    assert bot_intake.matching_grant([grant], **ok) is grant
    for field, value in (
        ("workspace", "T0WORKSP002"),
        ("channel", "C0OTHER001"),
        ("thread_ts", "1700000000.000200"),
        ("bot_id", OTHER_BOT),
        ("user_id", OTHER_USER),
        ("ceo_bot", "cto"),
    ):
        assert bot_intake.matching_grant([grant], **{**ok, field: value}) is None


# ── intake, handoff, receipt, dedupe ──


def test_authorized_intake_hands_off_to_the_ctos_own_worker_and_posts_a_traceable_receipt(
    bots, deliver
):
    state, ceo, cto, cfg = bots
    before = set(state._slots)
    outcome, slack = _submit(state, ceo, cfg)

    assert outcome.handled and outcome.status == "handed_off"
    assert outcome.intake_id.startswith("sbi_")
    assert outcome.assigned_bot == "cto"
    assert outcome.next_check_at == 1000.0 + 30 * 60
    assert len(state._slots) == len(before) + 1
    worker = state.get_slot(outcome.target)
    assert worker is not None
    assert worker._created_by == cto.key
    assert session_managers.holder(worker) == ceo.key
    execution = read_session_execution(slot_history_key(worker), required=True)
    assert execution.member_id == "cto"
    assert execution.template_id == MATE_WORKER_AGENT
    assert deliver[0]["target"] == outcome.target
    assert deliver[0]["caller_session_key"] == slot_history_key(ceo)
    assert f"Repository: {REPO}" in deliver[0]["message"]
    assert f"Issue: #{ISSUE}" in deliver[0]["message"]
    assert outcome.intake_id in deliver[0]["message"]

    [(channel, receipt, thread)] = slack.posts
    assert (channel, thread) == (CHANNEL, THREAD)
    assert "Intake receipt: accepted" in receipt
    assert f"sender {BOT_USER} (bot id {BOT_ID})" in receipt
    assert OWNER not in receipt
    assert "Handoff: handed off to cto" in receipt
    assert "Assigned Bot: cto" in receipt
    assert "Recipient acceptance: CTO Bot cto session " in receipt
    assert "first message started" in receipt
    assert "Next check/update: 1970-01-01T00:46:40Z" in receipt
    row = bot_intake.BotIntakeStore(base_dir=_home()).get(REPO, ISSUE)
    assert row is not None and row["state"] == "handed_off" and row["target"] == outcome.target


def test_duplicate_submission_creates_no_second_task(bots, deliver):
    state, ceo, cto, cfg = bots
    first, _ = _submit(state, ceo, cfg)
    assert first.status == "handed_off"
    slots_after_first = set(state._slots)

    second, slack = _submit(state, ceo, cfg)

    assert second.status == "duplicate"
    assert second.intake_id == first.intake_id
    assert second.assigned_bot == "cto"
    assert set(state._slots) == slots_after_first
    assert len(deliver) == 1
    receipt = slack.posts[0][1]
    assert "accepted (duplicate)" in receipt
    assert "duplicate — no second task created" in receipt
    assert f"previous intake {first.intake_id}" in receipt
    rows = bot_intake.BotIntakeStore(base_dir=_home())._load()
    assert len(rows) == 1


# ── denials ──


@pytest.mark.parametrize(
    "override",
    [
        {"bot_id": OTHER_BOT},
        {"user_id": OTHER_USER},
        {"thread_ts": "1700000000.000200"},
        {"team_id": "T0WORKSP002"},
    ],
)
def test_out_of_scope_sender_or_thread_falls_through_to_default_denial(bots, deliver, override):
    state, ceo, cto, cfg = bots
    before = set(state._slots)
    outcome, slack = _submit(state, ceo, cfg, **override)
    assert outcome.handled is False
    assert slack.posts == []
    assert set(state._slots) == before
    assert deliver == []


def test_sender_user_id_matches_the_grant_when_the_route_has_no_bot_id(bots, deliver):
    """The native Slack path passes the bot's user id as the sender; the grant's
    bot_user_id (or a bot_id used as the sender) binds that identity."""
    state, ceo, cto, cfg = bots
    outcome, _slack = _submit(state, ceo, cfg, bot_id="")
    assert outcome.handled and outcome.status == "handed_off"
    assert outcome.assigned_bot == "cto"


def test_permitted_repositories_only(bots, deliver):
    state, ceo, cto, cfg = bots
    before = set(state._slots)
    outcome, slack = _submit(state, ceo, cfg, text=_reference("acme/other"))
    assert outcome.handled and outcome.status == "denied"
    assert outcome.reason == "repository_not_permitted"
    assert set(state._slots) == before
    assert deliver == []
    assert "repository acme/other is not permitted" in slack.posts[0][1]
    assert "Handoff: none" in slack.posts[0][1]


def test_malformed_reference_is_denied_without_handoff(bots, deliver):
    state, ceo, cto, cfg = bots
    outcome, slack = _submit(state, ceo, cfg, text="please fix it")
    assert outcome.handled and outcome.status == "denied"
    assert outcome.reason == "malformed_work_reference"
    assert "malformed work reference" in slack.posts[0][1]
    assert deliver == []


# ── unavailable CTO: blocker, never a CEO worker fallback ──


def test_unavailable_cto_is_a_blocker_with_no_ceo_worker_fallback(bots, deliver):
    state, ceo, cto, cfg = bots
    _write_config(_home(), delegates=(), grants=[_grant()])
    cfg2 = KiroCrewConfig.load()
    before = set(state._slots)

    outcome, slack = _submit(state, ceo, cfg2)

    assert outcome.handled and outcome.status == "blocked"
    assert outcome.assigned_bot == "cto"
    assert outcome.target == ""
    assert set(state._slots) == before, "no fallback worker session was opened"
    assert deliver == []
    receipt = slack.posts[0][1]
    assert "Intake receipt: accepted" in receipt
    assert "Handoff: blocked" in receipt
    assert "delegate_not_listed" in receipt
    assert "Assigned Bot: cto" in receipt
    assert "no CEO worker or subagent fallback" in receipt
    assert "Next check/update: 1970-01-01T00:46:40Z" in receipt


# ── linked-thread route integration ──


def test_route_admits_the_granted_bot_and_keeps_default_denial_for_others(
    bots, deliver, monkeypatch
):
    state, ceo, cto, cfg = bots
    state.get_linked_slot = lambda ts: ceo if ts == THREAD else None
    monkeypatch.setattr(handler, "_dashboard_state", state)
    monkeypatch.setattr(handler, "_owner_id", OWNER)
    monkeypatch.setattr(handler, "_orch_cfg", cfg)
    monkeypatch.setattr(handler, "is_shared_listed", lambda user: False)
    monkeypatch.setattr(handler, "is_shared_user", lambda user: False)
    monkeypatch.setattr(handler, "is_allowed_user", lambda user: user == OWNER)

    slack = _Slack()
    routed = asyncio.run(
        handler.route_linked_thread(
            _reference(),
            f"slack:{THREAD}",
            BOT_USER,
            CHANNEL,
            slack,
            THREAD,
            team_id=WORKSPACE,
            from_trusted_bot=True,
            bot_id=BOT_ID,
        )
    )
    assert routed is handler.LinkedRoute.HANDLED
    assert any("Handoff: handed off to cto" in post[1] for post in slack.posts)
    assert len(deliver) == 1

    denied = _Slack()
    routed = asyncio.run(
        handler.route_linked_thread(
            _reference(),
            f"slack:{THREAD}",
            OTHER_USER,
            CHANNEL,
            denied,
            THREAD,
            team_id=WORKSPACE,
            from_trusted_bot=True,
            bot_id=OTHER_BOT,
        )
    )
    assert routed is handler.LinkedRoute.REFUSED
    assert denied.posts == [(CHANNEL, "Not authorized.", THREAD)]
