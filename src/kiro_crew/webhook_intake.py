"""The durable record of webhook requests filed as work for a Bot.

A webhook source the owner pinned to a Bot and set to ``intake`` files each request
it delivers as an item on that Bot's work ledger
(:mod:`kiro_crew.dashboard.handlers.webhook_crew_intake`). This store is what makes that
filing safe to repeat: one row per filed request, keyed by the source and the
``deliveryId`` the sender put in the signed body, so a redelivery of the same event
finds its row and files nothing new.

The file is ``<data home>/webhooks/intake.json``, beside the source credentials,
because that directory is masked from every sandboxed process: an agent can neither
forge a row (to swallow a future request) nor delete one (to make a redelivery file
twice). Only the gateway reads and writes it, under the same file lock discipline as
the other webhook stores (:func:`kiro_crew.webhooks.locked`).

A row is ``reserved`` from before the ledger write until the write's answer, then
``filed`` with the item's id. A failed write removes its row, so the sender's retry
files the request. A row still ``reserved`` after a crash is resolved by the next
delivery of the same event (the caller looks for the item first; see
:func:`kiro_crew.dashboard.handlers.webhook_crew_intake.file_request`).

Rows are kept newest first, at most :data:`MAX_RECORDS`; a redelivery older than the
oldest kept row is not recognised. A request without a ``deliveryId`` gets a
row too (the audit trail), but nothing can match it, so it is never a duplicate.
"""

from __future__ import annotations

import re
import secrets
import time
from pathlib import Path
from typing import Any

from kiro_crew import webhooks
from kiro_crew.webhooks import (
    SECRETS_DIRNAME,
    WebhookStoreUnreadable,
    _read_json,
    locked,
    write_json_atomic,
)

INTAKE_FILENAME = "intake.json"

#: Rows kept, newest first; the oldest go first past it.
MAX_RECORDS = 1000

#: A ``deliveryId`` is an opaque id the sender chose: a ULID, a UUID, an n8n
#: execution id, a task id of another system. Printable ASCII with no space, so it
#: can never carry prose into a log line or a prompt.
DELIVERY_ID_MAX_CHARS = 128
_DELIVERY_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/+=-]{0,127}")

STATE_RESERVED = "reserved"
STATE_FILED = "filed"


def valid_delivery_id(value: object) -> bool:
    """Whether *value* is a ``deliveryId`` this store keys on."""
    return isinstance(value, str) and _DELIVERY_ID_RE.fullmatch(value) is not None


class WebhookIntakeStore:
    """The filed-request rows (see the module docstring)."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        # Read through ``webhooks`` so the store sits wherever the other webhook stores do.
        self._base = Path(base_dir) if base_dir is not None else webhooks.config_dir()

    @property
    def path(self) -> Path:
        return self._base / SECRETS_DIRNAME / INTAKE_FILENAME

    def _load(self) -> list[dict[str, Any]]:
        raw = _read_json(self.path, {})
        rows = raw.get("records") if isinstance(raw, dict) else None
        if rows is None and raw == {}:
            return []
        if not isinstance(rows, list):
            raise WebhookStoreUnreadable(f"webhook store at {self.path.name} is malformed")
        return [row for row in rows if isinstance(row, dict)]

    def _write(self, rows: list[dict[str, Any]]) -> None:
        write_json_atomic(self.path, {"records": rows[:MAX_RECORDS]})

    def reserve(
        self, *, token_id: str, delivery_id: str, member: str
    ) -> tuple[dict[str, Any], bool]:
        """The row for this delivery, and whether it is new.

        A row already held for (*token_id*, *delivery_id*) is returned as it is,
        with ``False``. Otherwise a ``reserved`` row is written and returned with
        ``True``. An empty *delivery_id* always writes a new row.
        """
        with locked(self.path):
            rows = self._load()
            if delivery_id:
                for row in rows:
                    if row.get("token_id") == token_id and row.get("delivery_id") == delivery_id:
                        return dict(row), False
            taken = {row.get("id") for row in rows}
            row_id = "whi_" + secrets.token_hex(8)
            while row_id in taken:
                row_id = "whi_" + secrets.token_hex(8)
            row = {
                "id": row_id,
                "token_id": token_id,
                "delivery_id": delivery_id,
                "member": member,
                "state": STATE_RESERVED,
                "item_id": None,
                "created_at": time.time(),
                "filed_at": None,
            }
            rows.insert(0, row)
            self._write(rows)
        return dict(row), True

    def mark_filed(self, intake_id: str, item_id: str) -> bool:
        """Record that *intake_id* is the ledger item *item_id*. False when the row is gone."""
        with locked(self.path):
            rows = self._load()
            for row in rows:
                if row.get("id") == intake_id:
                    row["state"] = STATE_FILED
                    row["item_id"] = item_id
                    row["filed_at"] = time.time()
                    self._write(rows)
                    return True
        return False

    def release(self, intake_id: str) -> None:
        """Drop a ``reserved`` row whose filing failed, so a retry files the request."""
        with locked(self.path):
            rows = self._load()
            kept = [
                row
                for row in rows
                if not (row.get("id") == intake_id and row.get("state") == STATE_RESERVED)
            ]
            if len(kept) != len(rows):
                self._write(kept)

    def get(self, intake_id: str) -> dict[str, Any] | None:
        for row in self._load():
            if row.get("id") == intake_id:
                return dict(row)
        return None


def intake_store() -> WebhookIntakeStore:
    """The store under the live data home, constructed per call like the other stores."""
    return WebhookIntakeStore()


__all__ = [
    "DELIVERY_ID_MAX_CHARS",
    "INTAKE_FILENAME",
    "MAX_RECORDS",
    "STATE_FILED",
    "STATE_RESERVED",
    "WebhookIntakeStore",
    "intake_store",
    "valid_delivery_id",
]
