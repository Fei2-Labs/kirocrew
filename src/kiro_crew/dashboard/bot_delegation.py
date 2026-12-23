"""A front-desk Bot hands a task to another Bot: a worker of that Bot it manages.

``rfc-bot-delegates-to-specialist-bots.md``. A ``session_create`` from a Bot's own
thread whose ``agent`` names a Bot on its ``delegates_to`` list
(:mod:`kiro_crew.bot_delegates`) opens a worker of the NAMED Bot. The named Bot's
thread creates it, so everything the create path derives from its caller is that
Bot's, as its owner set it: harness, model, reasoning effort, memory, permissions,
approval posture, workspace and Workers at once. The gateway then hands the worker to
the front desk's thread (:mod:`kiro_crew.dashboard.session_managers`), which sends to
it, reads it, stops and closes it, and gets its reports
(``mate_thread_wakes.reporting_creator``). The worker stays filed with the named Bot,
where the person can open it and take it over.

The front desk does not choose what the owner set on the named Bot: a create that
names ``model``, ``reasoning_effort``, ``backend`` or a folder is refused
``delegate_pin_locked``, never run another way. The other refusals say why the
hand-off cannot happen now: the listed name names no Bot (``delegate_not_found``), or
the Bot has no thread to own a worker (``delegate_no_thread``). The worker runs in the
named Bot's workspace, and the desk follows it there: the session fence waives the
workspace wall for a Bot's thread on a session it was handed this way, for the verbs a
handoff moves (``caller_access._delegated_reach``).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from kiro_crew.dashboard.mate_thread_wakes import is_crewmate_thread

if TYPE_CHECKING:  # pragma: no cover - typing only
    from kiro_crew.config.loader import KiroCrewConfig
    from kiro_crew.dashboard.state import DashboardState

logger = logging.getLogger(__name__)

#: The ``agent`` a front desk names to have ``bot.route`` pick from its list.
AUTO_AGENT = "auto"

#: What a front desk may not set on a worker it hands on, the named Bot's own: each
#: create field, with the ``session_create`` argument the refusal names it by.
LOCKED_FIELDS = (
    ("model", "model"),
    ("reasoning_effort", "reasoning_effort"),
    ("backend", "backend"),
    ("folder_id", "folder"),
)


@dataclass(frozen=True)
class Delegation:
    """One hand-off: the front desk's thread, the named Bot, and that Bot's thread."""

    front_key: str
    bot: str
    thread_key: str


def _listed(cfg: "KiroCrewConfig", front: str, requested: str) -> bool:
    return requested in _delegates(cfg, front)


def _delegates(cfg: "KiroCrewConfig", front: str) -> list[str]:
    entry = cfg.agents.get(front)
    delegates = getattr(entry, "delegates_to", None) if entry is not None else None
    return list(delegates) if isinstance(delegates, list) else []


async def _routed(cfg: "KiroCrewConfig", front: Any, task: tuple[str, str]) -> str:
    """The listed Bot ``bot.route`` picks for *task*, or a refusal naming the list.

    The decision point answers only with a Bot on the desk's list. No answer (the
    point off, denied, unsampled or failed) is ``route_unavailable``; an answer below
    its thresholds is ``route_unsure`` with the best guess. Either way the desk is
    told the names to choose from, so it names one or asks the person.
    """
    from kiro_crew import members as members_mod
    from kiro_crew.dashboard import session_control as sc
    from kiro_crew.decisions.points import bot_route

    names = [
        n
        for n in _delegates(cfg, front.agent)
        if members_mod.is_configured_dispatchable_member(n, cfg)
    ]
    listed = ", ".join(names) or "(none)"
    roster = [
        bot_route.RosterEntry(name, str(getattr(cfg.agents[name], "description", "") or ""))
        for name in names
    ]
    title, brief = task
    decided = await bot_route.route(title, brief, roster, session_key=front.key)
    if decided is None:
        raise sc.SessionControlError(
            f"No Bot could be picked for you here: name one of {listed} as agent, "
            "or ask the user which one",
            status=409,
            code="route_unavailable",
        )
    await asyncio.to_thread(bot_route.record_outcome, front.key, decided)
    if not decided.routed:
        raise sc.SessionControlError(
            f"It is not clear which Bot fits this task (best guess: {decided.pick}). "
            f"Name one of {listed} as agent, or ask the user",
            status=409,
            code="route_unsure",
        )
    return decided.pick


def _thread_key(cfg: "KiroCrewConfig", bot: str) -> str:
    """*bot*'s own thread slot key, or ``""`` when it has none. File IO: off the loop."""
    from kiro_crew import members as members_mod
    from kiro_crew.dashboard.handlers.members import _thread_key as bound_thread_key

    return bound_thread_key(members_mod.member_slug(bot, cfg), bot)


def _locked(asked: "dict[str, Any]") -> list[str]:
    """The arguments in *asked* the named Bot's owner decides; an inherited folder is not one."""
    return [
        argument
        for field, argument in LOCKED_FIELDS
        if asked.get(field) and not (field == "folder_id" and asked.get("folder_inherited"))
    ]


