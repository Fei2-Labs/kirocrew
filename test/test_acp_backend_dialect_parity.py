"""Dialect and capability parity across every registered ACP backend.

Phase 4 converted eleven ``not is_claude`` inferences into positive dialect and
capability tests. These tests exist to stop the inference coming back: each one
is written over *every* registered backend rather than over the two that existed
when the branch was authored, so adding a fifth backend fails here instead of
silently inheriting the kiro arm.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from kiro_crew.acp import backends
from kiro_crew.acp.backends import CAP_SESSION_SHARING, Dialect
from kiro_crew.acp.client import AcpClient
from kiro_crew.acp.client_turn_control import _CLIENT_STEERING_REQUEST_METHODS
from kiro_crew.acp.runtime import AcpRuntime, AcpRuntimeError
from kiro_crew.acp.types import (
    ACP_BACKEND_CLAUDE,
    ACP_BACKEND_CODEX,
    ACP_BACKEND_GOOSE,
    ACP_BACKEND_KAS,
    ACP_BACKEND_KIRO,
    ACP_BACKEND_OPENCODE,
    ACP_BACKEND_PI,
    ACP_BACKENDS_ACP_RUNTIME,
    ACP_BACKENDS_KNOWN,
    ACP_BACKENDS_SESSION_SHARING,
    ACP_BACKENDS_STEER,
    ACP_BACKENDS_STEER_CONCURRENT_PROMPT,
    ACP_BACKENDS_STEERING_REQUEST,
)
from kiro_crew.agent_sdk.backends import ACP_BACKENDS_SHARED_RUNTIME_ONLY_FOR_CHATS

ALL_BACKENDS = sorted(ACP_BACKENDS_KNOWN)
#: What ``AcpRuntime`` spawns: its own backends plus the harnesses it serves
#: only for a chat that shares a runtime.
_RUNTIME_HOSTED = ACP_BACKENDS_ACP_RUNTIME | ACP_BACKENDS_SHARED_RUNTIME_ONLY_FOR_CHATS


def _client(backend: str, tmp_path: Any) -> AcpClient:
    return AcpClient(agent="kirocrew", work_dir=str(tmp_path), acp_backend=backend)


@pytest.mark.parametrize("backend", ALL_BACKENDS)
def test_exactly_one_dialect_holds(backend: str, tmp_path: Any) -> None:
    """A backend speaks exactly one dialect — never both, never neither.

    ``_is_kiro`` and ``_is_spec_adapter`` replaced a single negation, so the two
    together must still partition the backend space. If a future backend
    satisfies neither, code guarded by both predicates is silently skipped.
    """
    client = _client(backend, tmp_path)
    assert client._is_kiro is not client._is_spec_adapter


@pytest.mark.parametrize("backend", ALL_BACKENDS)
def test_dialect_predicates_match_the_descriptor(backend: str, tmp_path: Any) -> None:
    client = _client(backend, tmp_path)
    expected = backends.dialect_of(backend)
    assert client._is_kiro is (expected is Dialect.KIRO)
    assert client._is_spec_adapter is (expected is Dialect.SPEC)


def test_kiro_and_kas_share_the_kiro_dialect(tmp_path: Any) -> None:
    """KAS speaks kiro's dialect, so it must keep taking the kiro arm.

    This is the regression that matters most for the phase: KAS rode eight of
    the eleven negations, so converting them must not move KAS anywhere.
    """
    assert _client(ACP_BACKEND_KIRO, tmp_path)._is_kiro
    assert _client(ACP_BACKEND_KAS, tmp_path)._is_kiro


def test_both_adapters_are_spec_dialect(tmp_path: Any) -> None:
    assert _client(ACP_BACKEND_CLAUDE, tmp_path)._is_spec_adapter
    assert _client(ACP_BACKEND_CODEX, tmp_path)._is_spec_adapter
    assert _client(ACP_BACKEND_GOOSE, tmp_path)._is_spec_adapter
    assert _client(ACP_BACKEND_OPENCODE, tmp_path)._is_spec_adapter
    assert _client(ACP_BACKEND_PI, tmp_path)._is_spec_adapter


@pytest.mark.parametrize("backend", ALL_BACKENDS)
def test_supports_steer_is_declared_not_inferred(backend: str, tmp_path: Any) -> None:
    """Steer support answers from declared membership, never ``not _is_claude``.

    The declared sets are ``ACP_BACKENDS_STEER`` (kiro's ``_session/steer``),
    ``ACP_BACKENDS_STEER_CONCURRENT_PROMPT`` (a second ``session/prompt``), and
    the ``ACP_BACKENDS_STEERING_REQUEST`` members this client speaks a request
    for (``_CLIENT_STEERING_REQUEST_METHODS``). The other steering-request
    members read False until the handshake advertises their capability, which a
    fresh client has not seen — negotiated, but still not inferred.
    """
    client = _client(backend, tmp_path)
    expected = (
        backend in ACP_BACKENDS_STEER
        or backend in ACP_BACKENDS_STEER_CONCURRENT_PROMPT
        or (
            backend in ACP_BACKENDS_STEERING_REQUEST and backend in _CLIENT_STEERING_REQUEST_METHODS
        )
    )
    assert client.supports_steer is expected


def test_kas_steer_is_verified(tmp_path: Any) -> None:
    """KAS shares kiro-cli's ``_session/steer``; spec adapters steer by other means."""
    assert _client(ACP_BACKEND_KIRO, tmp_path).supports_steer
    assert _client(ACP_BACKEND_KAS, tmp_path).supports_steer
    assert ACP_BACKEND_KAS in ACP_BACKENDS_STEER
    # ``ACP_BACKENDS_STEER`` stays kiro-only: the adapters steer through other
    # wire shapes instead — goose speaks its own steering request and opencode a
    # second ``session/prompt`` — while claude, codex and pi's ``_session/steering``
    # read False before the handshake advertises it.
    assert not _client(ACP_BACKEND_CLAUDE, tmp_path).supports_steer
    assert not _client(ACP_BACKEND_CODEX, tmp_path).supports_steer
    assert not _client(ACP_BACKEND_PI, tmp_path).supports_steer
    assert _client(ACP_BACKEND_GOOSE, tmp_path).supports_steer
    assert _client(ACP_BACKEND_OPENCODE, tmp_path).supports_steer
    for backend in (
        ACP_BACKEND_CLAUDE,
        ACP_BACKEND_CODEX,
        ACP_BACKEND_GOOSE,
        ACP_BACKEND_OPENCODE,
        ACP_BACKEND_PI,
    ):
        assert backend not in ACP_BACKENDS_STEER


@pytest.mark.asyncio
async def test_kas_steer_sends_the_measured_method(tmp_path: Any) -> None:
    """KAS steer writes ``_session/steer`` and does not await a response."""
    client = _client(ACP_BACKEND_KAS, tmp_path)
    client._session_id = "kas-session"
    client._send_request = AsyncMock(return_value=7)
    assert await client.steer("focus on the tests") is True
    client._send_request.assert_awaited_once_with(
        "_session/steer",
        {
            "sessionId": "kas-session",
            "message": "<user_message>\nfocus on the tests\n</user_message>",
        },
    )


@pytest.mark.parametrize(
    "backend",
    [
        ACP_BACKEND_CLAUDE,
        ACP_BACKEND_CODEX,
        ACP_BACKEND_GOOSE,
        ACP_BACKEND_OPENCODE,
        ACP_BACKEND_PI,
    ],
)
@pytest.mark.asyncio
async def test_spec_adapter_steer_refuses_without_sending(backend: str, tmp_path: Any) -> None:
    """A missing ``_session/steer`` is a typed refusal, not a hang."""
    client = _client(backend, tmp_path)
    client._session_id = "adapter-session"
    client._send_request = AsyncMock(return_value=1)
    assert await client.steer("correct the task") is False
    client._send_request.assert_not_awaited()


@pytest.mark.parametrize(
    "backend",
    [
        ACP_BACKEND_CLAUDE,
        ACP_BACKEND_CODEX,
        ACP_BACKEND_GOOSE,
        ACP_BACKEND_OPENCODE,
        ACP_BACKEND_PI,
    ],
)
@pytest.mark.asyncio
async def test_spec_backends_set_model_via_config_option(backend: str, tmp_path: Any) -> None:
    client = _client(backend, tmp_path)
    client._session_id = "session-1"
    client.set_config_option = AsyncMock()
    client._send_request = AsyncMock()

    await client.set_model("backend-model")

    client.set_config_option.assert_awaited_once_with("model", "backend-model")
    client._send_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_kiro_set_model_keeps_the_native_method(tmp_path: Any) -> None:
    client = _client(ACP_BACKEND_KIRO, tmp_path)
    client._session_id = "session-1"
    client.set_config_option = AsyncMock()
    client._send_request = AsyncMock(return_value=1)

    await client.set_model("kiro-model")

    client.set_config_option.assert_not_awaited()
    client._send_request.assert_awaited_once()


class TestRuntimeCapabilityGate:
    """AcpRuntime serves the backends routed to it, and refuses the rest.

    Routed here means a member of ACP_BACKENDS_ACP_RUNTIME, or a member of
    ACP_BACKENDS_SHARED_RUNTIME_ONLY_FOR_CHATS whose chat holds a sharing
    placement (``providers.acp_lifecycle.start``).

    The gate asks about membership in ACP_BACKENDS_ACP_RUNTIME, NOT about
    CAP_SESSION_SHARING. Those are different questions: one is the transport a
    backend is routed to, the other is whether one process may multiplex
    sessions. They disagree whenever a harness runs on the shared runtime but
    may not share it — KAS was exactly that case until keep-aware teardown
    landed upstream and it joined ACP_BACKENDS_SESSION_SHARING. Gating on the
    capability took KAS out entirely back then — `is_acp_runtime_backend` routed
    it here and the guard then refused it — so the tests below pin membership,
    and the source shape is pinned because the two data sources can disagree
    again the next time a harness is graduated onto the runtime before its
    teardown is measured.
    """

    @pytest.mark.parametrize(
        "backend",
        [b for b in ALL_BACKENDS if b not in _RUNTIME_HOSTED],
    )
    @pytest.mark.asyncio
    async def test_spawn_refuses_a_backend_it_does_not_serve(
        self, backend: str, tmp_path: Any
    ) -> None:
        runtime = AcpRuntime(agent="kirocrew", work_dir=str(tmp_path), acp_backend=backend)
        with pytest.raises(AcpRuntimeError, match="not served by AcpRuntime"):
            await runtime.spawn()

    def test_the_spawn_gate_asks_membership_not_a_capability(self) -> None:
        """The regression this gate caused, pinned without side effects.

        KAS was in ACP_BACKENDS_ACP_RUNTIME while being held out of
        ACP_BACKENDS_SESSION_SHARING, so it was the one backend a
        capability-shaped guard got wrong — every other backend gave the same
        answer either way, which is why it went unnoticed. Keep-aware teardown
        has since landed upstream and KAS shares sessions now, so today the set
        and the capability agree on every backend — but they remain two separate
        data sources (``test_acp_capability_sets_leaf.py`` pins the sets,
        ``test_acp_backend_registry.py`` pins their agreement), and the spawn
        question stays the transport one. Asserted by source inspection because
        exercising spawn() would exec a real process.
        """
        import inspect

        assert ACP_BACKEND_KAS in ACP_BACKENDS_ACP_RUNTIME
        # The agreement the guard must NOT rely on: it holds today because KAS
        # graduated into sharing, and a harness graduated onto the runtime
        # before its teardown is measured breaks it again.
        assert backends.supports(ACP_BACKEND_KAS, CAP_SESSION_SHARING) is (
            ACP_BACKEND_KAS in ACP_BACKENDS_SESSION_SHARING
        )

        source = inspect.getsource(AcpRuntime._spawn_admitted)
        assert (
            "ACP_BACKENDS_ACP_RUNTIME" in source
        ), "the runtime gate must ask about membership in the set it serves"
        # The CALL, not the word: the comment above the guard names the constant
        # precisely to explain why it is the wrong question.
        assert (
            "supports(" not in source
        ), "gating spawn on a capability lookup refuses a backend routed here the moment its sharing capability lags its runtime membership"

    @pytest.mark.asyncio
    async def test_gate_refuses_before_touching_the_filesystem(self, tmp_path: Any) -> None:
        """The refusal must precede any side effect.

        A gate that fires after the work dir is created or the binary resolved
        leaves residue for a session that was never allowed to start.
        """
        work_dir = tmp_path / "never-created"
        # OPENCODE, not codex or claude: the refusal under test is "this backend
        # is not served by AcpRuntime". Codex runs on the runtime unconditionally
        # and claude is served here for a chat that shares, so neither is ever
        # refused. OpenCode is in neither set, so it is genuinely ineligible.
        assert ACP_BACKEND_OPENCODE not in _RUNTIME_HOSTED
        runtime = AcpRuntime(
            agent="kirocrew", work_dir=str(work_dir), acp_backend=ACP_BACKEND_OPENCODE
        )
        with pytest.raises(AcpRuntimeError):
            await runtime.spawn()
        assert not work_dir.exists()


class TestStartArmAgreesWithEligibility:
    """start() routes on eligibility, so the two can never disagree."""

    @pytest.mark.parametrize("backend", ALL_BACKENDS)
    def test_eligibility_matches_the_capability(self, backend: str) -> None:
        """Exercises the real property against a stub client.

        Read through the descriptor rather than restating the expected value per
        backend, so a capability change in the table is picked up here instead of
        needing this test edited alongside it.
        """
        from kiro_crew.providers.acp import AcpProvider

        client = MagicMock()
        client.backend = backend
        eligible = AcpProvider.is_session_sharing_eligible.fget(  # type: ignore[attr-defined]
            _StubProvider(client)
        )
        if backend == ACP_BACKEND_KAS:
            # For KAS the capability is necessary, not sufficient: its own
            # process must also qualify (``kas_subagent_sharing.runtime_hosts_subagents``
            # — close verb advertised, engine at the sharing floor, not machine
            # mode, not chat-shared, sandbox tier not tightened). A bare stub
            # client carries no qualifying runtime, so eligibility reads False
            # even though the capability graduated to SUPPORTED when keep-aware
            # teardown landed upstream. The per-process half is exercised
            # against real runtimes in ``test_kas_subagent_sharing.py``.
            assert backends.supports(backend, CAP_SESSION_SHARING) is True
            assert eligible is False
        else:
            assert eligible is backends.supports(backend, CAP_SESSION_SHARING)

    def test_start_routes_on_a_named_set_not_a_negation(self) -> None:
        """start() must route on positive membership, never on "not claude".

        This REPLACES an earlier assertion that start() had to read
        ``is_session_sharing_eligible`` itself. That coupling is wrong:
        ``ACP_BACKENDS_ACP_RUNTIME`` answers the transport question, while the
        eligibility property answers the multiplexing one — and for KAS that
        answer is per-PROCESS (``kas_subagent_sharing.runtime_hosts_subagents``),
        so a KAS chat whose own process cannot host sub-agents still must start
        on the shared runtime. Forcing the two expressions to agree would stop
        exactly that process from starting.

        What must still hold is harness parity H5: the arm is chosen by a named
        set, so a backend added later cannot inherit the kiro-family path by
        being "not claude". Pinned by source inspection because exercising
        start() would spawn a subprocess.
        """
        import inspect

        from kiro_crew.providers.acp import AcpProvider

        source = inspect.getsource(AcpProvider.start)
        assert "is_acp_runtime_backend" in source
        assert "is_claude_backend" not in source


class _StubProvider:
    """Minimal stand-in exposing only what the property under test reads."""

    def __init__(self, client: Any) -> None:
        self._client = client
