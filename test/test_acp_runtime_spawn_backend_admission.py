"""Which backends ``AcpRuntime`` agrees to spawn.

``_spawn_admitted`` refuses a backend the runtime does not host before anything
is launched, so a misrouted session fails at once instead of as a protocol error
on another session sharing the process. The backends it hosts are the kiro-family
and codex members of ``ACP_BACKENDS_ACP_RUNTIME`` plus the harnesses the shared
runtime serves only for a chat that shares (``ACP_BACKENDS_SHARED_RUNTIME_ONLY_FOR_CHATS``),
which ``providers.acp_lifecycle.start`` routes here when the chat got a placement.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kiro_crew.acp.runtime import AcpRuntime, AcpRuntimeError
from kiro_crew.agent_sdk.backends import (
    ACP_BACKENDS_ACP_RUNTIME,
    ACP_BACKENDS_KNOWN,
    ACP_BACKENDS_SHARED_RUNTIME_ONLY_FOR_CHATS,
)

_HOSTED = ACP_BACKENDS_ACP_RUNTIME | ACP_BACKENDS_SHARED_RUNTIME_ONLY_FOR_CHATS


class _PastTheGuard(Exception):
    """Raised by the first step after the backend check, so nothing is launched."""


async def _spawn_until_first_step(backend: str, tmp_path: Path) -> AcpRuntime:
    runtime = AcpRuntime(agent="kirocrew", work_dir=str(tmp_path), acp_backend=backend)

    async def _stop(_agent: str | None) -> str | None:
        raise _PastTheGuard

    runtime._source_agent = _stop  # type: ignore[method-assign]
    await runtime._spawn_admitted()
    return runtime


@pytest.mark.parametrize("backend", sorted(ACP_BACKENDS_SHARED_RUNTIME_ONLY_FOR_CHATS))
@pytest.mark.asyncio
async def test_a_chat_shared_harness_passes_the_backend_check(backend: str, tmp_path: Path) -> None:
    """A claude, goose or deepseek chat routed to the shared runtime is spawned."""
    with pytest.raises(_PastTheGuard):
        await _spawn_until_first_step(backend, tmp_path)


@pytest.mark.parametrize("backend", sorted(ACP_BACKENDS_KNOWN - _HOSTED))
@pytest.mark.asyncio
async def test_a_backend_the_runtime_does_not_host_is_refused(backend: str, tmp_path: Path) -> None:
    with pytest.raises(AcpRuntimeError, match="not served by AcpRuntime"):
        await _spawn_until_first_step(backend, tmp_path)
