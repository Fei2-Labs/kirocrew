"""A yes under Trust covers a cloud service for the session, never a local delete.

Upstream's Trust remembers one yes per CLI and service (``soft_confirm.service_label``)
for the rest of the chat's session. The fail-closed rows
(``soft_confirm_local.FAIL_CLOSED_ROW_IDS``: a recursive delete under home,
``find -delete``, a Docker prune, a compose volume teardown) are kept out of that
memory: each call asks again, because a yes to one target is no yes to the next and
none can be undone. Every surface that passes the session's ``allowed`` services
reaches the decision through ``soft_confirm``; the last test holds that.

Nothing here deletes anything: only the decision functions run, against directories
made in a temporary home.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kiro_crew import person_ask, tool_permission
from kiro_crew.dashboard import session_approvals
from kiro_crew.security import soft_confirm
from kiro_crew.security import soft_confirm_local as local

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "kiro_crew"


@pytest.fixture(autouse=True)
def _fresh_caches():
    soft_confirm.reset_cache()
    yield
    soft_confirm.reset_cache()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "home"
    (root / "Documents").mkdir(parents=True)
    (root / "Pictures").mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("USERPROFILE", str(root))
    monkeypatch.setattr(local, "_scratch_roots", lambda _home: [os.path.realpath(scratch)])
    return root


@pytest.fixture(autouse=True)
def _nothing_off():
    off = soft_confirm.OffState(
        all_off=False, off_ids=frozenset(), on_ids=frozenset(), hold_under_yolo=False
    )
    with patch.object(soft_confirm, "off_state", return_value=off):
        yield


def _shell(command: str) -> SimpleNamespace:
    return SimpleNamespace(
        is_shell=True,
        tool_input=json.dumps({"command": command}),
        title="Run",
        tool_kind="execute",
        request_id="r1",
    )


async def _chat_session(commands: list[str]) -> list[bool]:
    """Run *commands* as one Trust session of the owner's chat: each held call asks,
    and its yes is kept the way every card keeps it. Returns whether each one asked."""
    slot = SimpleNamespace()
    asked = []
    for command in commands:
        event = _shell(command)
        allowed = session_approvals.cloud_services(slot)
        term = await person_ask.needs_person(event, soft_confirm=True, allowed=allowed)
        asked.append(term == soft_confirm.TERM)
        if term == soft_confirm.TERM:
            services = await soft_confirm.held_services(event, allowed)
            session_approvals.remember(slot, session_approvals.held_kinds(services))
    return asked


async def _ladder_session(commands: list[str]) -> list[bool]:
    """The same session as the permission ladder reads it (``Policy.session_kinds``)."""
    kinds: set[str] = set()
    policy = SimpleNamespace(session_kinds=lambda: frozenset(kinds))
    asked = []
    with patch.object(tool_permission, "_mode_of", return_value="trust"):
        for command in commands:
            event = _shell(command)
            allowed = tool_permission._allowed_services(policy)
            held = bool(await soft_confirm.held(event, allowed))
            asked.append(held)
            if held:
                services = await soft_confirm.held_services(event, allowed)
                kinds.update(session_approvals.held_kinds(services))
    return asked


_SESSIONS = [_chat_session, _ladder_session]

_LOCAL_PAIRS = {
    "the same delete twice": ["rm -rf ~/Documents", "rm -rf ~/Documents"],
    "two different deletes": ["rm -rf ~/Documents", "rm -rf ~/Pictures"],
    "rm then find -delete": ["rm -rf ~/Documents", "find ~/Pictures -delete"],
    "two docker prune kinds": ["docker volume prune -f", "docker image prune -a -f"],
    "the same docker prune twice": ["docker system prune -f", "docker system prune -f"],
    "two compose teardowns": ["docker compose down -v", "docker compose down --volumes"],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("session", _SESSIONS, ids=lambda f: f.__name__)
@pytest.mark.parametrize("commands", list(_LOCAL_PAIRS.values()), ids=list(_LOCAL_PAIRS))
async def test_a_local_irreversible_command_asks_every_time(home, session, commands) -> None:
    assert await session(commands) == [True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("session", _SESSIONS, ids=lambda f: f.__name__)
async def test_a_cloud_service_asks_once_a_session(session) -> None:
    commands = [
        "gcloud active-directory domains delete d1",
        "gcloud active-directory peerings delete p1",
    ]
    assert await session(commands) == [True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("session", _SESSIONS, ids=lambda f: f.__name__)
async def test_a_cloud_yes_does_not_cover_a_local_delete_on_the_same_line(home, session) -> None:
    line = "gcloud active-directory domains delete d1 && rm -rf ~/Documents"
    assert await session([line, line]) == [True, True]
    assert await session([line, "gcloud active-directory domains delete d2"]) == [True, False]


@pytest.mark.asyncio
async def test_a_local_card_offers_and_keeps_no_session_scope(home) -> None:
    for command in ["rm -rf ~/Documents", "docker volume prune -f", "docker compose down -v"]:
        event = _shell(command)
        assert await soft_confirm.held_services(event) == ()
        assert session_approvals.held_kinds(await soft_confirm.held_services(event)) == ()


@pytest.mark.asyncio
async def test_a_stored_label_never_answers_a_local_row(home) -> None:
    """Even a session that somehow holds the local row's label still asks."""
    allowed = frozenset({"rm", "find", "docker", "docker compose", "docker-compose"})
    for command, row in [
        ("rm -rf ~/Documents", local.RM_ROW_ID),
        ("find ~/Documents -delete", local.FIND_ROW_ID),
        ("docker volume prune -f", "docker-prune"),
        ("docker compose down -v", "docker-compose-down-volumes"),
    ]:
        event = _shell(command)
        assert await soft_confirm.held(event, allowed) == soft_confirm.TERM
        assert (await soft_confirm.card_mark(event, allowed))["soft_confirm"] == row
        assert (await soft_confirm.tier_labels(event, allowed))["soft_confirm"] == row
        mark = await person_ask.soft_card_mark(soft_confirm.TERM, event, allowed)
        assert mark["soft_confirm"] == row
        phrases = await person_ask.held_phrases(event, soft_confirm=True, allowed=allowed)
        assert phrases == [soft_confirm.HELD_PHRASE]


def test_every_fail_closed_row_is_kept_out_of_the_session() -> None:
    for row in soft_confirm.catalog().rows:
        assert soft_confirm.session_coverable(row) is (row.id not in local.FAIL_CLOSED_ROW_IDS)


def test_only_soft_confirm_compares_a_row_to_the_sessions_services() -> None:
    """A surface that compared ``service_label`` to its ``allowed`` set itself would skip
    :func:`soft_confirm.session_coverable`; every surface hands *allowed* to
    ``soft_confirm`` (``held``, ``held_services``, ``card_mark``, ``tier_labels``) or to
    ``person_ask``, which does."""
    pattern = re.compile(r"\bservice_label\(")
    owner = SRC / "security" / "soft_confirm.py"
    readers = [
        path.relative_to(ROOT).as_posix()
        for path in SRC.rglob("*.py")
        if path != owner and pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert readers == []
