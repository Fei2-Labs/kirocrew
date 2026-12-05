"""The kiro-cli readiness scope follows the backend's identity-store family.

Every probe behind the readiness gate asks about kiro-cli — is it installed, is
it signed in, are its agent specs present. Kiro and KAS share that identity
store, while on a Codex-only host those questions are unanswerable rather than
merely false. A not-ready answer there would refuse resume, regenerate, rewind
and /v1/chat/completions permanently while ordinary sends (deliberately
ungated) kept working. That asymmetry is worse than either extreme.

Whether one call's turn signs in through kiro-cli is answered per slot and per
endpoint shape by ``kiro_readiness.rerun_signs_in_via_kiro_cli`` — a completion
reuses the live session, an edit-resend discards it — and only a positive
answer runs the gate at all. This file pins that scope decision; the gate's
own verdicts are upstream's, and its end-to-end coverage lives in
``test_rerun_readiness_scope.py`` and ``test_openai_compat_harness_gate.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from kiro_crew.acp.types import ACP_BACKEND_KAS
from kiro_crew.agent_sdk.capabilities import capabilities_for
from kiro_crew.dashboard import kiro_readiness
from kiro_crew.dashboard.handlers import kiro_prerequisite as prereq_handler


def _sessions(provider: Any = None, alive: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        _cfg=object(),
        get_provider=lambda key: provider,
        is_provider_alive=AsyncMock(return_value=alive),
    )


def _patch_configured(monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    """The cold-start selection a rerun falls back to, as the member-aware seam answers it."""
    monkeypatch.setattr(
        "kiro_crew.dashboard.chat_handlers._configured_backend_for_slot",
        AsyncMock(return_value=backend),
    )


def _provider_with_backend(backend: str) -> Any:
    provider = SimpleNamespace()
    provider.capabilities = capabilities_for(backend)
    return provider


class TestReadinessGateBackendScope:
    """The scope decision, exercised at the seam that owns it.

    ``rerun_signs_in_via_kiro_cli`` answers True only for a turn whose harness
    signs in from kiro-cli's own store — the backends in
    ``host_auth.backends_retired_by_host_logout()``: KAS is reached through the
    authenticated Kiro relay and shares the store, while the spec adapters own
    different identity stores, so their turns are their own sign-in authority
    and the kiro-cli probe is never their gate.
    """

    def test_live_kiro_slot_keeps_the_gate_after_default_switch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live kiro session still needs the latch after the default switched away."""
        _patch_configured(monkeypatch, "codex")
        sessions = _sessions(provider=_provider_with_backend(""))
        slot = SimpleNamespace(key="s1")

        import asyncio

        assert (
            asyncio.run(
                kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, slot, reuses_live=True)
            )
            is True
        )

    def test_live_adapter_slot_opens_the_scope_after_default_switch_to_kiro(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live adapter session is not blocked by a kiro latch it never consults."""
        _patch_configured(monkeypatch, "")
        sessions = _sessions(provider=_provider_with_backend("codex"))
        slot = SimpleNamespace(key="s1")

        import asyncio

        assert (
            asyncio.run(
                kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, slot, reuses_live=True)
            )
            is False
        )

    def test_live_kas_slot_keeps_the_shared_kiro_identity_store(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """KAS signs in through the authenticated Kiro relay, so it shares the store."""
        _patch_configured(monkeypatch, "codex")
        sessions = _sessions(provider=_provider_with_backend(ACP_BACKEND_KAS))
        slot = SimpleNamespace(key="s1")

        import asyncio

        assert (
            asyncio.run(
                kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, slot, reuses_live=True)
            )
            is True
        )

    def test_a_turn_that_discards_the_live_session_follows_the_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Edit-resend and rewind cold-start from the configuration, so a live
        kiro process they discard does not name their turn's harness."""
        _patch_configured(monkeypatch, "codex")
        sessions = _sessions(provider=_provider_with_backend(""))
        slot = SimpleNamespace(key="s1")

        import asyncio

        assert (
            asyncio.run(
                kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, slot, reuses_live=False)
            )
            is False
        )

    def test_a_dead_provider_is_judged_by_the_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``get_or_create`` replaces a dead provider from the config, so the scope does too."""
        _patch_configured(monkeypatch, "codex")
        sessions = _sessions(provider=_provider_with_backend(""), alive=False)
        slot = SimpleNamespace(key="s1")

        import asyncio

        assert (
            asyncio.run(
                kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, slot, reuses_live=True)
            )
            is False
        )

    def test_a_provider_that_names_no_backend_keeps_the_gate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unknown is the closed direction: a provider without capabilities is not proof."""
        _patch_configured(monkeypatch, "codex")
        sessions = _sessions(provider=SimpleNamespace(capabilities=None))
        slot = SimpleNamespace(key="s1")

        import asyncio

        assert (
            asyncio.run(
                kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, slot, reuses_live=True)
            )
            is True
        )

    def test_default_backend_keeps_the_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The kiro path is unchanged: with no live session the config decides, closed."""
        _patch_configured(monkeypatch, "")
        sessions = _sessions(provider=None)
        slot = SimpleNamespace(key="s1")

        import asyncio

        assert (
            asyncio.run(
                kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, slot, reuses_live=True)
            )
            is True
        )

    def test_non_default_backend_opens_the_scope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """On a Codex-only host the kiro-cli probe is unanswerable, so it is not asked."""
        _patch_configured(monkeypatch, "codex")
        sessions = _sessions(provider=None)
        slot = SimpleNamespace(key="s1")

        import asyncio

        assert (
            asyncio.run(
                kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, slot, reuses_live=True)
            )
            is False
        )

    def test_an_unreadable_selection_keeps_the_gate_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fails closed: opening the gate is the permissive direction."""
        monkeypatch.setattr(
            "kiro_crew.dashboard.chat_handlers._configured_backend_for_slot",
            AsyncMock(side_effect=OSError("config unreadable")),
        )
        sessions = _sessions(provider=None)
        slot = SimpleNamespace(key="s1")

        import asyncio

        assert (
            asyncio.run(
                kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, slot, reuses_live=True)
            )
            is True
        )
        # No slot or no session manager is unreadable in the same way.
        assert asyncio.run(kiro_readiness.rerun_signs_in_via_kiro_cli(sessions, None)) is True
        assert asyncio.run(kiro_readiness.rerun_signs_in_via_kiro_cli(None, slot)) is True


class TestFirstRunWallBackendScope:
    def test_kas_uses_the_kiro_prerequisite_service(self) -> None:
        assert prereq_handler._uses_kiro_identity_store(ACP_BACKEND_KAS) is True

    def test_alt_backend_snapshot_reports_ready(self) -> None:
        snapshot = prereq_handler._alt_backend_snapshot()
        assert snapshot["ready"] is True
        assert snapshot["installed"] is True
        assert snapshot["authenticated"] is True

    def test_alt_backend_snapshot_does_not_demote_to_first_run(self) -> None:
        """``ready`` alone satisfies the blocking gate.

        ``initial_setup_complete`` is set too so no other consumer reads a
        half-ready state and raises a partial setup prompt.
        """
        assert prereq_handler._alt_backend_snapshot()["initial_setup_complete"] is True

    def test_snapshot_shape_matches_the_real_one(self) -> None:
        """Built from the same dataclass, so the shape cannot drift."""
        alt = set(prereq_handler._alt_backend_snapshot())
        real = set(prereq_handler._not_ready_snapshot())
        assert alt == real

    def test_backend_reader_fails_closed(self) -> None:
        assert prereq_handler._configured_acp_backend() in ("", "codex", "claude", "kas")
