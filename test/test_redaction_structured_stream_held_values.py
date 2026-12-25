"""Seeded stream parity after a value reaches the hold bound."""

from __future__ import annotations

import random

import pytest
from redaction_structured_cases import github_classic
from redaction_structured_stream_helpers import (
    _CHUNK_MAX,
    _ENTRIES,
    _OWNED_LEADS,
    _held_value,
    _random_chunks,
    _stream_run,
)

from kiro_crew.security.redaction_structured import redact
from kiro_crew.security.redaction_structured.stream import CONTEXT


def _fuzz_line(rng: random.Random, secrets: list[str], dropped: list[str]) -> str:
    """One command or header line. Every credential value on it is short (the whole
    line stays inside the stream's look-behind, where stream and whole text agree) or
    long enough to be dropped at the bound; a value in between, and a value the older
    pass owns, is followed only by secrets that need no label on the line."""

    def secret() -> str:
        secrets.append(_held_value(rng.randrange(20, 40), rng))
        return secrets[-1]

    def value(quoted: bool) -> tuple[str, bool]:
        n = rng.choice(
            [6, 40, 150, 2500, 4090, 4095, 4096, 4097, 4200, 5000, 5003, 5100, 7000, 17_000]
        )
        text = _held_value(n, rng)
        if quoted and n > 40 and rng.random() < 0.7:
            at = rng.choice([3, 3, n // 2])
            text = text[:at] + rng.choice([" curl ", " /bin/curl ", "|curl|", " a b "]) + text[at:]
        return text, n <= 150 or n >= 4096 + _CHUNK_MAX

    free = [
        lambda: f"password={secret()}",
        lambda: f"{github_classic(seed=rng.randrange(99))[:4]}{secret()}{_held_value(6, rng)}",
        lambda: "plain words",
    ]
    scoped = [
        lambda: f"-u user:{secret()}",
        lambda: f"| curl -u user:{secret()}",
        lambda: f"; session_id={secret()}; theme=dark",
        lambda: f"--password={secret()}",
    ]
    lead = rng.choice(
        [
            "Cookie: a=",
            "X-Api-Key: ",
            "Authorization: Basic ",
            "curl -u user:",
            f"env VAR={_held_value(rng.choice([4, 900, 2300, 2300]), rng)} curl -u user:",
            f"env VAR={_held_value(2300, rng)} curl -u user:",
            "mysql -p",
            "mysql --password=",
            "mysql --password=",
            "docker login -p ",
            *_OWNED_LEADS,
        ]
    )
    quote = rng.choice(["", '"', "'"]) if lead.endswith(("password=", "-p ")) else ""
    held, exact = value(bool(quote))
    exact = exact and lead not in _OWNED_LEADS
    if exact and len(held) > 4096:
        dropped.append(held)
    lead, held = lead + quote, held + quote
    tail = [rng.choice(scoped if exact else free)() for _ in range(rng.randrange(1, 4))]
    return " ".join([lead + held, *tail])


@pytest.mark.parametrize("entry", _ENTRIES)
@pytest.mark.parametrize("seed", range(60))
def test_a_stream_sends_no_secret_the_whole_text_masks_after_a_held_value(
    entry: str, seed: int
) -> None:
    # Differential, 25 texts a seed: random lines, values on both sides of the bound
    # and far past it, random chunks.
    rng = random.Random(seed)
    for _ in range(25):
        secrets: list[str] = []
        dropped: list[str] = []
        lines = [_fuzz_line(rng, secrets, dropped) for _ in range(rng.randrange(1, 4))]
        text = "".join(line + "\n" for line in lines)
        whole = redact(text)[0]
        chunks, at = [], 0
        if dropped and rng.random() < 0.4:
            # One chunk up to a point past the bound inside the first dropped value.
            at = text.index(dropped[0]) + rng.randrange(4096, len(dropped[0]))
            chunks.append(text[:at])
        chunks += _random_chunks(rng, text, at, len(text))
        out, longest = _stream_run(entry, chunks)
        assert longest <= 4096 + 2 * _CHUNK_MAX + CONTEXT
        for value in secrets:
            if value not in whole:
                assert value not in out, (seed, text[:200], [len(c) for c in chunks[:4]])
