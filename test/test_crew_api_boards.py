"""``GET /v1/crew/boards`` and its three reads (``crew_api_boards``).

Each board is a real work ledger in this test's own data home. Which member a ledger's
session runs under is pinned per slot key (``_member_of``), and the roster and the
grant are those of ``test_crew_api_bots``: an app reads the boards a Bot of its grant
leads, the machine owner every board a Bot leads, and a ledger no Bot leads is listed
to nobody.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import test_crew_api_app_credential as kit
import test_crew_api_bots as botkit
import yaml
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from crew_api_published_credential import (  # noqa: F401 -- autouse fixture
    published_credential_holds,
)
from jsonschema import Draft202012Validator
from token_auth_helpers import clear_nonces  # noqa: F401 -- autouse fixture

from kiro_crew import work_ledger as wl
from kiro_crew.dashboard import crew_api_auth
from kiro_crew.dashboard import crew_api_boards as boards
from kiro_crew.dashboard import route_access
from kiro_crew.dashboard.crew_api_scopes import ROUTES
from kiro_crew.dashboard.handlers.core import _SENSITIVE_MASK

audit, clock, store = kit.audit, kit.clock, kit.store
_SPEC = Path(__file__).resolve().parents[1] / "docs/request-for-change/assets/crew-api"
_PATHS = yaml.safe_load((_SPEC / "crew-public.yaml").read_text(encoding="utf-8"))["paths"]

OWNER = botkit.OWNER
REVIEWER, WRITER, PRIVATE = botkit.REVIEWER, botkit.WRITER, botkit.PRIVATE
SECRET, CREDENTIAL_SHAPED = botkit.SECRET, botkit.CREDENTIAL_SHAPED
_grant, _as_app = botkit._grant, botkit._as_app

#: Each ledger's slot key and the member its session runs under ("" for none).
REVIEWER_THREAD = "member-code-reviewer.memory-member-code-reviewer-0a1b2c3d"
REVIEWER_WORKER = "chat-21-1798000021"
PRIVATE_THREAD = "chat-22-1798000022"
PLAIN_CONDUCTOR = "chat-23-1798000023"
WRITER_WORKER = "chat-24-1798000024"
MEMBERS = {
    REVIEWER_THREAD: f"{REVIEWER}-1",
    REVIEWER_WORKER: f"{REVIEWER}-1",
    PRIVATE_THREAD: f"{PRIVATE}-1",
    PLAIN_CONDUCTOR: "",
    WRITER_WORKER: f"{WRITER}-1",
}
ALL_PATHS = (boards.BOARDS_PATH, boards.BOARD_PATH, boards.ITEMS_PATH, boards.ITEM_PATH)


@pytest.fixture
def world(tmp_path, monkeypatch) -> SimpleNamespace:
    """Ledgers in a data home of this test's own, led as :data:`MEMBERS` says."""
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "home"))
    cfg = botkit._cfg()
    monkeypatch.setattr(boards.KiroCrewConfig, "load", lambda: cfg)
    monkeypatch.setattr(boards, "_member_of", lambda key: MEMBERS.get(key, ""))
    monkeypatch.setattr(boards, "_id_key", lambda: b"k" * 32)
    seen = SimpleNamespace(items={})
    for key in (REVIEWER_THREAD, PRIVATE_THREAD, PLAIN_CONDUCTOR):
        wl.ensure_conductor(key, goal=f"goal of {key}")
    seen.items["first"] = _create(REVIEWER_THREAD, f"review the gate for {REVIEWER_WORKER}")
    seen.items["second"] = _create(
        REVIEWER_THREAD, "rotate the key", acceptance={"kind": "file", "path": CREDENTIAL_SHAPED}
    )
    wl.apply_conductor_action(
        REVIEWER_THREAD, "decide", item_id=seen.items["second"], decision=CREDENTIAL_SHAPED
    )
    seen.items["closed"] = _create(REVIEWER_THREAD, "done long ago")
    wl.apply_conductor_action(
        REVIEWER_THREAD, "close", item_id=seen.items["closed"], state="abandoned", decision="old"
    )
    seen.items["private"] = _create(PRIVATE_THREAD, "the owner's own task")
    seen.items["plain"] = _create(PLAIN_CONDUCTOR, "a conductor chat's task")
    return seen


def _create(slot_key: str, title: str, acceptance: dict | None = None) -> str:
    wl.ensure_conductor(slot_key)
    result = wl.apply_conductor_action(
        slot_key,
        "create",
        title=title,
        acceptance=acceptance or {"kind": "pr_checks", "pr": "TBD", "repo": "o/r"},
    )
    item = result["item"]
    return str(item.item_id if hasattr(item, "item_id") else item["item_id"])


def _board_id(slot_key: str) -> str:
    return boards._board_id(b"k" * 32, slot_key)


def _request(path: str, query: str = "", **match: str) -> web.Request:
    app = web.Application()
    app["state"] = SimpleNamespace(owner_id=OWNER, _slots={})
    url = path
    for name, value in match.items():
        url = url.replace("{" + name + "}", value)
    request = make_mocked_request(
        "GET", url + (f"?{query}" if query else ""), app=app, match_info=match
    )
    request["app"] = ""
    request["user"] = OWNER
    return request