async def resolve(
    state: "DashboardState",
    caller_session_key: str,
    asked: "dict[str, Any]",
    *,
    task: tuple[str, str] = ("", ""),
) -> Delegation | None:
    """The hand-off *asked* makes, or ``None`` for any other create. Raises a refusal.

    Only a Bot's own thread hands on, and only for a name-first ``agent`` (no
    ``agent_kind``) its owner listed, or :data:`AUTO_AGENT`, which asks the
    ``bot.route`` decision point to pick one from the list using *task* (title,
    first message). Anything else is an ordinary create and keeps its own
    resolution, which refuses a peer Bot as it did before.
    """
    from kiro_crew import members as members_mod
    from kiro_crew.config.loader import KiroCrewConfig
    from kiro_crew.dashboard import session_control as sc

    requested = asked.get("agent") or ""
    if not isinstance(requested, str) or not requested or asked.get("agent_kind"):
        logger.info("no bot hand-off: the create names no agent, or an agent_kind")
        return None
    front_key = sc.caller_slot_key(state, caller_session_key)
    front = state.get_slot(front_key) if front_key else None
    if front is None or not is_crewmate_thread(front):
        logger.info("no bot hand-off to %r: the caller is not a Bot's own thread", requested)
        return None
    if front.agent == requested:
        logger.info("no bot hand-off to %r: the caller is that Bot", requested)
        return None
    cfg = await asyncio.to_thread(KiroCrewConfig.load)
    auto = requested == AUTO_AGENT and bool(_delegates(cfg, front.agent))
    if not auto and not _listed(cfg, front.agent, requested):
        logger.info("no bot hand-off to %r: not on %r's delegates_to list", requested, front.agent)
        return None
    locked = _locked(asked)
    if locked:
        named = "The Bot you hand it to" if auto else requested
        raise sc.SessionControlError(
            f"{named} runs on its own {', '.join(locked)}, set by its owner; "
            "leave them out to hand it the task",
            code="delegate_pin_locked",
        )
    from kiro_crew.bot_desk_tools import desk_harness_refusal

    # A desk whose harness cannot take its shell and file writers away (a list that
    # outlived a harness switch) hands nothing on: it could still do the work itself.
    desk_reason = await asyncio.to_thread(desk_harness_refusal, cfg, front.agent)
    if desk_reason:
        raise sc.SessionControlError(desk_reason, status=409, code="delegate_desk_harness")
    if auto:
        # Asked only once nothing above refuses, so no decision is spent on a
        # create that could not run.
        requested = await _routed(cfg, front, task)
    if not members_mod.is_configured_dispatchable_member(requested, cfg):
        raise sc.SessionControlError(
            f"{requested} is on your list, but no Bot here has that name",
            status=404,
            code="delegate_not_found",
        )
    no_thread = sc.SessionControlError(
        f"{requested} has no chat thread to run a worker from yet; the user opens "
        f"{requested}'s chat once, then hand it the task again",
        status=409,
        code="delegate_no_thread",
    )
    thread_key = await asyncio.to_thread(_thread_key, cfg, requested)
    if not thread_key:
        raise no_thread
    from kiro_crew.dashboard.goal_reminder import _load_thread

    if await _load_thread(state, thread_key):
        raise no_thread
    thread = state.get_slot(thread_key)
    if (
        thread is None
        or not is_crewmate_thread(thread)
        or thread.agent != requested
        or getattr(thread, "is_closing", False)
    ):
        raise no_thread
    from kiro_crew.dashboard.state import creator_slot_cap_refusal

    # The front desk is charged for every session it manages, as a handoff's
    # receiver is (``creator_slot_count``), so it must have room for this one.
    if (cap := creator_slot_cap_refusal(state, front.key)) is not None:
        raise sc.SessionControlError(cap, status=409, code="creator_slot_cap_reached")
    return Delegation(front_key=front.key, bot=requested, thread_key=thread.key)


async def create(
    state: "DashboardState",
    delegation: Delegation,
    *,
    title: str,
    dry_run: bool,
    asked: "dict[str, Any]",
) -> "dict[str, Any]":
    """Open *delegation*'s worker and hand it to the front desk; the create's answer.

    The named Bot's thread is the caller, with no agent, so the create path opens
    that Bot's own worker exactly as the Bot's own dispatch would. The worker is
    handed to the front desk before the answer returns, so the route's first message,
    sent as the front desk, already finds it managed.
    """
    from kiro_crew.dashboard import session_control as sc
    from kiro_crew.dashboard import session_managers

    own = {
        **asked,
        "agent": "",
        "agent_kind": "",
        "folder_id": "",
        "folder_inherited": False,
        # The named Bot's thread is a member's thread, so the create path fences it;
        # its own worker selects no other member's memory, so nothing reads this.
        "caller_fenced": True,
    }
    await sc.prewarm_enabled_check()
    result = await sc.create_session(
        state, caller_session_key=delegation.thread_key, title=title, dry_run=dry_run, **own
    )
    if dry_run:
        return {**result, "delegated_to": delegation.bot}
    target = str(result.get("target") or "")
    slot = state.get_slot(target) if target else None
    if slot is None:
        raise sc.SessionControlError(
            f"{delegation.bot}'s worker closed before it could be handed to you",
            status=409,
            code="delegate_handoff_failed",
        )
    tab = str(getattr(slot, "_tab_id", "") or "")
    try:
        async with session_managers.HANDOFF_LOCK:
            # With the right to bind it to a work-ledger item: the desk tracks the task
            # it handed on in its own ledger, as it tracks any dispatch.
            await asyncio.to_thread(
                session_managers.write, {target: (delegation.front_key, tab, True)}
            )
    except OSError as exc:
        raise sc.SessionControlError(
            f"{delegation.bot}'s worker {target} was opened, but handing it to you could "
            "not be saved; it stays with that Bot, where the user can follow it",
            status=500,
            code="delegate_handoff_failed",
        ) from exc
    sc._audit(
        caller_session_key=delegation.front_key,
        operation="delegate",
        slot_key=target,
        outcome="allowed",
        detail={"bot": delegation.bot, "creator": delegation.thread_key},
    )
    return {**result, "delegated_to": delegation.bot, "manager": delegation.front_key}
