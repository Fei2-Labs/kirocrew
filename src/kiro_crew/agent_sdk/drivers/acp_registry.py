"""ACP registry operations that expose only plain data."""

from __future__ import annotations


def backend_speaks_kiro_dialect(backend: str) -> bool:
    """Whether *backend* speaks kiro's ACP dialect; an id with no descriptor does not."""
    from kiro_crew.acp import backends

    try:
        return backends.dialect_of(backend) is backends.Dialect.KIRO
    except backends.UnknownAcpBackend:
        return False


def harness_status(backend: str) -> tuple[str, bool]:
    """Return the display label and Kiro-credit billing status for a backend."""
    from kiro_crew.acp import backends

    try:
        label = backends.descriptor_for(backend).label
    except backends.UnknownAcpBackend:
        label = backend
    return label, backends.bills_kiro_credits(backend)
