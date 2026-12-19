# SPDX-License-Identifier: Apache-2.0
"""``bot.route``: which listed Bot a front desk hands a task to (``decisions/points/bot_route``)."""

from __future__ import annotations

import pytest

from kiro_crew.decisions.points import bot_route
from kiro_crew.decisions.types import Answer, Choice, Noul

ROSTER = [
    bot_route.RosterEntry("design", "Designs screens. " + "x" * 400),
    bot_route.RosterEntry("release", "Cuts releases."),
]


def test_the_state_is_the_task_and_the_roster_only():
    state = bot_route.build_state("  Logo ", "Draw it " * 400, ROSTER)
    assert set(state) == {"task", "roster"}
    assert state["task"].startswith("Logo\n\nDraw it")
    assert len(state["task"]) == bot_route.TASK_MAX_CHARS
    assert state["roster"][0]["name"] == "design"
    assert len(state["roster"][0]["role"]) == bot_route.ROLE_MAX_CHARS


def test_the_questions_are_a_pick_over_the_names_and_a_fits():
    pick, fits = bot_route.questions(["design", "release"])
    assert isinstance(pick, Choice) and pick.id == "pick" and pick.options == ["design", "release"]
    assert isinstance(fits, Noul) and fits.id == "fits"


def test_an_answer_outside_the_names_is_no_pick():
    answers = {"pick": Answer("pick", "ghost", 0.9), "fits": Answer("fits", 0.9, 0.9)}
    assert bot_route.read_route(answers, ["design"]) == ("", None, 0.9)


@pytest.mark.parametrize(
    "p, fits, routed",
    [
        (0.9, 0.9, True),
        (0.5, 0.3, True),
        (0.49, 0.9, False),
        (0.9, 0.29, False),
        (None, 0.9, False),
    ],
)
def test_the_thresholds(p, fits, routed):
    assert bot_route.clears(p, fits) is routed


@pytest.mark.asyncio
async def test_no_answer_and_no_roster_are_none(monkeypatch):
    async def _none(*args, **kwargs):
        return None

    monkeypatch.setattr(bot_route.core, "decide", _none)
    assert await bot_route.route("t", "b", ROSTER, session_key="k") is None
    assert await bot_route.route("t", "b", [], session_key="k") is None


@pytest.mark.asyncio
async def test_a_failing_gate_is_none_and_cancellation_propagates(monkeypatch):
    import asyncio

    async def _boom(*args, **kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(bot_route.core, "decide", _boom)
    assert await bot_route.route("t", "b", ROSTER) is None

    async def _cancel(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(bot_route.core, "decide", _cancel)
    with pytest.raises(asyncio.CancelledError):
        await bot_route.route("t", "b", ROSTER)


def test_the_outcome_row_is_written_and_published(monkeypatch):
    written: list = []
    published: list = []
    monkeypatch.setattr(bot_route._log, "append", lambda row: written.append(row) or True)
    monkeypatch.setattr(
        "kiro_crew.decisions.outcomes.publish", lambda key, row: published.append((key, row))
    )
    decided = bot_route.Route("t1", "design", 0.8, 0.7, True, 12)
    row = bot_route.record_outcome("desk-key", decided)
    assert row is not None and written == [row]
    assert row["point"] == "bot.route"
    assert {k: row[k] for k in ("choice", "p", "fits", "routed")} == {
        "choice": "design",
        "p": 0.8,
        "fits": 0.7,
        "routed": True,
    }
    assert published == [("desk-key", row)]
