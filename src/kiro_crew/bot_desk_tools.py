"""A front-desk Bot does not do the work itself.

A Bot whose owner lists Bots it hands tasks to (``agents.<name>.delegates_to``)
talks with the person and hands each task on. Its own chat therefore runs without
the shell and the file writers: :func:`desk_session_spec` adds them to the
``excludedTools`` of the conductor spec built for that Bot's session, never to the
shared ``kirocrew-mate-conductor`` file every other Bot reads.

Only a harness that holds such a per-session exclude can carry a front desk
(``ACP_BACKENDS_BOT_DESK_TOOL_LIMITS``). On any other the list is refused when the
owner saves it (:func:`desk_harness_refusal`), and a list that outlived a harness
switch hands nothing on (``bot_delegation``) rather than leave a desk that can
still do the work. RFC: ``rfc-bot-delegates-to-specialist-bots`` section 5.5.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: The native tools a front desk's chat goes without, in Crew's kiro-cli spelling.
#: KAS widens each to every tool it covers (``fs_write`` also takes
#: ``str_replace`` and ``delete_file``); claude reads them off
#: ``CLAUDE_WORKER_BUILTINS_BY_KIRO_TOOL``.
DESK_WITHHELD_TOOLS: tuple[str, ...] = ("execute_bash", "fs_write")


def hands_tasks_on(cfg: Any, name: str) -> bool:
    """Whether Bot *name*'s owner listed any Bot it hands tasks to."""
    entry = getattr(cfg, "agents", {}).get(name) if name else None
    delegates = getattr(entry, "delegates_to", None)
    return isinstance(delegates, list) and bool(delegates)


def bot_backend(cfg: Any, name: str) -> str:
    """The runtime backend Bot *name*'s own chat runs on, or ``""`` when it cannot start."""
    from kiro_crew.crewmate_harness import CrewmateHarnessUnavailable, pinned_backend

    inherited = str(getattr(getattr(cfg, "agent", None), "member_acp_backend", "") or "")
    try:
        return pinned_backend(cfg, name, inherited)
    except CrewmateHarnessUnavailable:
        return ""


def desk_harness_refusal(cfg: Any, name: str) -> str | None:
    """Why Bot *name* cannot be a front desk on its harness, or ``None`` when it can."""
    from kiro_crew.agent_sdk.backends import ACP_BACKENDS_BOT_DESK_TOOL_LIMITS

    backend = bot_backend(cfg, name)
    if backend in ACP_BACKENDS_BOT_DESK_TOOL_LIMITS:
        return None
    return (
        f"{name} runs on a harness that cannot take the shell and file writing away "
        "from its chat, so it cannot hand tasks to other Bots. Set its Agent harness "
        "to Kiro Agent or Claude Code first."
    )


def desk_session_spec(spec: dict[str, Any], session_key: str) -> dict[str, Any]:
    """*spec* (a Bot chat's conductor spec) without the shell and file writers when
    that Bot hands tasks on; any other chat, or an unreadable config, keeps *spec*.

    Unreadable keeps *spec* because the hand-off reads the same list: a desk whose
    list cannot be read hands nothing on either. Blocking.
    """
    from kiro_crew.members import member_identity_for_session

    try:
        ident = member_identity_for_session(session_key)
        if not ident:
            return spec
        from kiro_crew.config.loader import KiroCrewConfig

        if not hands_tasks_on(KiroCrewConfig.load(), ident["name"]):
            return spec
    except Exception:  # noqa: BLE001 - see the docstring
        logger.warning("front desk list for %s unreadable", session_key, exc_info=True)
        return spec
    out = dict(spec)
    excluded = [ref for ref in out.get("excludedTools") or [] if isinstance(ref, str)]
    out["excludedTools"] = list(dict.fromkeys([*excluded, *DESK_WITHHELD_TOOLS]))
    return out


def desk_withholds(spec: object) -> bool:
    """Whether *spec* is a front desk's: every :data:`DESK_WITHHELD_TOOLS` excluded."""
    excluded = spec.get("excludedTools") if isinstance(spec, dict) else None
    return isinstance(excluded, list) and all(t in excluded for t in DESK_WITHHELD_TOOLS)


_RELOAD_NOTICE = (
    "Session reloaded so this Bot's chat follows the Bots it hands tasks to. "
    "The conversation is kept."
)


async def reload_desk_chat(state: Any, name: str) -> str:
    """Reload Bot *name*'s live chat onto its spec, so its tools follow its list.

    Idle: now. Busy: at its turn end (``crewmate_worker_reload.reload_if_idle``).
    No live chat: its next spawn reads the new spec anyway. Never raises.
    """
    import asyncio

    from kiro_crew.dashboard.crewmate_worker_reload import GONE, NOT_RUNNING, reload_if_idle
    from kiro_crew.members import member_slug, read_dm_binding

    if state is None:
        return NOT_RUNNING
    try:
        binding = await asyncio.to_thread(read_dm_binding, member_slug(name))
        slot = state._slots.get(binding["slot_key"]) if binding else None
        if slot is None:
            return NOT_RUNNING
        return await reload_if_idle(state, slot, notice=_RELOAD_NOTICE)
    except Exception:  # noqa: BLE001 - a missed reload leaves the next spawn to read it
        logger.warning("front desk reload for %s failed", name, exc_info=True)
        return GONE
