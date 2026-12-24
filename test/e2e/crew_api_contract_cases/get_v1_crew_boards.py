"""``GET /v1/crew/boards``."""

from __future__ import annotations

from typing import Any

from e2e.crew_api_contract_spec import APP, OWNER, Case


def _is_a_list_of_boards(body: Any) -> None:
    assert body["object"] == "list" and isinstance(body["has_more"], bool), body
    assert all(row["object"] == "board" and row["id"].startswith("board_") for row in body["data"])


CASES = [
    Case("the owner lists the boards", OWNER, 200, check=_is_a_list_of_boards),
    Case("a limit out of range is refused", OWNER, 400, "invalid_request", query={"limit": "0"}),
    # The suite's app does not hold work:read.
    Case("an app that does not hold work:read is refused", APP, 403, "insufficient_scope"),
]
