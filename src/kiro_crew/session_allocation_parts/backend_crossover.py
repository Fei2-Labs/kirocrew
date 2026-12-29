"""The dedicated-child backend crossover of ``get_or_create`` (fork-only).

A caller may name a backend that is NOT the configured one: a dedicated child on its
parent's harness, a Settings change mid-run. Two things then have to change together:
the factory must be told to build that backend (``backend_override``, the direct
factory's own per-call pick), and the configured harness's own model pin must NOT be
inherited across the namespace boundary, or the child is handed a model its harness
never served. Namespace scoping alone cannot object here: a harness that has
advertised nothing is silent, and silence is not a refusal (see ``model_scope``),
which is exactly the crossover case.

Upstream has no equivalent; ``.fork-sync.yml`` records it as
divergences/direct-factory-spec-admission.
"""

from __future__ import annotations

from typing import Any


def apply_backend_crossover(owner: Any, extra_factory_kwargs: dict[str, Any]) -> str:
    """Point *extra_factory_kwargs* at the named backend when it is not *owner*'s own.

    Sets ``inherit_config_model=False`` and, unless the caller chose one, a
    ``backend_override`` naming the requested backend. Leaves the kwargs untouched
    when the requested backend is the configured one. Returns the configured backend
    (``""`` when *owner* names none), which the warm-pool claim compares against.
    """
    configured_backend = getattr(owner, "acp_backend", "")
    if not isinstance(configured_backend, str):
        configured_backend = ""
    effective_backend = extra_factory_kwargs.get("acp_backend", configured_backend)
    if not isinstance(effective_backend, str):
        effective_backend = configured_backend
    if effective_backend != configured_backend:
        extra_factory_kwargs["inherit_config_model"] = False
        extra_factory_kwargs.setdefault("backend_override", effective_backend)
    return configured_backend
