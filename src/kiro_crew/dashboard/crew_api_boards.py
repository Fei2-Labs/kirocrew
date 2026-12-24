"""``GET /v1/crew/boards`` and its three reads: the work-ledger boards, read only.

The four read operations of the Crew API's work tag, served on upstream's planned
contract until upstream serves them itself; the fork's divergence entry
``crew-api-work-boards`` in ``.fork-sync.yml`` names upstream's change and says how to
switch.
Each board is one conductor's work ledger, read through the ledger's own readers
(the ``work_ledger`` facade). Nothing here writes the ledger.

Who may read a board is one function, :func:`_lead`. A board's lead is the Bot whose
identity the ledger's session runs under: the Bot's own thread, or one of that Bot's
workers when it conducts. A board whose session runs under no Bot (an ordinary
conductor chat) has no ``lead`` the contract allows, so it is not listed. The owner
reads every listed board; an app reads the boards whose lead is a Bot in its grant's
range (``crew_api_bots.bot_names``). Upstream gives an app the boards of channels it
is a member of; the fork has no channels, and that difference lives in
:func:`_lead` alone. A board or an item the caller may not read answers 404, the
same as one that does not exist.

A ``board_id`` is ``board_`` and a keyed hash of the ledger's slot key under this
gateway's secret, as a chat id is (``crew_api_chat_rows.chat_id``), so it does not
reverse to a session key. No answer carries a session key: a worker is named by its
Bot, and text that quotes a session key has it replaced (:func:`_scrub`). For an app
credential each free-text value that holds something shaped like a credential is
replaced whole by the roster's mask, as the Bot goals route does.

``WorkItem.history`` is not answered: its ``WorkEvent`` needs a channel cursor the
fork has no source for.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from aiohttp import web

from kiro_crew.config.loader import KiroCrewConfig
from kiro_crew.dashboard.crew_api_auth import OWNER_ONLY_PUBLIC_ROUTES
from kiro_crew.dashboard.crew_api_bots import _bot_identities, _Invalid, _limit, _page, bot_names
from kiro_crew.dashboard.crew_api_errors import contract_error, request_id_for
from kiro_crew.dashboard.crew_api_grant_requests import _host_owner_refusal
from kiro_crew.dashboard.crew_api_owner import owner_route
from kiro_crew.dashboard.crew_api_scopes import CREDENTIAL_KEY

logger = logging.getLogger(__name__)

BOARDS_PATH: Final = "/v1/crew/boards"
BOARD_PATH: Final = "/v1/crew/boards/{board_id}"
ITEMS_PATH: Final = "/v1/crew/boards/{board_id}/items"
ITEM_PATH: Final = "/v1/crew/boards/{board_id}/items/{item_id}"

#: The contract's ``WorkItemState`` values, in its order.
ITEM_STATES: Final = ("open", "accepted", "rejected", "abandoned")

_ID_PREFIX: Final = "board_"
_ID_HEX: Final = 32
_ID_KEY_LABEL: Final = b"crew-api-board-id"
_DASHBOARD_PREFIX: Final = "dashboard:"
#: What a slot key looks like in free text: a dashboard chat, a Bot's thread, or a
#: key with one of the session prefixes. Each match is replaced by :data:`_SESSION`.
_SESSION_KEY_RE: Final = re.compile(
    r"(?:\b[a-z][a-z0-9_-]*:)?\bchat-\d{1,9}-\d{6,12}(?:-[0-9a-f]{8})?\b"
    r"|(?:\b[a-z][a-z0-9_-]*:)?\bmember-[\w.-]*?\.memory-[\w-]+"
    r"|\b(?:hook|subagent|cron|task|taskrunner):[^\s\"'`<>]+"
)
_SESSION: Final = "[session]"


class _NotFound(Exception):
    """No such board or item, or one the caller may not read."""


@dataclass(frozen=True)
class _Board:
    """One board the caller may read."""

    id: str
    slot_key: str
    lead: str
    goal: str
    created_at: str


def _scrub(value: Any, for_app: bool) -> Any:
    """*value* with every session key in its text replaced, then masked for an app."""
    if isinstance(value, str):
        text = _SESSION_KEY_RE.sub(_SESSION, value)
        if for_app and text:
            # The roster's redaction chokepoint, through the agents handlers' facade.
            from kiro_crew.dashboard.handlers.agents import _roster_mask

            return _roster_mask(text)
        return text
    if isinstance(value, Mapping):
        return {str(key): _scrub(item, for_app) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item, for_app) for item in value]
    return value


def _id_key() -> bytes:
    from kiro_crew.dashboard.token_secret import _get_secret

    return hmac.new(_get_secret(), _ID_KEY_LABEL, hashlib.sha256).digest()


def _board_id(key: bytes, slot_key: str) -> str:
    digest = hmac.new(key, slot_key.encode("utf-8", "surrogatepass"), hashlib.sha256)
    return _ID_PREFIX + digest.hexdigest()[:_ID_HEX]


def _member_of(slot_key: str) -> str:
    """The member id the session *slot_key* runs under, or ``""``. File IO."""
    from kiro_crew.execution_context import read_session_execution

    for key in (_DASHBOARD_PREFIX + slot_key, slot_key):
        try:
            execution = read_session_execution(key)
        except (OSError, ValueError):
            execution = None
        if execution is not None:
            return execution.member_id or ""
    return ""


def _lead(slot_key: str, bots: Mapping[str, str]) -> str:
    """The Bot that leads *slot_key*'s board for this caller, or ``""`` when none does.

    *bots* maps each member id to the Bot name the caller may read. The one place the
    fork's visibility rule differs from upstream's channel rule (module docstring).
    """
    member = _member_of(slot_key)
    return bots.get(member, "") if member else ""


def _ledger_slot_keys() -> list[str]:
    """The slot key of every work ledger on this machine. File IO."""
    from kiro_crew import work_ledger as wl

    try:
        directories = [
            d for d in wl._work_ledger_root().iterdir() if d.name not in wl.RESERVED_ROOT_DIRS
        ]
    except OSError:
        return []
    keys = []
    for directory in sorted(directories):
        try:
            key = (directory / wl._KEY_FILE).read_text(encoding="utf-8").strip()
            # The recorded key must name this very directory, or the file is not trusted.
            if key and wl.conductor_dir(key) == directory:
                keys.append(key)
        except (OSError, ValueError):
            continue
    return keys


def _readable_bots(cfg: KiroCrewConfig, grant_id: str | None) -> dict[str, str]:
    """``{member id: Bot name}`` for the Bots the caller may read."""
    names = set(bot_names(cfg, grant_id))
    return {
        member: name for name, member in _bot_identities(cfg).items() if member and name in names
    }


def _boards(grant_id: str | None) -> list[_Board]:
    """Every board the caller may read, oldest first. File IO."""
    from kiro_crew import work_ledger as wl

    cfg = KiroCrewConfig.load()
    bots = _readable_bots(cfg, grant_id)
    key = _id_key()
    found = []
    for slot_key in _ledger_slot_keys():
        lead = _lead(slot_key, bots)
        if not lead:
            continue
        record = wl.read_conductor(slot_key)
        found.append(
            _Board(
                id=_board_id(key, slot_key),
                slot_key=slot_key,
                lead=lead,
                goal=record.goal if record is not None else "",
                created_at=record.created_at if record is not None else "",
            )
        )
    return sorted(found, key=lambda board: (board.created_at, board.id))


def _board(grant_id: str | None, board_id: str) -> _Board:
    for board in _boards(grant_id):
        if hmac.compare_digest(board.id, board_id):
            return board
    raise _NotFound


def _items(board: _Board) -> list[Any]:
    from kiro_crew import work_ledger as wl

    return wl.list_work_items(board.slot_key)


def _board_body(board: _Board, for_app: bool) -> dict[str, Any]:
    counts = dict.fromkeys(ITEM_STATES, 0)
    for item in _items(board):
        if item.state in counts:
            counts[item.state] += 1
    return {
        "id": board.id,
        "object": "board",
        "goal": _scrub(board.goal, for_app) or None,
        "lead": board.lead,
        "channel": None,
        "items": counts,
    }


def _worker(item: Any, bots: Mapping[str, str]) -> str | None:
    """The bound worker's Bot, when the caller may read it; never a session key."""
    if not item.worker_session_key or item.worker_instance_id:
        return None
    return bots.get(_member_of(item.worker_session_key)) or None