_HANDLERS = {
    boards.BOARDS_PATH: boards.api_boards,
    boards.BOARD_PATH: boards.api_board,
    boards.ITEMS_PATH: boards.api_board_items,
    boards.ITEM_PATH: boards.api_board_item,
}


async def _call(request: web.Request, path: str) -> tuple[int, Any]:
    response = await _HANDLERS[path](request)
    assert response.headers["X-Request-Id"].startswith("req_")
    assert response.headers["Crew-API-Version"] == "1.0"
    return response.status, json.loads(response.body)


def _valid(body: Any, schema: str) -> None:
    Draft202012Validator(
        {"$ref": f"#/components/schemas/{schema}", "components": botkit._COMPONENTS}
    ).validate(body)


# ── the routes, their rows and the spec ──────────────────────────────────────


@pytest.mark.parametrize("path", ALL_PATHS)
def test_each_read_is_served_to_the_owner_and_to_an_app_holding_work_read(path) -> None:
    key = ("GET", path)
    assert ROUTES[key].scopes == frozenset({"work:read"})
    assert key in crew_api_auth.APP_SERVED_ROUTES
    assert path in crew_api_auth.OWNER_ONLY_PUBLIC_ROUTES
    assert route_access.ROUTES[key].action == crew_api_auth.OWNER_ONLY_PUBLIC_ROUTES[path]
    operation = _PATHS[path]["get"]
    assert operation["x-crew-status"] == "available"
    assert operation["x-crew-scope"] == "work:read"


# ── token auth: which credentials reach the handler ──────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ALL_PATHS)
async def test_work_read_is_needed_and_enough(store, clock, path) -> None:
    url = path.replace("{board_id}", "board_x").replace("{item_id}", "it_00000000")
    tokens = _grant(store, clock, [REVIEWER], "work:read")
    resp, _, ran = await kit._send(path=url, headers=kit._bearer(tokens["access_token"]))
    assert (resp.status, ran) == (200, True)
    tokens = _grant(store, clock, [REVIEWER], "bots:read bots:chat")
    resp, _, ran = await kit._send(path=url, headers=kit._bearer(tokens["access_token"]))
    assert (resp.status, ran, kit._error(resp)["code"]) == (403, False, "insufficient_scope")
    resp, _, ran = await kit._send(path=url)
    kit._assert_401(resp, ran)


@pytest.mark.asyncio
async def test_a_paused_grant_is_403_and_a_revoked_one_401_before_the_handler(store, clock) -> None:
    tokens = _grant(store, clock, [REVIEWER], "work:read")
    headers = kit._bearer(tokens["access_token"])
    assert store.update(tokens["grant_id"], pause=True, bots=None, caller=OWNER) is not None
    resp, _, ran = await kit._send(path=boards.BOARDS_PATH, headers=headers)
    assert (resp.status, ran, kit._error(resp)["code"]) == (403, False, "grant_paused")
    assert store.revoke_grant(tokens["grant_id"], caller=OWNER) is True
    resp, _, ran = await kit._send(path=boards.BOARDS_PATH, headers=headers)
    kit._assert_refused(resp, ran, "token_revoked", "The grant was revoked.")


# ── which boards a caller reads ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_owner_lists_every_board_a_bot_leads_and_no_other(world) -> None:
    status, body = await _call(_request(boards.BOARDS_PATH), boards.BOARDS_PATH)
    assert status == 200
    _valid(body, "BoardList")
    leads = {row["id"]: row["lead"] for row in body["data"]}
    assert leads == {_board_id(REVIEWER_THREAD): REVIEWER, _board_id(PRIVATE_THREAD): PRIVATE}
    assert body["has_more"] is False


@pytest.mark.asyncio
async def test_an_app_lists_only_the_boards_a_bot_of_its_grant_leads(world, store, clock) -> None:
    tokens = _grant(store, clock, [REVIEWER], "work:read")
    request = _as_app(_request(boards.BOARDS_PATH), store, tokens)
    status, body = await _call(request, boards.BOARDS_PATH)
    assert status == 200
    [row] = body["data"]
    assert row == {
        "id": _board_id(REVIEWER_THREAD),
        "object": "board",
        "goal": f"goal of {boards._SESSION}",
        "lead": REVIEWER,
        "channel": None,
        "items": {"open": 2, "accepted": 0, "rejected": 0, "abandoned": 1},
    }


