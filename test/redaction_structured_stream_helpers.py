"""Shared stream drivers and inputs for the structured redaction tests."""

from __future__ import annotations

import random
from typing import Any

from redaction_structured_cases import jwt

from kiro_crew.security.redaction_structured import StreamRedactor, redact

_HELD_LEADS = [
    "Cookie: session=",
    "X-Api-Key: ",
    "Authorization: Basic ",
    "curl -u admin:",
    "mysql -p",
    "machine h login u password ",
    'mysql --password="',
    "docker login -p '",
]
_ENTRIES = ["structured", "production"]
_ALNUM = "abcdefghijkLMNOP0123456789"
#: The longest chunk the held-value tests feed: a value of 4096 + this many characters
#: is still running past the bound at some chunk end, so it is always dropped.
_CHUNK_MAX = 900


def _held_value(n: int, rng: random.Random | None = None) -> str:
    rng = rng or random.Random(n)
    return "".join(rng.choice(_ALNUM) for _ in range(n))


def _new_stream(entry: str) -> Any:
    import kiro_crew.security as production

    return StreamRedactor() if entry == "structured" else production.StreamRedactor()


def _held_back(s: Any) -> int:
    """Characters a stream holds back."""
    return len(s._pending if isinstance(s, StreamRedactor) else s._buf)


def _fed(entry: str, chunks: list[str]) -> str:
    s = _new_stream(entry)
    return "".join(s.feed(c) for c in chunks) + s.flush()


def _pieces(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


#: Leads whose value the production stream's older pass reads too (a Bearer value, a
#: JWT-shaped value, a token parameter): its own ceiling drops them, as on main.
_OWNED_LEADS = [
    "Authorization: Bearer ",
    "X-Api-Key: " + jwt().split(".")[0] + ".",
    "Cookie: a=" + _held_value(30) + "&token=",
]


def _random_chunks(rng: random.Random, text: str, at: int, end: int) -> list[str]:
    chunks = []
    while at < end:
        size = rng.choice([1, 7, 64, 64, 300, 300, _CHUNK_MAX, _CHUNK_MAX])
        chunks.append(text[at : min(end, at + rng.randrange(1, size + 1))])
        at += len(chunks[-1])
    return chunks


def _stream_run(entry: str, chunks: list[str]) -> tuple[str, int]:
    """The stream's output for *chunks*, and the most characters it held back."""
    s = _new_stream(entry)
    out, longest = "", 0
    for chunk in chunks:
        out += s.feed(chunk)
        longest = max(longest, _held_back(s))
    return out + s.flush(), longest


def _entry_masks(entry: str, text: str, secret: str) -> bool:
    """Whether *entry*'s own whole-text redaction masks *secret*."""
    import kiro_crew.security as production

    whole = redact(text)[0] if entry == "structured" else production.redact(text)
    return secret not in whole
