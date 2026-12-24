"""``GET /v1/crew/boards/{board_id}/items/{item_id}``."""

from __future__ import annotations

from e2e.crew_api_contract_spec import APP, OWNER, Case

_NO_ITEM = {"board_id": "board_" + "0" * 32, "item_id": "it_00000000"}

CASES = [
    Case(
        "an item of a board that does not exist is not found",
        OWNER,
        404,
        "not_found",
        path=_NO_ITEM,
    ),
    # The suite's app does not hold work:read.
    Case(
        "an app that does not hold work:read is refused",
        APP,
        403,
        "insufficient_scope",
        path=_NO_ITEM,
    ),
]