def _item_body(board: _Board, item: Any, bots: Mapping[str, str], for_app: bool) -> dict[str, Any]:
    return {
        "id": item.item_id,
        "object": "work.item",
        "board": board.id,
        "title": _scrub(item.title, for_app),
        "acceptance": _scrub(dict(item.acceptance), for_app),
        "state": item.state,
        "worker": _worker(item, bots),
        "status": item.status,
        "summary": _scrub(item.summary, for_app) or None,
        "artifacts": _scrub(dict(item.artifacts), for_app),
        "pr": item.pr,
        "decision": _scrub(item.decision, for_app) or None,
        "verdict": item.verdict,
    }


def _list_boards(
    grant_id: str | None, after: str | None, limit: int
) -> tuple[list[dict[str, Any]], bool]:
    boards = {board.id: board for board in _boards(grant_id)}
    page, has_more = _page(list(boards), after, limit)
    return [_board_body(boards[board_id], grant_id is not None) for board_id in page], has_more


def _read_board(grant_id: str | None, board_id: str) -> dict[str, Any]:
    return _board_body(_board(grant_id, board_id), grant_id is not None)


def _list_items(
    grant_id: str | None, board_id: str, state: str | None, after: str | None, limit: int
) -> tuple[list[dict[str, Any]], bool]:
    if state is not None and state not in ITEM_STATES:
        raise _Invalid(f"state must be one of {', '.join(ITEM_STATES)}")
    board = _board(grant_id, board_id)
    items = {item.item_id: item for item in _items(board) if state is None or item.state == state}
    page, has_more = _page(list(items), after, limit)
    bots = _readable_bots(KiroCrewConfig.load(), grant_id)
    for_app = grant_id is not None
    return [_item_body(board, items[item_id], bots, for_app) for item_id in page], has_more


