"""The fork's spec-adapter admission leaves the Claude seed to the Claude client.

``SpecAdapterAcpClient._spawn`` runs :func:`kiro_crew.acp.tool_gate.enforce`
before the child exists. For Claude, the served client already owns
``<work_dir>/.claude/settings.local.json``: it writes the seed, records it in
:mod:`kiro_crew.acp.seed_provenance` and removes it on reset. A second writer at
admission created the file first, with no provenance record, so the client read
Crew's own file as the project's: the session lost Crew's MCP tools when the
folder's ``.claude/settings.json`` set hooks, and lost the project tiers
otherwise. The file also stayed in the folder after the session ended.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_acp_seed_provenance import (  # noqa: F401 -- autouse fixtures
    _empty_claude_settings_tiers,
    _pinned_kiro_cli_version,
    isolated_records,
)

from kiro_crew.acp import claude as claude_backend
from kiro_crew.acp import seed_provenance as sp
from kiro_crew.acp import tool_gate
from kiro_crew.acp.client_spec_adapter import client_type_for_backend
from kiro_crew.acp.codex import Verdict
from kiro_crew.acp.types import ACP_BACKEND_CLAUDE
from kiro_crew.agent_sdk.backends import CC_PIN_INHERITED_MODE_ENV

_HOOKS = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "true"}]}]}}


def _project(tmp_path: Path, *, hooks: bool) -> Path:
    work = tmp_path / "project"
    (work / ".claude").mkdir(parents=True)
    if hooks:
        (work / ".claude" / "settings.json").write_text(json.dumps(_HOOKS))
    return work


def test_admission_writes_no_claude_settings_file(tmp_path: Path) -> None:
    work = _project(tmp_path, hooks=False)
    tool_gate.enforce(ACP_BACKEND_CLAUDE, work)
    assert not claude_backend.local_settings_path(work).exists()


@pytest.mark.parametrize("hooks", [True, False], ids=["project-hooks", "no-project-hooks"])
def test_admitted_claude_session_owns_its_seed_and_gets_crew_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hooks: bool
) -> None:
    monkeypatch.setenv(CC_PIN_INHERITED_MODE_ENV, "1")
    work = _project(tmp_path, hooks=hooks)
    client = client_type_for_backend(ACP_BACKEND_CLAUDE)(
        work_dir=work, acp_backend=ACP_BACKEND_CLAUDE
    )
    tool_gate.enforce(ACP_BACKEND_CLAUDE, work)
    client._write_claude_local_settings()

    local = claude_backend.local_settings_path(work)
    assert client._permission_surface_governed
    assert not client._claude_local_settings_excluded
    assert client._claude_tools_withheld_reason is None
    assert sp.recorded_durable(local) is not None
    # Upstream's seed names the asking mode itself when no other settings file picks
    # one (upstream #52829, since claude-agent-acp 0.101.0 starts in ``auto``).
    assert claude_backend.configured_permission_mode(work) == "default"
    assert tool_gate.resolve_verdict(ACP_BACKEND_CLAUDE, work)[0] is Verdict.ROUTED
    assert "kirocrew-core" in {e["name"] for e in client._spec_session_mcp_servers()}


def test_without_the_pin_an_unmoded_seed_is_not_claimed_routed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(CC_PIN_INHERITED_MODE_ENV, raising=False)
    work = _project(tmp_path, hooks=False)
    # The project's own settings pick the mode, so upstream's seed names none and
    # the session's mode is not Crew's to vouch for without the pin.
    (work / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}})
    )
    client = client_type_for_backend(ACP_BACKEND_CLAUDE)(
        work_dir=work, acp_backend=ACP_BACKEND_CLAUDE
    )
    client._write_claude_local_settings()
    assert claude_backend.configured_permission_mode(work) == ""
    assert tool_gate.resolve_verdict(ACP_BACKEND_CLAUDE, work)[0] is Verdict.INDETERMINATE
