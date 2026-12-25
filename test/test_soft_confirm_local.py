"""Local irreversible deletes ask a person and are refused with nobody to ask.

Covers ``security.soft_confirm_local`` (a recursive delete under home outside the
agent's working area, ``find -delete``), the catalog's Docker rows, the
``person_ask`` answer for every combination of a person present or not, YOLO on or
off and the owner's "ask under YOLO too" setting on or off, the unattended ladder's
refusal, the card's withheld Always allow, and the owner-only route that writes the
setting. Nothing here deletes anything: only the decision functions run, against
directories made in a temporary home.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from dashboard_owner_helpers import as_owner

from kiro_crew import person_ask, platform_compat
from kiro_crew.dashboard.handlers.soft_confirm_rows import (
    api_soft_confirm_list,
    api_soft_confirm_yolo_hold,
)
from kiro_crew.security import soft_confirm
from kiro_crew.security import soft_confirm_local as local

RM = local.RM_ROW_ID
FIND = local.FIND_ROW_ID


@pytest.fixture(autouse=True)
def _fresh_caches():
    soft_confirm.reset_cache()
    yield
    soft_confirm.reset_cache()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder with a plain data tree, a repository, a linked worktree and scratch."""
    root = tmp_path / "home"
    (root / "My-Apps" / "proj" / ".git").mkdir(parents=True)
    (root / "My-Apps" / "proj" / "build").mkdir()
    (root / "My-Apps" / "plain" / "node_modules").mkdir(parents=True)
    (root / "wt" / "fix-1").mkdir(parents=True)
    (root / "wt" / "fix-1" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    (root / "Documents").mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("HOME", str(root))
    # ``os.path.expanduser`` reads USERPROFILE, not HOME, on Windows.
    monkeypatch.setenv("USERPROFILE", str(root))
    # The temporary home itself lives under the system temp dir, which is a scratch
    # root; only the scratch tree named here counts as one in these tests.
    monkeypatch.setattr(local, "_scratch_roots", lambda _home: [os.path.realpath(scratch)])
    return root


def _ids(command: str) -> list[str]:
    return [row.id for row in soft_confirm.matching_rows(command)]


def _shell(command: str) -> SimpleNamespace:
    return SimpleNamespace(
        is_shell=True,
        tool_input=json.dumps({"command": command}),
        title="Run",
        tool_kind="execute",
        request_id="r1",
    )


def _off(*, hold: bool = False, off=()) -> soft_confirm.OffState:
    return soft_confirm.OffState(
        all_off=False, off_ids=frozenset(off), on_ids=frozenset(), hold_under_yolo=hold
    )


# ── the matcher ──


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf ~/My-Apps && ln -s /data/My-Apps ~/My-Apps",
        "rm -r ~/Documents",
        "rm -fr ~/Documents",
        "rm -Rf ~/Documents",
        "rm --recursive --force ~/Documents",
        "rm -rf $HOME/Documents",
        "rm -rf ${HOME}/Documents",
        'rm -rf "$HOME/Documents"',
        "rm -rf '~'/Documents",
        "rm -rf ~/My-Apps/proj",
        "rm -rf ~/My-Apps/*",
        "rm -rf -- ~/Documents",
        "sudo rm -rf ~/Documents",
        "sudo -u me rm -rf ~/Documents",
        "env X=1 rm -rf ~/Documents",
        "sh -c 'rm -rf ~/Documents'",
        'bash -lc "cd ~ && rm -rf Documents"',
        "cd ~ && rm -rf Documents",
        "cd ~/My-Apps; rm -rf proj",
        "cd $HOME/My-Apps && rm -rf ../Documents",
        "true; rm -rf ~/Documents",
        "ls | rm -rf ~/Documents",
        "rm -rf ~",
        "rm -r ~/",
    ],
)
def test_a_recursive_delete_under_home_is_held(home: Path, command: str) -> None:
    assert RM in _ids(command)


def test_an_absolute_path_under_home_is_held(home: Path) -> None:
    assert _ids(f"rm -rf {home.as_posix()}/Documents") == [RM]


