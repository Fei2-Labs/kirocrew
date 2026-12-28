"""The dedicated-child backend crossover of ``get_or_create`` (fork-only).

``apply_backend_crossover`` tells the factory to build a named backend that is not
the configured one and stops the configured harness's model pin from crossing over;
for the configured backend, or no backend named, it changes nothing.
.fork-sync.yml: divergences/direct-factory-spec-admission.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kiro_crew.session_allocation_parts.backend_crossover import apply_backend_crossover


def test_a_different_backend_is_built_without_the_configured_model() -> None:
    kwargs: dict = {"acp_backend": "codex"}
    assert apply_backend_crossover(SimpleNamespace(acp_backend="kas"), kwargs) == "kas"
    assert kwargs == {
        "acp_backend": "codex",
        "inherit_config_model": False,
        "backend_override": "codex",
    }


def test_a_caller_chosen_override_is_kept() -> None:
    kwargs: dict = {"acp_backend": "codex", "backend_override": "codex-custom"}
    apply_backend_crossover(SimpleNamespace(acp_backend="kas"), kwargs)
    assert kwargs["backend_override"] == "codex-custom"
    assert kwargs["inherit_config_model"] is False


@pytest.mark.parametrize("kwargs", [{}, {"acp_backend": "kas"}])
def test_the_configured_backend_changes_nothing(kwargs: dict) -> None:
    before = dict(kwargs)
    assert apply_backend_crossover(SimpleNamespace(acp_backend="kas"), kwargs) == "kas"
    assert kwargs == before


@pytest.mark.parametrize("owner", [SimpleNamespace(), SimpleNamespace(acp_backend=None)])
def test_an_owner_naming_no_backend_counts_as_the_empty_one(owner) -> None:
    kwargs: dict = {}
    assert apply_backend_crossover(owner, kwargs) == ""
    assert kwargs == {}
    named: dict = {"acp_backend": "codex"}
    assert apply_backend_crossover(owner, named) == ""
    assert named["backend_override"] == "codex"


def test_a_non_string_requested_backend_falls_back_to_the_configured_one() -> None:
    kwargs: dict = {"acp_backend": 7}
    assert apply_backend_crossover(SimpleNamespace(acp_backend="kas"), kwargs) == "kas"
    assert kwargs == {"acp_backend": 7}
