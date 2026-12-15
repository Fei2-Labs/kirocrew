"""The spec-adapter MCP delivery gate of an ``AcpClient`` session (fork-owned).

Whether a public-spec backend's permission route lets Crew deliver its managed MCP
servers, and the composition of the spec array once it does. Moved out of
:mod:`kiro_crew.acp.client_mcp_array` whole; the class binds each function here by
name, so a patch of the method on the class or on an instance reaches every caller.

Instance fields written: ``_spec_mcp_server_names``.

Instance fields read: ``_channel_id``, ``_session_key``, ``_work_dir``.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any

from kiro_crew.acp.types import ACP_BACKEND_GOOSE

if TYPE_CHECKING:
    from kiro_crew.acp.client import AcpClient

logger = logging.getLogger("kiro_crew.acp.client")


def _spec_session_mcp_delivery(self: AcpClient) -> tuple[bool, list[dict[str, Any]]]:
    """Whether the backend's permission route permits Crew MCP delivery."""
    if self._is_kiro:
        return True, []
    from kiro_crew.acp import backends as acp_backends
    from kiro_crew.acp import tool_gate
    from kiro_crew.acp.codex import Verdict

    descriptor = acp_backends.descriptor_for(self.backend)
    if (
        descriptor.routing is acp_backends.Routing.SESSION_CONFIG
        or self.backend == ACP_BACKEND_GOOSE
    ):
        logger.warning(
            "%s receives no Crew MCP servers before its permission route is established",
            self.backend,
        )
        return False, []
    from kiro_crew.acp import spec_servers

    if self._session_excludes_local_settings():
        # The project-owned settings file is not this session's permission
        # surface at all: it is left out of the session's setting sources, so
        # no mode or allow rule it holds can reach the adapter, and a verdict
        # probed from its bytes would describe a file the session never loads.
        # The route is proven by the exclusion itself -- no foreign allow can
        # pre-approve a call, Crew's restrictions ride inline, and
        # ``allowDangerouslySkipPermissions`` is off -- and by
        # :meth:`_pin_claude_starting_mode`, which engages on exactly this path
        # and pins the asking mode or stops the session before the first
        # prompt. Skipping the probe also honours the writer's own rule: the
        # project file is never read to decide.
        return True, spec_servers.managed_spec_servers()
    try:
        verdict, reason = tool_gate.resolve_verdict(self.backend, self._work_dir)
    except Exception:
        logger.warning(
            "spec MCP: routing verdict unavailable; withholding Crew servers", exc_info=True
        )
        return False, []
    if verdict is not Verdict.ROUTED:
        logger.warning(
            "%s has no proven tool-gate route; withholding Crew MCP servers (%s)",
            self.backend,
            reason,
        )
        return False, []
    return True, spec_servers.managed_spec_servers()


def _spec_session_mcp_servers(self: AcpClient) -> list[dict[str, Any]]:
    """Return the gate-approved managed servers for the session.

    The complete `session/new` array is assembled by
    `_gated_session_mcp_servers`; this compatibility seam exposes only the
    managed spec entries for callers that inspect that decision directly.
    """
    _, managed = self._spec_session_mcp_delivery()
    return managed


def _compose_spec_mcp_servers(
    self: AcpClient,
    session_servers: list[dict[str, Any]],
    managed: list[dict[str, Any]],
    pooled: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The spec array composition: session servers merged with the managed and pooled ones.

    A per-backend hook (harness-parity H13). The shared composition passes every
    server through the stdio merger, which rewrites transports; a backend whose
    mirror composes both sources itself (opencode) overrides this so its remote
    transport fields survive.
    """
    from kiro_crew.acp import spec_servers

    servers = spec_servers.merge_session_servers(session_servers, managed)
    return spec_servers.merge_session_servers(servers, pooled)


async def _gated_session_mcp_servers(self: AcpClient) -> list[dict[str, Any]]:
    """Compose the spec array with the tool-gate-approved managed servers."""
    pooled = await asyncio.to_thread(self._pooled_mcp_servers)
    if self._is_kiro:
        return pooled
    delivery_allowed, managed = await asyncio.to_thread(self._spec_session_mcp_delivery)
    if not delivery_allowed:
        self._spec_mcp_server_names = frozenset()
        return []
    from kiro_crew.acp import spec_servers

    servers = self._compose_spec_mcp_servers(self._session_mcp_servers(), managed, pooled)
    bound = os.environ.get("KIROCREW_BOUND_PORT") or os.environ.get("KIROCREW_PORT") or ""
    servers = spec_servers.pin_session_callback_env(
        servers,
        session_key=self._session_key or "",
        channel_id=self._channel_id or "",
        bound_port=bound,
    )
    self._spec_mcp_server_names = frozenset(
        server["name"]
        for server in servers
        if isinstance(server, dict) and isinstance(server.get("name"), str) and server["name"]
    )
    return servers
