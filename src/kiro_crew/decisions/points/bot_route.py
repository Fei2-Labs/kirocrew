"""``bot.route`` -- which listed Bot should take this task?

A front-desk Bot (one whose owner lists Bots it hands tasks to, ``delegates_to``)
may hand a task on without naming the Bot: ``session_create`` with ``agent:
"auto"``. This point asks the decision model which Bot on the desk's list fits the
task, and whether any does. RFC ``rfc-bot-delegates-to-specialist-bots`` section 5.4.

State and questions
-------------------
The state is the task as the desk wrote it (title and brief) and the roster: each
listed Bot's name and the start of its owner-written description. Nothing else is
sent, so the point needs no extra-data scope. Two questions: ``pick``, a
``Choice`` over the listed names, and ``fits``, a ``Noul`` "does any Bot in
``roster`` fit this task?".

Reading
-------
``fits`` below :data:`FITS_MIN`, or a ``pick`` probability below :data:`PICK_MIN`,
is no route: the caller answers the desk ``route_unsure`` with the best guess and
the list, and the desk names one or asks the person. A ``Choice`` answer carries
only its winner, so the best guess is the one name offered, never a ranking.

Off, denied or failed
---------------------
Consent off, the governance row (``capabilities.decisions``, ``points:bot.route``)
denying, an unsampled session, or any gate refusal: :func:`route` returns ``None``
and the caller refuses ``auto`` with ``route_unavailable``, so the desk names a Bot.

Records
-------
The gate writes the CALL row. :func:`record_outcome` writes the OUTCOME row (the
picked Bot, both probabilities, whether it routed) and publishes it under the
desk's session key, so the strip rides on the desk's next reply.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from kiro_crew import decisions as core
from kiro_crew.decisions import log as _log
from kiro_crew.decisions.types import Answer, Choice, Noul, Question

logger = logging.getLogger(__name__)

POINT = "bot.route"
PICK_ID = "pick"
FITS_ID = "fits"

#: ``fits`` below this is no route: no Bot on the list fits the task.
FITS_MIN = 0.3
#: A ``pick`` probability below this is no route: the model is not sure which Bot.
PICK_MIN = 0.5

#: Characters of each Bot's description sent as its role, and of the task.
ROLE_MAX_CHARS = 200
TASK_MAX_CHARS = 2000

OUTCOMES_MODULE = "kiro_crew.decisions.outcomes"
PUBLISH_ATTR = "publish"


@dataclass(frozen=True)
class RosterEntry:
    """One listed Bot as the model sees it: its name and the start of its role."""

    name: str
    role: str


@dataclass(frozen=True)
class Route:
    """What the model answered: the best guess, its probability, P(any fits), and
    whether that clears both thresholds."""

    turn_id: str
    pick: str
    p: float | None
    fits: float | None
    routed: bool
    latency_ms: int


def build_state(title: str, brief: str, roster: Sequence[RosterEntry]) -> dict[str, Any]:
    """The task and the roster, bounded. No other field is sent."""
    task = "\n\n".join(part for part in (title.strip(), brief.strip()) if part)
    return {
        "task": task[:TASK_MAX_CHARS],
        "roster": [
            {"name": entry.name, "role": entry.role.strip()[:ROLE_MAX_CHARS]} for entry in roster
        ],
    }


def questions(names: Sequence[str]) -> list[Question]:
    """``pick`` over *names* and ``fits``."""
    return [
        Choice(
            PICK_ID,
            "Which Bot in `roster` should take the task in `task`? Each Bot's `role` "
            "says what its owner set it up to do.",
            options=list(names),
        ),
        Noul(
            FITS_ID,
            "Does any Bot in `roster` fit the task in `task`?",
            true_means="At least one Bot's role covers this task.",
            false_means="No Bot's role covers this task.",
        ),
    ]


def read_route(answers: Any, names: Sequence[str]) -> tuple[str, float | None, float | None]:
    """``(pick, p, fits)`` from *answers*; ``pick`` is ``""`` unless an offered name."""
    if not isinstance(answers, dict):
        return "", None, None
    pick_answer = answers.get(PICK_ID)
    fits_answer = answers.get(FITS_ID)
    pick = ""
    p: float | None = None
    if isinstance(pick_answer, Answer):
        value = pick_answer.value
        if isinstance(value, str) and value in names:
            pick, p = value, pick_answer.p
    fits: float | None = None
    if isinstance(fits_answer, Answer) and isinstance(fits_answer.value, (int, float)):
        fits = float(fits_answer.value)
    return pick, p, fits


def clears(p: float | None, fits: float | None) -> bool:
    """Whether a pick with probability *p* and P(any fits) *fits* is a route."""
    return p is not None and fits is not None and fits >= FITS_MIN and p >= PICK_MIN


async def route(
    title: str,
    brief: str,
    roster: Sequence[RosterEntry],
    *,
    session_key: str | None = None,
    config: Any | None = None,
) -> Route | None:
    """The model's answer for this task, or ``None`` when no answer came.

    ``None`` covers every refusal (consent, governance, sampling, scrub, provider,
    timeout) and an answer outside the offered names. A :class:`Route` with
    ``routed`` false is an answer below the thresholds. Never raises except
    :class:`asyncio.CancelledError`.
    """
    names = [entry.name for entry in roster]
    if not names:
        return None
    turn_id = uuid.uuid4().hex[:16]
    started = time.monotonic()
    try:
        answers = await core.decide(
            POINT,
            build_state(title, brief, roster),
            questions(names),
            session_key=session_key,
            config=config,
            extra={"turn_id": turn_id},
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("bot.route: no answer", exc_info=True)
        return None
    if answers is None:
        return None
    pick, p, fits = read_route(answers, names)
    if not pick:
        return None
    return Route(
        turn_id=turn_id,
        pick=pick,
        p=p,
        fits=fits,
        routed=clears(p, fits),
        latency_ms=int((time.monotonic() - started) * 1000),
    )


def build_outcome(decided: Route) -> dict[str, Any]:
    """The fields the outcome row and the strip share."""
    return {
        "turn_id": decided.turn_id,
        "choice": decided.pick,
        "p": decided.p,
        "fits": decided.fits,
        "routed": decided.routed,
    }


def record_outcome(session_key: str | None, decided: Route) -> dict[str, Any] | None:
    """Write the outcome row, publish it for the desk's next reply, and return it.

    ``None`` when no row was written. Never raises. Blocking filesystem IO.
    """
    try:
        row = _log.build_row(
            point=POINT,
            session_key=session_key,
            latency_ms=decided.latency_ms,
            extra=build_outcome(decided),
        )
        written = _log.append(row)
    except Exception:
        logger.debug("bot.route: could not record the outcome row", exc_info=True)
        return None
    if not written:
        return None
    _publish(session_key, row)
    return row


def _publish(session_key: str | None, row: Mapping[str, Any]) -> None:
    try:
        module = importlib.import_module(OUTCOMES_MODULE)
        publish = getattr(module, PUBLISH_ATTR, None)
        if publish is not None:
            publish(session_key, dict(row))
    except Exception:
        logger.debug("bot.route: could not publish the outcome", exc_info=True)