@pytest.mark.parametrize(
    "command",
    [
        "find ~/My-Apps -name '*.log' -delete",
        "find -L ~/Documents -type f -delete",
        "find ~/Documents -exec rm -rf {} +",
        "find ~/Documents -execdir rm {} ;",
        "cd ~ && find Documents -delete",
    ],
)
def test_a_find_delete_under_home_is_held(home: Path, command: str) -> None:
    assert _ids(command) == [FIND]


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf ~/My-Apps/proj/build",  # below the top of a git work tree
        "rm -rf ~/My-Apps/proj/src/old",
        "rm -rf ~/My-Apps/plain/node_modules",  # build output
        "rm -rf ~/wt/fix-1",  # a linked worktree
        "rm -rf build dist",  # relative, no cd: inside the agent's working directory
        "rm -rf ./out",
        "rm -rf /tmp/x",  # outside home
        "rm -rf /data/My-Apps",
        "rm ~/Documents/file.txt",  # not recursive
        "rm -f ~/Documents/file.txt",
        "find ~/Documents -name '*.log'",  # no delete
        "find ~/My-Apps/proj/src -name '*.pyc' -delete",
        "echo rm -rf ~/Documents",  # data, not a command
        "git commit -m 'rm -rf ~/Documents'",
        "grep -r 'rm -rf ~' .",
        "cat <<'EOF'\nrm -rf ~/Documents\nEOF",
        "rm -rf $DIR/x",  # unknown variable
        "cd - && rm -rf Documents",  # unknown directory
    ],
)
def test_work_inside_the_agents_own_area_is_not_held(home: Path, command: str) -> None:
    assert _ids(command) == []


def test_scratch_is_not_held(home: Path, tmp_path: Path) -> None:
    assert _ids(f"rm -rf {(tmp_path / 'scratch').as_posix()}/run-1") == []


@pytest.mark.skipif(
    platform_compat.IS_WINDOWS, reason="creating a symlink needs a privilege on Windows"
)
def test_a_symlink_is_judged_where_it_lands(home: Path, tmp_path: Path) -> None:
    outside = tmp_path / "data" / "ws"
    outside.mkdir(parents=True)
    (home / "ws").symlink_to(outside)
    (tmp_path / "scratch" / "docs").symlink_to(home / "Documents")
    docs = (tmp_path / "scratch" / "docs").as_posix()
    # A home name that leads outside home deletes outside home.
    assert _ids("rm -rf ~/ws/sub") == []
    # A link outside home whose contents are under home is held when followed.
    assert _ids(f"rm -rf {docs}/") == [RM]
    assert _ids(f"rm -rf {docs}/*") == [RM]
    # rm on the link itself removes only the link.
    assert _ids(f"rm -rf {docs}") == []
    (home / "docs-link").symlink_to(home / "Documents")
    assert _ids("rm -rf ~/docs-link") == []
    assert _ids("rm -rf ~/docs-link/") == [RM]


def test_a_line_naming_rm_is_read_fresh_not_from_the_cache(home: Path) -> None:
    assert _ids("rm -rf ~/Later") == [RM]
    (home / "Later" / ".git").mkdir(parents=True)
    (home / "Later" / "x").mkdir()
    assert _ids("rm -rf ~/Later/x") == []
    assert soft_confirm._cached_rows.cache_info().currsize == 0


def test_the_local_rows_are_listed_with_their_labels() -> None:
    rows = {row.id: row for row in soft_confirm.catalog().rows}
    assert {RM, FIND, *local.DOCKER_ROW_IDS} <= set(rows)
    assert soft_confirm.rule_label(rows[RM]) == local.ROW_LABELS[RM]
    assert local.FAIL_CLOSED_ROW_IDS == {RM, FIND, *local.DOCKER_ROW_IDS}


def test_a_root_allow_names_the_local_row() -> None:
    assert soft_confirm.allow_for(soft_confirm.SCOPE_ROOT, RM, "rm -r") == {
        "scope": "root",
        "rule": RM,
        "words": ["rm", "-r"],
    }


# ── who is asked: every combination ──

