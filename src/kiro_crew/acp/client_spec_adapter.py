"""The spec-adapter ACP client: admission that runs before process creation.

Fork-owned. The first-class Kiro provider instantiates :class:`AcpClient`
directly (see :mod:`kiro_crew.acp.client_class`), so it gains no adapter
conditional, awaited step, or failure mode (harness-parity H13). The provider
selects :class:`SpecAdapterAcpClient` only for public-spec backends, and that
class adds the fork's two pre-spawn checks upstream's client does not run:

* the agent-profile admission (:mod:`kiro_crew.acp.spec_agent_guard`) — the
  session's agent spec must be permitted for this harness's dialect before any
  child exists; and
* the tool-gate floor (:func:`kiro_crew.acp.tool_gate.enforce`) — the session's
  work directory must not let the adapter's tool calls bypass the host
  permission gate.

Upstream's own session-permission arming (``_apply_session_permission_routing``,
gated on ``Routing.SESSION_CONFIG`` inside the shared handshake) still runs for
these backends exactly as for every other one; the adapter calls it only when
``routing_for(backend)`` is ``Routing.SESSION_CONFIG`` as well, so a
``VERIFIED_GATE_EXTENSION`` backend such as pi never receives the empty
``session/set_config_option`` that pi-acp rejects. This module composes with the
served per-backend class, it does not replace it.

Instance fields read: ``_agent``, ``_work_dir``.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Hashable
from typing import cast

from kiro_crew import acp_tool_gate
from kiro_crew.acp import backends as acp_backends
from kiro_crew.acp import spec_agent_guard, tool_gate
from kiro_crew.acp.client_class import AcpClient
from kiro_crew.acp.transport_errors import AcpToolGateUnroutable


async def _spec_adapter_initialize_session(self: "SpecAdapterAcpClient") -> None:
    """Complete the shared handshake, then arm SESSION_CONFIG permission routing.

    Only a ``Routing.SESSION_CONFIG`` backend has a permission config option to
    write. A ``VERIFIED_GATE_EXTENSION`` backend (pi) names none, so arming it
    would send ``session/set_config_option`` with an empty id and value, which
    pi-acp rejects with ``-32602 Unknown config option:``.
    """
    await super(SpecAdapterAcpClient, self)._initialize_session()
    # ensure_ready awaits this override before exposing the client to a prompt.
    if acp_tool_gate.routing_for(self.backend) is acp_tool_gate.Routing.SESSION_CONFIG:
        await self._apply_session_permission_routing()


async def _spec_adapter_spawn(self: "SpecAdapterAcpClient") -> None:
    # The agent-profile and tool-routing checks need the session directory,
    # but no child may exist until both checks have passed.
    await asyncio.to_thread(self._work_dir.mkdir, parents=True, exist_ok=True)

    backend_label = acp_backends.descriptor_for(self.backend).label
    try:
        await asyncio.to_thread(
            spec_agent_guard.assert_agent_permitted,
            self._agent,
            backend_label,
            self._work_dir,
        )
    except spec_agent_guard.SpecAdapterAgentRefused as exc:
        raise AcpToolGateUnroutable(str(exc)) from exc

    try:
        await asyncio.to_thread(
            tool_gate.enforce,
            self.backend,
            self._work_dir,
        )
    except tool_gate.ToolGateUnroutable as exc:
        raise AcpToolGateUnroutable(str(exc)) from exc

    await super(SpecAdapterAcpClient, self)._spawn()


@functools.cache
def _admitted_class_for(base: Hashable) -> type[AcpClient]:
    """The spec-adapter admission composed onto a served per-backend class.

    The composed class is a subclass of both, so ``AcpClient.__new__``'s
    refusals read the served class's session contract (``_seeds_local_settings``
    and its siblings) while the adapter's pre-spawn checks still run first.
    Cached: one composed class per base, so ``type(client)`` is stable.
    """
    base_cls = cast(type[AcpClient], base)
    return type(
        f"SpecAdapter{base_cls.__name__}",
        (SpecAdapterAcpClient, base_cls),
        {"__module__": "kiro_crew.acp.client"},
    )


class SpecAdapterAcpClient(AcpClient):
    """ACP client whose adapter-only admission runs before process creation.

    The first-class Kiro provider instantiates :class:`AcpClient` directly, so
    it gains no adapter conditional, awaited step, or failure mode (H13). The
    provider selects this class only for public-spec backends. Construction
    composes with the served per-backend class
    (:data:`AcpClient._client_class_by_backend`): a backend with a client class
    of its own is served by ``_admitted_class_for``'s composition, never by the
    bare adapter class, so the backend's session contract survives the adapter.
    """

    __module__ = "kiro_crew.acp.client"

    def __new__(cls, *args, **kwargs):
        if cls is SpecAdapterAcpClient:
            backend = kwargs.get("acp_backend", args[7] if len(args) > 7 else "")
            served = AcpClient._client_class_by_backend.get(backend)
            if served is not None:
                cls = cast(type[SpecAdapterAcpClient], _admitted_class_for(cast(Hashable, served)))
        # AcpClient.__new__ runs the per-backend refusal checks against the
        # composed class, which inherits the served class's session contract.
        return AcpClient.__new__(cls, *args, **kwargs)

    _initialize_session = _spec_adapter_initialize_session
    _spawn = _spec_adapter_spawn


def client_type_for_backend(backend: str) -> type[AcpClient]:
    """Return the admitted client class for a canonical ACP backend."""
    if requires_spec_adapter_admission(backend):
        return SpecAdapterAcpClient
    return AcpClient


def requires_spec_adapter_admission(backend: str) -> bool:
    """Whether *backend* must use the public-spec pre-spawn admission path."""
    return acp_backends.is_spec_dialect(backend)
