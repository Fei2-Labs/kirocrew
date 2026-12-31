"""SpecAdapterAcpClient composes with the served per-backend client class.

Regression pin for the merge regression where constructing ``SpecAdapterAcpClient``
directly bypassed upstream's per-backend dispatch (``AcpClient.__init_subclass__``
/ ``_client_class_by_backend``): claude, goose, opencode, deepseek and friends
lost their served class and hit the AcpError refusals (seeds settings / reads
back mode / defers shell permission).
"""

from __future__ import annotations

import asyncio
from unittest import mock

import pytest

from kiro_crew.acp import backends as acp_backends
from kiro_crew.acp.client_class import AcpClient
from kiro_crew.acp.client_spec_adapter import SpecAdapterAcpClient


def _has_descriptor(backend: str) -> bool:
    try:
        acp_backends.descriptor_for(backend)
        return True
    except acp_backends.UnknownAcpBackend:
        return False


def _build(backend: str, tmp_path) -> AcpClient:
    """Build the client the way AcpProvider does for a spec backend: direct construction."""
    return SpecAdapterAcpClient(
        work_dir=str(tmp_path),
        acp_backend=backend,
    )


def test_every_spec_backend_with_a_served_class_composes(tmp_path):
    served_spec = []
    for backend in sorted(AcpClient._client_class_by_backend):
        # An edition backend with no registry adapter installed (mimocode) has no
        # descriptor at all -- is_spec_dialect raises for it -- and constructing
        # its client is refused upstream of the adapter compose, in production
        # exactly as here, so it is not a dispatch subject.
        if not _has_descriptor(backend) or not acp_backends.is_spec_dialect(backend):
            continue
        served_spec.append(backend)
    assert served_spec, "fixture is inert: no spec-dialect backend has a served client class"
    for backend in served_spec:
        served_cls = AcpClient._client_class_by_backend[backend]
        client = _build(backend, tmp_path / backend)
        assert isinstance(client, SpecAdapterAcpClient), backend
        assert isinstance(
            client, served_cls
        ), f"{backend}: the composed client lost its served class {served_cls.__name__}"
        assert type(client) is not SpecAdapterAcpClient, backend


def test_a_spec_backend_without_a_served_class_stays_plain(tmp_path):
    assert "pi" not in AcpClient._client_class_by_backend
    assert acp_backends.is_spec_dialect("pi")
    client = _build("pi", tmp_path / "pi")
    assert type(client) is SpecAdapterAcpClient
    assert isinstance(client, AcpClient)


def test_admission_checks_run_before_the_served_spawn(tmp_path):
    pytest.importorskip("kiro_crew.acp.spec_agent_guard")
    from kiro_crew.acp import spec_agent_guard, tool_gate

    backend = next(
        b
        for b in sorted(AcpClient._client_class_by_backend)
        if _has_descriptor(b) and acp_backends.is_spec_dialect(b)
    )
    served_cls = AcpClient._client_class_by_backend[backend]
    client = _build(backend, tmp_path / backend)
    calls: list[str] = []

    async def fake_served_spawn(self):
        calls.append("served_spawn")

    with (
        mock.patch.object(
            spec_agent_guard,
            "assert_agent_permitted",
            side_effect=lambda *a, **k: calls.append("agent_guard"),
        ),
        mock.patch.object(
            tool_gate,
            "enforce",
            side_effect=lambda *a, **k: calls.append("tool_gate"),
        ),
        mock.patch.object(served_cls, "_spawn", fake_served_spawn),
    ):
        asyncio.run(client._spawn())
    assert calls == ["agent_guard", "tool_gate", "served_spawn"]


def test_spec_adapter_initialize_session_sends_no_empty_permission_option(tmp_path):
    """pi's routing is VERIFIED_GATE_EXTENSION, so the adapter must not arm SESSION_CONFIG.

    pi-acp 0.0.35 rejects ``session/set_config_option {configId: '', value: ''}``
    with ``-32602 Unknown config option:`` and the session dies as
    AcpToolGateUnroutable before the first prompt.
    """
    from kiro_crew import acp_tool_gate

    assert acp_tool_gate.routing_for("pi") is acp_tool_gate.Routing.VERIFIED_GATE_EXTENSION
    assert acp_tool_gate.permission_config_for("pi") == ("", "")
    client = _build("pi", tmp_path / "pi")
    writes: list[tuple[str, str]] = []

    async def fake_write(config_id: str, value: str) -> None:
        writes.append((config_id, value))

    async def fake_handshake(self, *, new_session_only: bool = False) -> None:
        return None

    client.set_config_option = fake_write  # type: ignore[method-assign]
    with mock.patch.object(AcpClient, "_initialize_session", fake_handshake):
        asyncio.run(client._initialize_session())
    assert ("", "") not in writes


def test_spec_adapter_initialize_session_still_arms_session_config_backends(tmp_path):
    """The guard keeps arming every SESSION_CONFIG backend composed through the adapter."""
    from kiro_crew import acp_tool_gate

    backend = "codex"
    assert acp_tool_gate.routing_for(backend) is acp_tool_gate.Routing.SESSION_CONFIG
    option_id, value = acp_tool_gate.permission_config_for(backend)
    client = _build(backend, tmp_path / backend)
    client._acp_config_options = [
        {"id": option_id, "options": [{"value": value}]},
    ]
    writes: list[tuple[str, str]] = []

    async def fake_write(config_id: str, value: str) -> None:
        writes.append((config_id, value))

    async def fake_handshake(self, *, new_session_only: bool = False) -> None:
        return None

    client.set_config_option = fake_write  # type: ignore[method-assign]
    with mock.patch.object(AcpClient, "_initialize_session", fake_handshake):
        asyncio.run(client._initialize_session())
    assert writes == [(option_id, value)]


def test_a_refusal_means_the_served_spawn_never_runs(tmp_path):
    from kiro_crew.acp import spec_agent_guard, tool_gate

    backend = next(
        b
        for b in sorted(AcpClient._client_class_by_backend)
        if _has_descriptor(b) and acp_backends.is_spec_dialect(b)
    )
    served_cls = AcpClient._client_class_by_backend[backend]
    calls: list[str] = []

    async def fake_served_spawn(self):
        calls.append("served_spawn")

    for failing in ("agent_guard", "tool_gate"):
        client = _build(backend, tmp_path / f"{backend}-{failing}")
        guard_side = (
            mock.Mock(side_effect=spec_agent_guard.SpecAdapterAgentRefused("refused"))
            if failing == "agent_guard"
            else mock.Mock()
        )
        gate_side = (
            mock.Mock(side_effect=tool_gate.ToolGateUnroutable("refused"))
            if failing == "tool_gate"
            else mock.Mock()
        )
        with (
            mock.patch.object(spec_agent_guard, "assert_agent_permitted", guard_side),
            mock.patch.object(tool_gate, "enforce", gate_side),
            mock.patch.object(served_cls, "_spawn", fake_served_spawn),
        ):
            with pytest.raises(Exception):
                asyncio.run(client._spawn())
        assert "served_spawn" not in calls, failing
