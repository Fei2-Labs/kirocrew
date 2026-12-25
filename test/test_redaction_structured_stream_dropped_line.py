"""Seeded stream parity for credentials paired across a dropped line."""

from __future__ import annotations

import random

import pytest
from redaction_structured_cases import aws_key_id, aws_secret, session_token
from redaction_structured_stream_helpers import (
    _CHUNK_MAX,
    _ENTRIES,
    _HELD_LEADS,
    _entry_masks,
    _held_value,
    _pieces,
    _random_chunks,
    _stream_run,
)

from kiro_crew.security.redaction_structured.stream import CONTEXT

_BLANK_FILL = [" ", "\t", "\u00a0", "\u3000"]
_IGNORABLE_FILL = ["\u200b", "\u2060", "\ufeff", "\u00ad", "\u200d"]


def _fill(rng: random.Random, kinds: str) -> str:
    """A run the whole text reads through: blanks (``b``), default-ignorable characters
    (``i``), the two mixed (``m``), or none, on both sides of the look-behind's length."""
    n = rng.choice([0, 0, 1, 10, 64, 65, 300, 900, CONTEXT, 1100, 1500, 6000])
    kind = rng.choice(kinds)
    if kind == "b":
        return rng.choice(_BLANK_FILL) * n
    if kind == "i":
        return rng.choice(_IGNORABLE_FILL) * n
    return ((rng.choice(_IGNORABLE_FILL) + rng.choice(_BLANK_FILL)) * n)[:n] if kind == "m" else ""


def _fuzz_paired(rng: random.Random) -> tuple[str, str, str]:
    """``(text, secret, held)``: a value past the bound, then on its line text a later
    value is read with, a line break, and that value, with runs between them."""
    held = _held_value(rng.choice([5000, 5100, 7000, 17_000]), rng)
    kind = rng.choice(["scheme", "scheme", "pair", "netrc"])
    if kind == "scheme":
        name = rng.choice(
            ["Authorization", "Proxy-Authorization", "authorization", "X-Authorization"]
        )
        secret = session_token(rng.choice([40, 64, 200]), seed=rng.randrange(99))
        pairing = name + _fill(rng, "-bm") + rng.choice([":", ":", "=", '":']) + _fill(rng, "-bim")
        pairing += rng.choice(["Basic", "Bearer", "basic"]) + _fill(rng, "-bim")
        after = _fill(rng, "-bi") + secret
    elif kind == "pair":
        secret = aws_secret(seed=rng.randrange(99))
        pairing = f"id {aws_key_id()}" + _fill(rng, "-bim")
        after = _fill(rng, "-i") + rng.choice(["key ", "", "secret: "]) + secret
    else:
        secret = "s3cr" + session_token(28, seed=rng.randrange(99))
        pairing = "machine example.com" + _fill(rng, "-i") + " login bob" + _fill(rng, "-bim")
        after = _fill(rng, "-i") + "password " + secret
    lead = rng.choice([lead for lead in _HELD_LEADS if not lead.startswith("Authorization")])
    line = f"{lead}{held} {rng.choice(['', '', 'note ', 'x' * 700 + ' '])}{pairing}"
    text = line + rng.choice(["\n", "\n", "\r\n", "\n\n", "\r", "\n\r\n"]) + after + "\n"
    return text + "plain words " * rng.randrange(1, 40) + "\n", secret, held


@pytest.mark.parametrize("entry", _ENTRIES)
@pytest.mark.parametrize("seed", range(40))
def test_a_stream_sends_no_secret_the_whole_text_pairs_with_a_dropped_line(
    entry: str, seed: int
) -> None:
    # Differential, 10 texts a seed, each fed four ways.
    rng = random.Random(seed)
    for _ in range(10):
        text, secret, held = _fuzz_paired(rng)
        at = text.index(held) + rng.randrange(4096 + 1, len(held))
        ways = [
            [text[:at], text[at:]],
            _pieces(text, _CHUNK_MAX),
            _pieces(text, 64),
            [text[:at], *_random_chunks(rng, text, at, len(text))],
        ]
        if not _entry_masks(entry, text, secret):
            continue
        for way, chunks in enumerate(ways):
            out, longest = _stream_run(entry, chunks)
            assert secret not in out, (seed, way, text[len(held) :][:120])
            assert longest <= 4096 + 2 * _CHUNK_MAX + CONTEXT, (seed, way)
