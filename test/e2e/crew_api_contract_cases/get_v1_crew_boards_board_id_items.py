"""``GET /v1/crew/boards/{board_id}/items``."""

from __future__ import annotations

from e2e.crew_api_contract_spec import APP, OWNER, Case

_NO_BOARD = {"board_id": "board_" + "0" * 32}

CASES = [
    Case(
        "the items of a board that does not exist are not found",
        OWNER,
        404,
        "not_found",
        path=_NO_BOARD,
        query={"state": "open"},
    ),
    # The suite's app does not hold work:read.
    Case(
        "an app that does not hold work:read is refused",
        APP,
        403,
        "insufficient_scope",
        path=_NO_BOARD,
    ),
]