@pytest.mark.asyncio
async def test_a_bots_worker_that_conducts_leads_its_board_as_that_bot(world) -> None:
    _create(REVIEWER_WORKER, "a worker's own sub-item")
    status, body = await _call(_request(boards.BOARDS_PATH), boards.BOARDS_PATH)
    assert status == 200
    assert {row["id"]: row["lead"] for row in body["data"]}[_board_id(REVIEWER_WORKER)] == REVIEWER


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [boards.BOARD_PATH, boards.ITEMS_PATH, boards.ITEM_PATH])
async def test_a_board_outside_the_grant_is_the_404_of_a_board_that_does_not_exist(
    world, store, clock, path
) -> None:
    tokens = _grant(store, clock, [REVIEWER], "work:read")
    answers = set()
    for board_id, item in (
        (_board_id(PRIVATE_THREAD), world.items["private"]),
        (_board_id(PLAIN_CONDUCTOR), world.items["plain"]),
        ("board_" + "0" * 32, "it_00000000"),
    ):
        request = _as_app(_request(path, board_id=board_id, item_id=item), store, tokens)
        status, body = await _call(request, path)
        answers.add((status, body["error"]["code"], body["error"]["message"]))
    assert answers == {(404, "not_found", "no such board or item")}


# ── the answers ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reading_one_board_answers_its_counts(world) -> None:
    board_id = _board_id(REVIEWER_THREAD)
    status, body = await _call(_request(boards.BOARD_PATH, board_id=board_id), boards.BOARD_PATH)
    assert status == 200
    _valid(body, "Board")
    assert body["items"] == {"open": 2, "accepted": 0, "rejected": 0, "abandoned": 1}


@pytest.mark.asyncio
async def test_state_filters_and_after_and_limit_page_the_items(world) -> None:
    board_id = _board_id(REVIEWER_THREAD)

    async def _items(query: str) -> tuple[int, Any]:
        return await _call(_request(boards.ITEMS_PATH, query, board_id=board_id), boards.ITEMS_PATH)

    status, body = await _items("state=open&limit=1")
    assert status == 200
    _valid(body, "WorkItemList")
    [first] = [row["id"] for row in body["data"]]
    assert body["has_more"] is True
    status, body = await _items(f"state=open&after={first}")
    [second] = [row["id"] for row in body["data"]]
    assert body["has_more"] is False
    assert {first, second} == {world.items["first"], world.items["second"]}
    status, body = await _items("state=abandoned")
    assert [row["id"] for row in body["data"]] == [world.items["closed"]]
    for bad in ("state=done", "limit=0", "after=it_ffffffff"):
        status, body = await _items(bad)
        assert (status, body["error"]["code"]) == (400, "invalid_request"), bad


@pytest.mark.asyncio
async def test_an_item_answers_the_contracts_fields_and_no_session_key(world) -> None:
    board_id = _board_id(REVIEWER_THREAD)
    item_id = world.items["first"]
    request = _request(boards.ITEM_PATH, board_id=board_id, item_id=item_id)
    status, body = await _call(request, boards.ITEM_PATH)
    assert status == 200
    _valid(body, "WorkItem")
    assert body["title"] == f"review the gate for {boards._SESSION}"
    assert (body["state"], body["worker"], body["status"]) == ("open", None, None)
    assert "history" not in body
    status, listed = await _call(_request(boards.BOARDS_PATH), boards.BOARDS_PATH)
    for text in (json.dumps(body), json.dumps(listed)):
        for key in MEMBERS:
            assert key not in text


@pytest.mark.asyncio
async def test_credential_shaped_text_is_masked_for_an_app_and_not_for_the_owner(
    world, store, clock
) -> None:
    board_id = _board_id(REVIEWER_THREAD)
    item_id = world.items["second"]
    tokens = _grant(store, clock, [REVIEWER], "work:read")
    request = _as_app(_request(boards.ITEM_PATH, board_id=board_id, item_id=item_id), store, tokens)
    status, body = await _call(request, boards.ITEM_PATH)
    assert status == 200
    assert body["decision"] == _SENSITIVE_MASK
    assert body["acceptance"]["path"] == _SENSITIVE_MASK
    assert SECRET not in json.dumps(body)
    request = _request(boards.ITEM_PATH, board_id=board_id, item_id=item_id)
    status, body = await _call(request, boards.ITEM_PATH)
    assert body["decision"] == CREDENTIAL_SHAPED


@pytest.mark.asyncio
async def test_a_bound_worker_is_named_by_its_bot_only_when_the_caller_may_read_it(
    world, store, clock
) -> None:
    item_id = world.items["first"]
    wl.apply_conductor_action(
        REVIEWER_THREAD, "bind", item_id=item_id, worker_session_key=WRITER_WORKER
    )
    board_id = _board_id(REVIEWER_THREAD)
    status, body = await _call(
        _request(boards.ITEM_PATH, board_id=board_id, item_id=item_id), boards.ITEM_PATH
    )
    assert (status, body["worker"]) == (200, WRITER)
    tokens = _grant(store, clock, [REVIEWER], "work:read")
    request = _as_app(_request(boards.ITEM_PATH, board_id=board_id, item_id=item_id), store, tokens)
    status, body = await _call(request, boards.ITEM_PATH)
    assert (status, body["worker"]) == (200, None)


def test_the_session_key_scrub_leaves_ordinary_text_alone() -> None:
    assert boards._scrub("chat-1 and member-x and it_12345678", False) == (
        "chat-1 and member-x and it_12345678"
    )
    assert boards._scrub("bound dashboard:chat-431-1798021511 now", False) == (
        f"bound {boards._SESSION} now"
    )
