"""The answer a webhook caller that asked to ``wait`` gets back with its receipt.

``hooks.return_answer`` turns it on; a ``wait`` value is clamped, never refused; the
run's text is the delivered (redacted) answer, capped.

:mod:`kiro_crew.dashboard.handlers.hooks` is this module's facade: callers and tests import
and patch every name through it, and a write there reaches this module too
(:mod:`kiro_crew._facade_mirror`). This module never imports the facade.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from kiro_crew import webhooks
from kiro_crew.config.loader import KiroCrewConfig
from kiro_crew.dashboard.body_numbers import body_int

logger = logging.getLogger("kiro_crew.dashboard.handlers.hooks")

#: The longest a caller's ``wait`` may hold its request open for the answer.
_HOOK_ANSWER_WAIT_MAX = 300

#: The most answer characters a ``wait`` response carries.
_HOOK_ANSWER_MAX_CHARS = 20_000

#: Run outcomes whose text is the agent's answer; any other carries none.
_HOOK_ANSWER_OUTCOMES = frozenset({webhooks.OUTCOME_COMPLETED, webhooks.OUTCOME_DEGRADED})


def _answer_return_enabled() -> bool:
    """Whether ``hooks.return_answer`` is the JSON boolean ``true``.

    Off when config cannot be read, so an unreadable ``config.json`` never turns
    the answer on.
    """
    try:
        loaded = KiroCrewConfig.load()
    except Exception:
        logger.debug("webhook answer setting unreadable; answer off", exc_info=True)
        return False
    if getattr(loaded, "_base_unreadable", False) or getattr(loaded, "_overlay_unreadable", False):
        return False
    section = loaded.hooks if isinstance(loaded.hooks, dict) else {}
    return section.get("return_answer") is True


def _answer_wait(raw: object, enabled: bool) -> tuple[int, str]:
    """``(seconds to wait, warning)`` for the body's ``wait`` value.

    Never a refusal: a value that cannot be honoured is dropped and named in the
    warning, and the call keeps the plain accept receipt.
    """
    if not enabled:
        return 0, "wait ignored: hooks.return_answer is off"
    if isinstance(raw, bool):
        return 0, "wait ignored: not a whole number of seconds"
    try:
        secs = body_int(raw)
    except (TypeError, ValueError):
        return 0, "wait ignored: not a whole number of seconds"
    if secs <= 0:
        return 0, ""
    if secs > _HOOK_ANSWER_WAIT_MAX:
        return _HOOK_ANSWER_WAIT_MAX, f"wait capped at {_HOOK_ANSWER_WAIT_MAX} seconds"
    return secs, ""


async def _wait_for_answer(task: asyncio.Task[Any], secs: float) -> tuple[str, str] | None:
    """The run's ``(outcome, redacted answer)`` if it ends within *secs*, else ``None``.

    ``asyncio.wait`` never cancels *task*: on a timeout, or when the caller hangs
    up and this await is cancelled, the run goes on and delivers as before.
    """
    done, _pending = await asyncio.wait({task}, timeout=secs)
    if task not in done or task.cancelled() or task.exception() is not None:
        return None
    result = task.result()
    if not (isinstance(result, tuple) and len(result) == 2):
        return None
    return str(result[0]), str(result[1])


async def _answer_fields(body: dict[str, Any], task: asyncio.Task[Any]) -> dict[str, Any]:
    """The fields a ``wait`` call adds to the accept receipt.

    Opt-in: called only when the body names ``wait``, so a call without it takes
    exactly the path it took before. The setting is read off the event loop; a
    finished run replaces ``status`` with ``completed`` and carries the text the
    run delivers, after the same redaction.
    """
    enabled = await asyncio.to_thread(_answer_return_enabled)
    secs, warning = _answer_wait(body["wait"], enabled)
    fields: dict[str, Any] = {"warning": warning} if warning else {}
    answer = await _wait_for_answer(task, secs) if secs else None
    if answer is not None:
        outcome, text = answer
        fields.update(status="completed", outcome=outcome)
        # A run that did not finish its turn carries no answer: its text is a
        # failure detail for the owner's notifications, and the caller gets the
        # outcome alone, as the status read answers.
        if outcome not in _HOOK_ANSWER_OUTCOMES:
            return fields
        fields["answer"] = text[:_HOOK_ANSWER_MAX_CHARS]
        if len(text) > _HOOK_ANSWER_MAX_CHARS:
            fields["answerTruncated"] = True
    return fields
