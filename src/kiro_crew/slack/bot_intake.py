"""Scoped Slack bot intake for a CEO Bot's bound thread (issue #190).

A verified Slack service bot (its ``bot_id`` was admitted through
``slack.trusted_bot_ids``) may submit one structured work reference -- a GitHub
repository and an issue number -- to a Slack thread bound to a CEO Bot's own
session. The permission is an explicit owner grant in ``slack.bot_intake``:
workspace, channel, thread, bot identity, CEO Bot, CTO Bot and the permitted
repositories. Nothing else about the sender's message is a grant.

The intake gate is the CEO's own, and it runs before the linked-thread owner-only
authorization (so a missing grant keeps the existing denial). It independently
re-checks the scope of the live event, parses the work reference, refuses an
unpermitted repository or a malformed reference, and deduplicates by repository
and issue number in a durable store under the data home.

A new, in-scope task opens the CTO Bot's own worker session through the same
Bot delegation route a CEO ``session_create(agent=<cto>)`` takes
(:mod:`kiro_crew.dashboard.bot_delegation`): the CTO Bot's thread creates it, so
harness, model, memory, permissions and limits are the CTO Bot's own. The task
is delivered as its first message. If the CTO Bot cannot take it, the intake is
recorded as blocked and reported; no CEO worker or subagent is created instead.

Every handled message gets a receipt in the Slack thread that separates intake
acceptance from the actual handoff and names the assigned Bot, evidence of the
recipient's acceptance, and the next check/update time.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from kiro_crew.config.sections_slack import SlackBotIntakeGrant, normalize_bot_intake_repo

logger = logging.getLogger(__name__)

#: The SEL operation every intake decision is audited under.
OPERATION = "slack.bot_intake"
#: File under the data home. It sits beside other gateway stores, not in a
#: sandbox-visible agent folder.
STORE_FILENAME = "slack_bot_intake.json"
#: Longest single structured reference message parsed.
MAX_REFERENCE_CHARS = 2000
#: Rows kept, newest first.
MAX_RECORDS = 1000

STATE_ROUTING = "routing"
STATE_HANDED_OFF = "handed_off"
STATE_BLOCKED = "blocked"

_LEADING_MENTION_RE = re.compile(r"^\s*<@[UW][A-Z0-9]+(?:\|[^>]*)?>\s*")
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)
_ISSUE_MAX = 1_000_000_000

#: Seams for tests.
clock: Callable[[], float] = time.time


class IntakeStoreUnreadable(RuntimeError):
    """The durable intake store exists but cannot be read; refuse to overwrite it."""


@dataclass(frozen=True)
class WorkReference:
    """A structured work reference: one GitHub repository and one issue number."""

    repository: str
    issue: int

    @property
    def key(self) -> tuple[str, int]:
        return self.repository.lower(), self.issue


@dataclass(frozen=True)
class IntakeOutcome:
    """What the intake gate did with one message."""

    handled: bool
    status: str = ""
    intake_id: str = ""
    reason: str = ""
    assigned_bot: str = ""
    target: str = ""
    evidence: str = ""
    next_check_at: float = 0.0

    @property
    def accepted(self) -> bool:
        return self.handled and self.status in (STATE_HANDED_OFF, STATE_BLOCKED, "duplicate")


def parse_work_reference(text: object) -> WorkReference | None:
    """Read the structured reference from a Slack message, or ``None``.

    Accepted form (after an optional leading bot mention and optional ```json
    fence): one JSON object with ``repository`` (``owner/repo``) and ``issue``
    (or ``issue_number``), a positive integer. Extra keys are ignored; any other
    prose makes the message malformed rather than letting a substring be
    mistaken for the reference.
    """
    if not isinstance(text, str):
        return None
    raw = _LEADING_MENTION_RE.sub("", text, count=1).strip()
    if not raw or len(raw) > MAX_REFERENCE_CHARS:
        return None
    fenced = _FENCE_RE.fullmatch(raw)
    if fenced is not None:
        raw = fenced.group(1).strip()
    if not raw.startswith("{"):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    repository = normalize_bot_intake_repo(data.get("repository"))
    raw_issue = data.get("issue", data.get("issue_number"))
    if isinstance(raw_issue, bool):
        return None
    if isinstance(raw_issue, str) and raw_issue.strip().isdigit():
        issue = int(raw_issue.strip())
    elif isinstance(raw_issue, int):
        issue = raw_issue
    else:
        return None
    if not repository or issue < 1 or issue > _ISSUE_MAX:
        return None
    return WorkReference(repository, issue)


def matching_grant(
    grants: list[SlackBotIntakeGrant],
    *,
    workspace: str,
    channel: str,
    thread_ts: str,
    bot_id: str,
    user_id: str,
    ceo_bot: str,
) -> SlackBotIntakeGrant | None:
    """The owner grant that admits this sender into this CEO Bot's thread, or None."""
    if not (workspace and channel and thread_ts and (bot_id or user_id) and ceo_bot):
        return None
    for grant in grants:
        if (
            grant.workspace != workspace
            or grant.channel != channel
            or grant.thread_ts != thread_ts
            or grant.ceo_bot != ceo_bot
        ):
            continue
        if bot_id:
            # The event carried Slack's bot id: bind it exactly, and check the
            # bot user id too when the grant names one and Slack sent a user.
            if grant.bot_id != bot_id:
                continue
            if grant.bot_user_id and user_id and user_id != bot_id and grant.bot_user_id != user_id:
                continue
        elif not (
            (grant.bot_user_id and user_id == grant.bot_user_id)
            or (grant.bot_id and user_id == grant.bot_id)
        ):
            # The native Slack path carries the sender id alone; a bot message's
            # user id is its bot user identity, and `bot_id` when Slack sent no user.
            continue
        return grant
    return None


def _repo_permitted(grant: SlackBotIntakeGrant, repository: str) -> bool:
    wanted = repository.lower()
    return any(repo.lower() == wanted for repo in grant.repositories)


def _store_path(base_dir: Path | str | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir) / STORE_FILENAME
    from kiro_crew.config.paths import data_home

    return data_home() / STORE_FILENAME


class BotIntakeStore:
    """Durable repository+issue dedupe and handoff evidence for Slack bot intake."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self._base = base_dir

    @property
    def path(self) -> Path:
        return _store_path(self._base)

    def _load(self) -> list[dict[str, Any]]:
        from kiro_crew.webhooks import _read_json

        try:
            raw = _read_json(self.path, {})
        except Exception as exc:  # noqa: BLE001 - fail closed on a corrupt store
            raise IntakeStoreUnreadable("the Slack bot intake store is unreadable") from exc
        rows = raw.get("records") if isinstance(raw, dict) else None
        if rows is None and raw == {}:
            return []
        if not isinstance(rows, list):
            raise IntakeStoreUnreadable("the Slack bot intake store is malformed")
        return [row for row in rows if isinstance(row, dict)]

    def _write(self, rows: list[dict[str, Any]]) -> None:
        from kiro_crew.webhooks import write_json_atomic

        write_json_atomic(self.path, {"records": rows[:MAX_RECORDS]})

    def get(self, repository: str, issue: int) -> dict[str, Any] | None:
        key = (repository.lower(), issue)
        for row in self._load():
            if (str(row.get("repository") or "").lower(), row.get("issue")) == key:
                return dict(row)
        return None

    def reserve(
        self,
        *,
        reference: WorkReference,
        grant: SlackBotIntakeGrant,
        workspace: str,
        channel: str,
        thread_ts: str,
        bot_id: str,
        sender_id: str,
        next_check_at: float,
    ) -> tuple[dict[str, Any], bool]:
        """Reserve the reference for routing; ``(row, True)`` when newly created."""
        from kiro_crew.webhooks import locked

        with locked(self.path):
            rows = self._load()
            for row in rows:
                if (
                    str(row.get("repository") or "").lower(),
                    row.get("issue"),
                ) == reference.key:
                    return dict(row), False
            taken = {row.get("id") for row in rows}
            intake_id = "sbi_" + secrets.token_hex(8)
            while intake_id in taken:
                intake_id = "sbi_" + secrets.token_hex(8)
            row = {
                "id": intake_id,
                "repository": reference.repository,
                "issue": reference.issue,
                "workspace": workspace,
                "channel": channel,
                "thread_ts": thread_ts,
                "bot_id": bot_id,
                "sender_id": sender_id,
                "ceo_bot": grant.ceo_bot,
                "cto_bot": grant.cto_bot,
                "state": STATE_ROUTING,
                "target": "",
                "evidence": "",
                "error": "",
                "error_code": "",
                "created_at": clock(),
                "next_check_at": next_check_at,
            }
            rows.insert(0, row)
            self._write(rows)
        return dict(row), True

    def finish(self, intake_id: str, state: str, **fields: Any) -> dict[str, Any]:
        """Record the final state of a reserved intake, and return it."""
        from kiro_crew.webhooks import locked

        with locked(self.path):
            rows = self._load()
            for row in rows:
                if row.get("id") == intake_id:
                    row["state"] = state
                    row.update(fields)
                    self._write(rows)
                    return dict(row)
        return {"id": intake_id, "state": state, **fields}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _next_check_text(ts: float) -> str:
    return f"{_iso(ts)} (UTC)" if ts else "none"


def _receipt(
    *,
    label: str,
    reference: WorkReference | None,
    sender: str,
    bot_id: str,
    handoff: str,
    assigned_bot: str,
    evidence: str,
    next_check_at: float,
) -> str:
    intake = (
        f"accepted — repository {reference.repository}, issue #{reference.issue}, "
        f"sender {sender} (bot id {bot_id})"
        if reference is not None
        else f"denied — {label}"
    )
    return "\n".join(
        [
            f"Intake receipt: {label}",
            f"Intake: {intake}",
            f"Handoff: {handoff}",
            f"Assigned Bot: {assigned_bot or 'none'}",
            f"Recipient acceptance: {evidence or 'none'}",
            f"Next check/update: {_next_check_text(next_check_at)}",
        ]
    )


def _denied_receipt(reason: str, sender: str, bot_id: str) -> str:
    return "\n".join(
        [
            "Intake receipt: denied",
            f"Intake: denied — {reason}",
            "Handoff: none",
            "Assigned Bot: none",
            "Recipient acceptance: none",
            "Next check/update: none",
        ]
    )


def _delivery_evidence(target: str, cto_bot: str, receipt: object) -> str:
    if isinstance(receipt, dict):
        started = receipt.get("started")
        if started is True:
            return f"CTO Bot {cto_bot} session {target} accepted the task (first message started)"
        if started is False:
            return f"CTO Bot {cto_bot} session {target} accepted the task (first message queued)"
    return f"CTO Bot {cto_bot} session {target} created; task delivered"


def _audit(sender: str, outcome: str, resources: str, error: str = "") -> None:
    try:
        from kiro_crew.sel import sel

        sel().log_api_access(
            caller=sender or "unknown",
            operation=OPERATION,
            outcome=outcome,
            source="slack",
            resources=resources,
            error=error,
        )
    except Exception:  # noqa: BLE001 - an audit miss must not break the receipt
        logger.warning("slack bot intake: SEL audit failed", exc_info=True)


def _work_brief(
    reference: WorkReference,
    *,
    intake_id: str,
    sender: str,
    bot_id: str,
    channel: str,
    thread_ts: str,
) -> str:
    return "\n".join(
        [
            "[Scoped Slack bot intake]",
            f"Repository: {reference.repository}",
            f"Issue: #{reference.issue}",
            f"Submitted by: Slack bot {bot_id} ({sender})",
            f"Intake thread: {channel} / {thread_ts}",
            f"Intake id: {intake_id}",
            "This task was validated and handed off by the CEO Bot intake gate.",
        ]
    )


async def _say(slack: Any, channel: str, text: str, thread_ts: str) -> None:
    if slack is None:
        return
    try:
        await slack.post_message(channel, text, thread_ts)
    except Exception:  # noqa: BLE001 - the intake decision stands even if posting fails
        logger.warning("slack bot intake: receipt could not be posted", exc_info=True)


def _message_text(text: str, slack: Any) -> Any:
    return text


async def handle_intake_message(
    *,
    text: str,
    user_id: str,
    bot_id: str,
    channel: str,
    thread_ts: str,
    team_id: str,
    slot: Any,
    slack: Any,
    state: Any,
    cfg: Any | None = None,
    store: BotIntakeStore | None = None,
) -> IntakeOutcome:
    """Process one verified-bot message in a thread bound to a CEO Bot.

    Returns ``handled=False`` when no owner grant admits this sender to this
    CEO Bot thread, so the caller keeps the existing default denial. Every
    handled message posts one receipt in the thread and is audited.
    """
    bot_id = str(bot_id or "")
    user_id = str(user_id or "")
    if cfg is None:
        from kiro_crew.slack import handler

        cfg = handler.slack_cfg()
    grants = list(getattr(getattr(cfg, "slack", None), "bot_intake", None) or [])
    ceo_bot = str(getattr(slot, "agent", "") or "")
    grant = matching_grant(
        grants,
        workspace=team_id,
        channel=channel,
        thread_ts=thread_ts,
        bot_id=bot_id,
        user_id=user_id,
        ceo_bot=ceo_bot,
    )
    if grant is None:
        return IntakeOutcome(handled=False)
    sender = user_id or bot_id
    resources = f"channel={channel} thread={thread_ts} bot={bot_id} ceo={ceo_bot}"
    reference = parse_work_reference(text)
    if reference is None:
        _audit(sender, "denied", resources, "malformed_work_reference")
        await _say(
            slack, channel, _denied_receipt("malformed work reference", sender, bot_id), thread_ts
        )
        return IntakeOutcome(handled=True, status="denied", reason="malformed_work_reference")
    resources = f"{resources} repo={reference.repository} issue={reference.issue}"
    if not _repo_permitted(grant, reference.repository):
        _audit(sender, "denied", resources, "repository_not_permitted")
        await _say(
            slack,
            channel,
            _denied_receipt(f"repository {reference.repository} is not permitted", sender, bot_id),
            thread_ts,
        )
        return IntakeOutcome(handled=True, status="denied", reason="repository_not_permitted")
    store = store or BotIntakeStore()
    now = clock()
    next_check_at = now + grant.next_check_minutes * 60.0
    try:
        row, is_new = store.reserve(
            reference=reference,
            grant=grant,
            workspace=team_id,
            channel=channel,
            thread_ts=thread_ts,
            bot_id=bot_id,
            sender_id=sender,
            next_check_at=next_check_at,
        )
    except IntakeStoreUnreadable:
        _audit(sender, "denied", resources, "intake_store_unreadable")
        await _say(
            slack,
            channel,
            _denied_receipt("the intake store could not be read", sender, bot_id),
            thread_ts,
        )
        return IntakeOutcome(handled=True, status="denied", reason="intake_store_unreadable")
    if not is_new:
        return await _duplicate_receipt(
            row, reference, sender, bot_id, channel, thread_ts, slack, resources
        )
    intake_id = str(row["id"])
    try:
        target, evidence, receipt = await _route_to_cto(
            state=state,
            slot=slot,
            ceo_bot=ceo_bot,
            cto_bot=grant.cto_bot,
            reference=reference,
            intake_id=intake_id,
            sender=sender,
            bot_id=bot_id,
            channel=channel,
            thread_ts=thread_ts,
        )
    except Exception as exc:  # noqa: BLE001 - any routing failure is a blocker, never a fallback
        code = str(getattr(exc, "code", "") or "delegate_failed")
        message = (
            str(getattr(exc, "message", "") or "") or str(exc) or "CTO Bot could not be reached"
        )
        row = store.finish(
            intake_id,
            STATE_BLOCKED,
            target="",
            evidence="none — CTO Bot unavailable; no CEO worker or subagent fallback",
            error=message,
            error_code=code,
        )
        text_out = _receipt(
            label="accepted",
            reference=reference,
            sender=sender,
            bot_id=bot_id,
            handoff=f"blocked — {message} (code: {code})",
            assigned_bot=grant.cto_bot,
            evidence=row["evidence"],
            next_check_at=float(row.get("next_check_at") or next_check_at),
        )
        _audit(sender, "blocked", resources, f"{code}: {message}")
        await _say(slack, channel, text_out, thread_ts)
        return IntakeOutcome(
            handled=True,
            status=STATE_BLOCKED,
            intake_id=intake_id,
            reason=code,
            assigned_bot=grant.cto_bot,
            evidence=str(row["evidence"]),
            next_check_at=float(row.get("next_check_at") or next_check_at),
        )
    row = store.finish(
        intake_id,
        STATE_HANDED_OFF,
        target=target,
        evidence=evidence,
        error="",
        error_code="",
        delivery={
            k: receipt.get(k)
            for k in ("started", "queued", "steered")
            if isinstance(receipt, dict) and k in receipt
        },
    )
    text_out = _receipt(
        label="accepted",
        reference=reference,
        sender=sender,
        bot_id=bot_id,
        handoff=f"handed off to {grant.cto_bot}",
        assigned_bot=grant.cto_bot,
        evidence=evidence,
        next_check_at=float(row.get("next_check_at") or next_check_at),
    )
    _audit(sender, "allowed", resources, "")
    await _say(slack, channel, text_out, thread_ts)
    return IntakeOutcome(
        handled=True,
        status=STATE_HANDED_OFF,
        intake_id=intake_id,
        assigned_bot=grant.cto_bot,
        target=target,
        evidence=evidence,
        next_check_at=float(row.get("next_check_at") or next_check_at),
    )


async def _route_to_cto(
    *,
    state: Any,
    slot: Any,
    ceo_bot: str,
    cto_bot: str,
    reference: WorkReference,
    intake_id: str,
    sender: str,
    bot_id: str,
    channel: str,
    thread_ts: str,
) -> tuple[str, str, dict[str, Any]]:
    """Open the CTO Bot's own worker and deliver the task as its first message."""
    from kiro_crew.dashboard import bot_delegation
    from kiro_crew.dashboard import session_control as sc
    from kiro_crew.dashboard.chat_utils import slot_history_key

    caller_key = slot_history_key(slot)
    if not caller_key:
        raise sc.SessionControlError(
            f"the CEO Bot {ceo_bot} thread has no session key",
            status=409,
            code="ceo_thread_unavailable",
        )
    asked: dict[str, Any] = {
        "agent": cto_bot,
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
    title = f"{reference.repository}#{reference.issue} (Slack bot intake)"
    delegation = await bot_delegation.resolve(state, caller_key, asked, task=(title, ""))
    if delegation is None:
        raise sc.SessionControlError(
            f"the CEO Bot {ceo_bot} cannot hand work to {cto_bot}",
            status=409,
            code="delegate_not_listed",
        )
    created = await bot_delegation.create(
        state, delegation, title=title, dry_run=False, asked=asked
    )
    target = str(created.get("target") or "")
    worker = state.get_slot(target) if target else None
    if not target or worker is None:
        raise sc.SessionControlError(
            f"CTO Bot {cto_bot} did not open a worker session",
            status=409,
            code="delegate_handoff_failed",
        )
    brief = _work_brief(
        reference,
        intake_id=intake_id,
        sender=sender,
        bot_id=bot_id,
        channel=channel,
        thread_ts=thread_ts,
    )
    receipt = await sc.send_to_target(
        state,
        caller_session_key=caller_key,
        target=target,
        message=brief,
        caller_fenced=True,
        via="session_create",
    )
    evidence = _delivery_evidence(target, cto_bot, receipt)
    return target, evidence, receipt if isinstance(receipt, dict) else {}


async def _duplicate_receipt(
    row: dict[str, Any],
    reference: WorkReference,
    sender: str,
    bot_id: str,
    channel: str,
    thread_ts: str,
    slack: Any,
    resources: str,
) -> IntakeOutcome:
    prior_state = str(row.get("state") or "")
    prior_id = str(row.get("id") or "")
    assigned = str(row.get("cto_bot") or "")
    evidence = str(row.get("evidence") or "")
    next_check_at = float(row.get("next_check_at") or 0.0)
    if prior_state == STATE_BLOCKED:
        handoff = (
            f"duplicate — no new task; earlier intake {prior_id} was blocked "
            f"({row.get('error_code') or 'delegate_failed'})"
        )
        outcome = STATE_BLOCKED
    elif prior_state == STATE_HANDED_OFF:
        handoff = f"duplicate — no second task created (previous intake {prior_id})"
        outcome = "duplicate"
    else:
        handoff = f"duplicate — previous intake {prior_id} is still routing"
        outcome = "duplicate"
    text_out = _receipt(
        label="accepted (duplicate)",
        reference=reference,
        sender=sender,
        bot_id=bot_id,
        handoff=handoff,
        assigned_bot=assigned,
        evidence=evidence or "none — no new task",
        next_check_at=next_check_at,
    )
    _audit(sender, "denied", resources, "duplicate")
    await _say(slack, channel, text_out, thread_ts)
    return IntakeOutcome(
        handled=True,
        status=outcome,
        intake_id=prior_id,
        reason="duplicate",
        assigned_bot=assigned,
        target=str(row.get("target") or ""),
        evidence=evidence,
        next_check_at=next_check_at,
    )