_DELETE = "rm -rf ~/Documents"
_PRUNE = "docker volume prune -f"
_CLOUD = "aws s3 rb s3://bucket --force"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [_DELETE, _PRUNE])
@pytest.mark.parametrize(
    "person,yolo,hold,want_held",
    [
        # A person is there and YOLO is off: the card asks (as for every row).
        (True, False, False, True),
        (True, False, True, True),
        # A person is there under YOLO: YOLO runs it, unless the owner made it ask.
        (True, True, False, False),
        (True, True, True, True),
        # Nobody to ask and no YOLO reaching the call: held, so refused.
        (False, False, False, True),
        (False, False, True, True),
        # Nobody to ask on a surface YOLO reaches (a YOLO chat's background turn):
        # YOLO runs it, unless the owner made it ask, and then it is refused.
        (False, True, False, False),
        (False, True, True, True),
    ],
)
async def test_every_combination(home, command, person, yolo, hold, want_held) -> None:
    soft = person and not yolo  # what every surface passes: a person and no YOLO
    with patch.object(soft_confirm, "off_state", return_value=_off(hold=hold)):
        term = await person_ask.needs_person(_shell(command), soft_confirm=soft, yolo=yolo)
        phrases = await person_ask.held_phrases(_shell(command), soft_confirm=soft, yolo=yolo)
    assert (term == soft_confirm.TERM) is want_held
    assert (phrases == [soft_confirm.HELD_PHRASE]) is want_held


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", [False, True])
async def test_a_cloud_row_keeps_its_recorded_behaviour(hold: bool) -> None:
    """Only the local rows fail closed; a cloud row with nobody to ask still runs."""
    with patch.object(soft_confirm, "off_state", return_value=_off(hold=hold)):
        assert await person_ask.needs_person(_shell(_CLOUD)) == ""
        assert await person_ask.needs_person(_shell(_CLOUD), yolo=True) == ""


@pytest.mark.asyncio
async def test_a_row_the_owner_turned_off_runs_everywhere(home: Path) -> None:
    with patch.object(soft_confirm, "off_state", return_value=_off(hold=True, off={RM})):
        assert await person_ask.needs_person(_shell(_DELETE)) == ""
        assert await person_ask.needs_person(_shell(_DELETE), yolo=True) == ""


def test_the_setting_is_the_one_switch_for_yolo() -> None:
    assert soft_confirm.yolo_answers_local(_off()) is True
    assert soft_confirm.yolo_answers_local(_off(hold=True)) is False


def test_the_card_offers_no_always_allow_only_while_the_setting_is_on() -> None:
    assert soft_confirm.always_withheld(RM, _off()) is False
    assert soft_confirm.always_withheld(RM, _off(hold=True)) is True
    assert soft_confirm.always_withheld("docker-prune", _off(hold=True)) is True
    assert soft_confirm.always_withheld("aws-s3-rm-rb", _off(hold=True)) is False


# ── the ladder: refused with nobody to ask ──


class _Wire:
    def __init__(self, log: list) -> None:
        self.log = log

    async def allow(self, ask, stopping=None) -> bool:
        self.log.append("allow")
        return True

    async def refuse(self, ask, notice) -> None:
        self.log.append("reject")


class _Audit:
    def refused(self, ask, refusal) -> None: ...

    def approved(self, ask, settled) -> None: ...

    def declined(self, ask, refusal, tier) -> None: ...


class _Gate:
    def judge(self, ask):
        return None


class _Grant:
    async def offer(self, ask):
        from kiro_crew.tool_permission import Evidence, Hit

        return Hit("parent_policy_auto", Evidence.NONE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "yolo,hold,want",
    [
        (False, False, ["reject"]),
        (False, True, ["reject"]),
        (True, False, ["allow"]),
        (True, True, ["reject"]),
    ],
)
async def test_an_unattended_ladder_grant_no_longer_answers_a_local_delete(
    home, yolo, hold, want
) -> None:
    """A headless sub-agent's or cron grant does not answer it: refused, unless YOLO may."""
    from kiro_crew.tool_permission import GATE_GRANT, Ask, Policy, Refusal, settle

    log: list = []
    policy = Policy(
        gate=_Gate(),
        audit=_Audit(),
        otherwise=Refusal.host("headless", "x", "policy"),
        grants=(GATE_GRANT, _Grant()),
    )
    override = MagicMock()
    override.is_active.return_value = yolo
    with (
        patch.object(soft_confirm, "off_state", return_value=_off(hold=hold)),
        patch("kiro_crew.safety_override.safety_override", return_value=override),
        patch("kiro_crew.sel.sel", return_value=MagicMock()),
    ):
        await settle(Ask(_shell(_DELETE), _Wire(log), "subagent:1"), policy)
    assert log == want


