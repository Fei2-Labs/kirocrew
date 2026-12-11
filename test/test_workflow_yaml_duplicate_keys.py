"""Every workflow and action file parses the way GitHub parses it: no repeated key.

PyYAML keeps the last of two equal keys in a mapping without a word, so a file
that every local tool loads can still be one GitHub refuses outright. GitHub then
runs none of its jobs and records a failed run named after the file instead, on
every push. ``python-next.yml`` carried two top-level ``env:`` blocks that way.
The loader here raises on a repeated key at any depth, so the file fails here
before it reaches a runner.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode
from yaml.resolver import BaseResolver

ROOT = Path(__file__).resolve().parent.parent

_FILES = sorted(
    {
        *ROOT.glob(".github/workflows/*.yml"),
        *ROOT.glob(".github/workflows/*.yaml"),
        *ROOT.glob(".github/actions/**/action.yml"),
        *ROOT.glob(".github/actions/**/action.yaml"),
    }
)


class _StrictLoader(yaml.SafeLoader):
    """A safe loader that refuses a mapping holding the same key twice."""


def _construct_unique_mapping(loader: _StrictLoader, node: MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        seen.add(key)
    return loader.construct_mapping(node, deep=True)


_StrictLoader.add_constructor(BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _strict_load(text: str) -> Any:
    loader = _StrictLoader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def test_the_loader_refuses_a_repeated_key_at_any_depth() -> None:
    with pytest.raises(ConstructorError, match="found duplicate key 'env'"):
        _strict_load("env:\n  A: '1'\njobs: {}\nenv:\n  B: '2'\n")
    with pytest.raises(ConstructorError, match="found duplicate key 'run'"):
        _strict_load("jobs:\n  a:\n    steps:\n      - run: one\n        run: two\n")
    assert _strict_load("env:\n  A: '1'\n  B: '2'\n") == {"env": {"A": "1", "B": "2"}}


def test_the_scan_finds_the_workflow_files() -> None:
    names = {path.name for path in _FILES}
    assert {"ci.yml", "python-next.yml"} <= names


@pytest.mark.parametrize("path", _FILES, ids=lambda path: path.relative_to(ROOT).as_posix())
def test_no_workflow_or_action_file_repeats_a_key(path: Path) -> None:
    _strict_load(path.read_text(encoding="utf-8"))