def _read_item(grant_id: str | None, board_id: str, item_id: str) -> dict[str, Any]:
    board = _board(grant_id, board_id)
    for item in _items(board):
        if item.item_id == item_id:
            bots = _readable_bots(KiroCrewConfig.load(), grant_id)
            return _item_body(board, item, bots, grant_id is not None)
    raise _NotFound


async def _caller(request: web.Request, path: str) -> str | None | web.Response:
    """The verified app credential's grant, ``None`` for the machine owner, or the refusal."""
    credential = request.get(CREDENTIAL_KEY)
    if credential is not None:
        return str(credential.grant_id)
    # Not a verified app credential: the caller must be the machine owner.
    return await _host_owner_refusal(request, OWNER_ONLY_PUBLIC_ROUTES[path])


def _listed(rows: list[dict[str, Any]], has_more: bool) -> web.Response:
    return web.json_response({"object": "list", "data": rows, "has_more": has_more})


async def _answer(request: web.Request, path: str, read: Any, *args: Any) -> web.Response:
    """Run *read* off the loop for the caller of *path* and answer its result."""
    request_id = request_id_for(request)
    grant_id = await _caller(request, path)
    if isinstance(grant_id, web.Response):
        return grant_id
    try:
        result = await asyncio.to_thread(read, grant_id, *args)
    except _Invalid as invalid:
        return contract_error(400, "invalid_request", str(invalid), request_id)
    except _NotFound:
        return contract_error(404, "not_found", "no such board or item", request_id)
    except Exception:
        # Neither the ledger's nor the grant's text is logged.
        logger.warning("Crew API board read failed")
        return contract_error(503, "instance_unavailable", "the boards are unavailable", request_id)
    if isinstance(result, tuple):
        return _listed(*result)
    return web.json_response(result)


def _paging(request: web.Request) -> tuple[str | None, int] | web.Response:
    try:
        return request.query.get("after"), _limit(request)
    except _Invalid as invalid:
        return contract_error(400, "invalid_request", str(invalid), request_id_for(request))


async def _get_boards(request: web.Request) -> web.Response:
    paging = _paging(request)
    if isinstance(paging, web.Response):
        return paging
    return await _answer(request, BOARDS_PATH, _list_boards, *paging)


async def _get_board(request: web.Request) -> web.Response:
    return await _answer(request, BOARD_PATH, _read_board, request.match_info.get("board_id", ""))


async def _get_items(request: web.Request) -> web.Response:
    paging = _paging(request)
    if isinstance(paging, web.Response):
        return paging
    board_id = request.match_info.get("board_id", "")
    state = request.query.get("state")
    return await _answer(request, ITEMS_PATH, _list_items, board_id, state, *paging)


async def _get_item(request: web.Request) -> web.Response:
    board_id = request.match_info.get("board_id", "")
    item_id = request.match_info.get("item_id", "")
    return await _answer(request, ITEM_PATH, _read_item, board_id, item_id)


#: Each route is registered with its own key as ``app_route``, as ``GET /v1/crew/bots`` is.
api_boards = owner_route(
    _get_boards, OWNER_ONLY_PUBLIC_ROUTES[BOARDS_PATH], app_route=("GET", BOARDS_PATH)
)
api_board = owner_route(
    _get_board, OWNER_ONLY_PUBLIC_ROUTES[BOARD_PATH], app_route=("GET", BOARD_PATH)
)
api_board_items = owner_route(
    _get_items, OWNER_ONLY_PUBLIC_ROUTES[ITEMS_PATH], app_route=("GET", ITEMS_PATH)
)
api_board_item = owner_route(
    _get_item, OWNER_ONLY_PUBLIC_ROUTES[ITEM_PATH], app_route=("GET", ITEM_PATH)
)
