"""A dedicated child keeps its live parent's harness through the spawn kwargs.

Fork divergence ``direct-factory-spec-admission`` (``.fork-sync.yml``):
``turn_session.spawn_backend_kwargs`` builds the backend and model kwargs of one
spawn, and ``start_kwargs`` must take them from there. Upstream assembles those
two kwargs inline, so an upstream sync that takes its ``start_kwargs`` drops the
call and a dedicated child silently cold-starts on the configured harness
instead of its parent's.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

from kiro_crew.acp.types import ACP_BACKEND_CLAUDE, ACP_BACKEND_GOOSE
from kiro_crew.subagent_manager import turn_session


class _Sessions:
    def __init__(self, backend: str | None, advertised: list[str]) -> None:
        self._answer = (backend, advertised)

    def live_harness(self, _key: str) -> tuple[str | None, list[str]]:
        return self._answer


def _coordinator(sessions: _Sessions) -> SimpleNamespace:
    return SimpleNamespace(_manager=SimpleNamespace(_sessions=sessions))


def _info(*, backend: str | None) -> SimpleNamespace:
    return SimpleNamespace(backend=backend, parent_session_key="dashboard:parent")


def test_an_unpinned_child_takes_its_live_parents_harness() -> None:
    kwargs = turn_session.spawn_backend_kwargs(
        _coordinator(_Sessions(ACP_BACKEND_GOOSE, [])), _info(backend=None), ""
    )

    assert kwargs["acp_backend"] == ACP_BACKEND_GOOSE


def test_a_per_spawn_backend_outranks_the_parent() -> None:
    kwargs = turn_session.spawn_backend_kwargs(
        _coordinator(_Sessions(ACP_BACKEND_GOOSE, [])),
        _info(backend=ACP_BACKEND_CLAUDE),
        "some-model",
    )

    assert kwargs == {"backend_override": ACP_BACKEND_CLAUDE, "model": "some-model"}


def test_no_live_parent_keeps_only_the_model() -> None:
    kwargs = turn_session.spawn_backend_kwargs(
        _coordinator(_Sessions(None, [])), _info(backend=None), "some-model"
    )

    assert kwargs == {"model": "some-model"}


def test_start_kwargs_takes_the_backend_from_spawn_backend_kwargs() -> None:
    source = inspect.getsource(turn_session.start_kwargs)

    assert "spawn_backend_kwargs(self, info, eff_model)" in source
    assert 'extra_kwargs["backend_override"] = info.backend' not in source