@pytest.mark.asyncio
@pytest.mark.parametrize("hold,want_asked", [(False, False), (True, True)])
async def test_a_person_under_yolo_is_asked_only_with_the_setting_on(
    home, hold, want_asked
) -> None:
    from kiro_crew.tool_permission import GATE_GRANT, Answer, Ask, Policy, Refusal, settle

    log: list = []
    asked: list = []

    class _Person:
        name = "callback"
        attended = True

        async def ask(self, ask) -> Answer:
            asked.append(ask)
            return Answer(approved=True)

    policy = Policy(
        gate=_Gate(),
        audit=_Audit(),
        otherwise=Refusal.host("headless", "x", "policy"),
        grants=(GATE_GRANT, _Grant()),
        responders=(_Person(),),
        soft_confirm=True,
    )
    override = MagicMock()
    override.is_active.return_value = True
    with (
        patch.object(soft_confirm, "off_state", return_value=_off(hold=hold)),
        patch("kiro_crew.safety_override.safety_override", return_value=override),
        patch("kiro_crew.sel.sel", return_value=MagicMock()),
    ):
        await settle(Ask(_shell(_PRUNE), _Wire(log), "subagent:1"), policy)
    assert bool(asked) is want_asked
    assert log == ["allow"]


# ── the owner-only setting ──


@pytest.fixture
def keystone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    return tmp_path / "denied_commands.json"


def _client() -> TestClient:
    app = web.Application()
    app.router.add_get("/api/security/soft-confirm", api_soft_confirm_list)
    app.router.add_patch("/api/security/soft-confirm-yolo-hold", api_soft_confirm_yolo_hold)
    return TestClient(TestServer(as_owner(app)))


@pytest.mark.asyncio
async def test_the_owner_turns_the_setting_on_and_off(keystone: Path) -> None:
    keystone.write_text(json.dumps({"enabled_ids": ["x"]}), encoding="utf-8")
    with patch("kiro_crew.dashboard.handlers.security._sel", return_value=MagicMock()):
        async with _client() as client:
            listed = await (await client.get("/api/security/soft-confirm")).json()
            assert listed["local_hold_under_yolo"] is False
            resp = await client.patch(
                "/api/security/soft-confirm-yolo-hold", json={"enabled": True}
            )
            assert resp.status == 200
            assert (await resp.json())["local_hold_under_yolo"] is True
            saved = json.loads(keystone.read_text(encoding="utf-8"))
            assert saved == {"enabled_ids": ["x"], soft_confirm.HOLD_UNDER_YOLO_KEY: True}
            assert soft_confirm.off_state().hold_under_yolo is True
            resp = await client.patch(
                "/api/security/soft-confirm-yolo-hold", json={"enabled": False}
            )
            assert resp.status == 200
    assert soft_confirm.off_state().hold_under_yolo is False


@pytest.mark.asyncio
async def test_only_the_owner_may_change_the_setting(keystone: Path) -> None:
    with patch("kiro_crew.dashboard.handlers.security._sel", return_value=MagicMock()):
        async with _client() as client:
            resp = await client.patch(
                "/api/security/soft-confirm-yolo-hold",
                json={"enabled": False},
                headers={"X-Test-App": "some-app"},
            )
            assert resp.status == 403
            bad = await client.patch("/api/security/soft-confirm-yolo-hold", json={"enabled": 1})
            assert bad.status == 400
    assert not keystone.exists()


def test_a_hand_edit_of_the_setting_is_a_security_change() -> None:
    """An edit of the file is pending on Settings until the owner applies it."""
    from kiro_crew.config.loosening_provenance import _SECURITY_KEYS, LEAF_DENIED_COMMANDS

    assert soft_confirm.HOLD_UNDER_YOLO_KEY in _SECURITY_KEYS[LEAF_DENIED_COMMANDS]


def test_off_state_reads_the_setting_and_ignores_junk(keystone: Path) -> None:
    keystone.write_text(json.dumps({soft_confirm.HOLD_UNDER_YOLO_KEY: "yes"}), encoding="utf-8")
    assert soft_confirm.off_state().hold_under_yolo in (True, False)
    keystone.write_text(json.dumps({soft_confirm.HOLD_UNDER_YOLO_KEY: True}), encoding="utf-8")
    assert soft_confirm.off_state().hold_under_yolo is True
