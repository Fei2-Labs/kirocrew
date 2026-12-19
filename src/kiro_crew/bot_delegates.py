"""The Bots a front-desk Bot may hand a task to: its owner's ``delegates_to`` list.

``rfc-bot-delegates-to-specialist-bots.md``. A Bot whose list names another Bot may
open a worker session of that Bot through ``session_create`` with ``agent`` set to the
Bot's name. The worker runs as the named Bot's own worker -- its harness, model,
memory, permissions and Workers-at-once cap -- and the front desk manages it and gets
its reports (``dashboard.bot_delegation``).

Only the owner writes the list, on the Bot's profile; no Bot tool writes it. The rule
is *drop, never refuse*, as for conversation starters: a value that is not a name, is
the Bot itself, repeats one already kept, or falls past :data:`DELEGATES_MAX` is left
out with a warning, so a hand-edited ``config.json`` never fails to load over it. The
load judges each value's shape alone. A save also leaves out a name that is not a Bot
(*known*), and dispatch judges the name again, because a Bot can be removed after the
list was saved.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import NamedTuple

#: How many Bots one front desk may name. A list past this is a roster, not a desk.
DELEGATES_MAX = 16

#: The longest value kept, in characters; no Bot name is longer.
_NAME_MAX_CHARS = 128

#: The reserved member every chat falls back to: it has no thread to own a worker.
_RESERVED = "default"


class CleanedDelegates(NamedTuple):
    """What :func:`clean_delegates` kept, and a warning for each value left out."""

    kept: list[str]
    warnings: list[str]


def clean_delegates(
    raw: object, owner: str, *, known: Collection[str] | None = None
) -> CleanedDelegates:
    """The names in *raw* that Bot *owner* may delegate to, and why any was left out.

    ``None`` is an empty list and says nothing; any other non-list is left out whole.
    Names are compared verbatim, never stripped, because each is a config key. With
    *known*, a name outside it is left out too.
    """
    if raw is None:
        return CleanedDelegates([], [])
    if not isinstance(raw, list):
        return CleanedDelegates([], ["delegates_to must be a list of Bot names; it was left out"])
    kept: list[str] = []
    warnings: list[str] = []
    for place, value in enumerate(raw, start=1):
        if not isinstance(value, str) or not value.strip() or len(value) > _NAME_MAX_CHARS:
            reason = "is not a Bot name"
        elif value == owner:
            reason = "names this Bot itself"
        elif value == _RESERVED:
            reason = "names the reserved default member"
        elif value in kept:
            reason = "repeats a Bot already listed"
        elif known is not None and value not in known:
            reason = "names no Bot"
        elif len(kept) >= DELEGATES_MAX:
            reason = f"is past the limit of {DELEGATES_MAX}"
        else:
            kept.append(value)
            continue
        warnings.append(f"delegates_to entry {place} {reason}; it was left out")
    return CleanedDelegates(kept, warnings)
