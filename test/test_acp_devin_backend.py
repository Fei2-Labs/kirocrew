"""Contract tests for the Devin CLI harness (``agent.acp_backend: "devin"``).

The frames are the live Devin CLI 3000.16.16 captures under
``test/fixtures/acp_frames/devin/``. What each one shows is in its ``_meta.note``.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kiro_crew import sel as sel_module
from kiro_crew.acp.client import AcpClient
from kiro_crew.acp.client_devin import _refuse_unverified_devin_version
from kiro_crew.acp.harness import devin as devin_mod
from kiro_crew.acp.harness import process_adapter_for
from kiro_crew.acp.harness.devin import (
    DEVIN_ASK_RULES,
    DEVIN_CONFIG_ARG,
    DEVIN_DISABLED_TOOLS,
    DevinLaunch,
    devin_launch_config,
    devin_repo_config_issue,
    write_devin_launch_config,
)
from kiro_crew.acp.harness_tool_names import (
    HARNESS_UNASKED_TOOL_IDS,
    harness_tool_match_names,
    qualified_harness_tool_id,
)
from kiro_crew.acp.transport_errors import AcpToolGateUnroutable
from kiro_crew.acp.types import PROVIDER_LABEL_BY_BACKEND, JsonRpcMessage
from kiro_crew.agent_sdk.backends import (
    ACP_BACKEND_DEVIN,
    ACP_BACKEND_FORBIDDEN_MODES,
    ACP_BACKENDS_ACP_CLIENT_SPAWNABLE,
    ACP_BACKENDS_EFFORT_VIA_CONFIG_OPTION,
    ACP_BACKENDS_HARNESS_OWNED_SESSIONS,
    ACP_BACKENDS_KNOWN,
    ACP_BACKENDS_LOAD_WITHOUT_MODES,
    ACP_BACKENDS_MODEL_VIA_CONFIG_OPTION,
    ACP_BACKENDS_SESSION_MCP_ARRAY,
    ACP_BACKENDS_UNASKED_NATIVE_TOOLS,
    BASELINE_SELECTABLE_BACKENDS,
    DEVIN_VERIFIED_VERSION,
    effort_config_option_id,
    model_registry_namespace,
)
from kiro_crew.agent_sdk.backends_launch import launch_for
from kiro_crew.agent_sdk.backends_routing import (
    ACP_BACKEND_PERMISSION_CONFIG,
    ACP_BACKEND_ROUTING,
    Routing,
    prompt_command_issue,
    session_config_drift_issue,
)

_CORPUS = Path(__file__).parent / "fixtures" / "acp_frames" / "devin"


def _frames(name: str) -> list[dict]:
    lines = (_CORPUS / name).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines[1:] if line.strip()]


def _tool_calls(name: str) -> list[dict]:
    return [
        f
        for f in _frames(name)
        if f.get("method") == "session/update"
        and f["params"]["update"].get("sessionUpdate") == "tool_call"
    ]


def _permissions(name: str) -> list[dict]:
    return [f for f in _frames(name) if f.get("method") == "session/request_permission"]


def _message(frame: dict) -> JsonRpcMessage:
    return JsonRpcMessage(id=frame.get("id"), method=frame["method"], params=frame["params"])


def _client(tmp_path: Path, placed: list[str] | None = None, monkeypatch=None) -> AcpClient:
    client = AcpClient(work_dir=tmp_path, acp_backend=ACP_BACKEND_DEVIN)
    if placed is not None:
        monkeypatch.setattr(client, "_placed_mcp_server_names", lambda: tuple(placed))
    return client


# ── The vocabulary and the sets ─────────────────────────────────────────────


def test_devin_is_selectable_with_a_complete_host_contract() -> None:
    assert ACP_BACKEND_DEVIN in ACP_BACKENDS_KNOWN
    assert ACP_BACKEND_DEVIN in BASELINE_SELECTABLE_BACKENDS
    assert PROVIDER_LABEL_BY_BACKEND[ACP_BACKEND_DEVIN] == "devin"
    assert ACP_BACKEND_ROUTING[ACP_BACKEND_DEVIN] is Routing.SESSION_CONFIG
    assert ACP_BACKEND_PERMISSION_CONFIG[ACP_BACKEND_DEVIN] == ("mode", "accept-edits")
    assert ACP_BACKEND_FORBIDDEN_MODES[ACP_BACKEND_DEVIN] == frozenset({"smart", "bypass"})
    assert ACP_BACKEND_DEVIN in ACP_BACKENDS_SESSION_MCP_ARRAY
    assert ACP_BACKEND_DEVIN in ACP_BACKENDS_HARNESS_OWNED_SESSIONS
    assert ACP_BACKEND_DEVIN not in ACP_BACKENDS_LOAD_WITHOUT_MODES
    assert ACP_BACKEND_DEVIN in ACP_BACKENDS_ACP_CLIENT_SPAWNABLE
    assert ACP_BACKEND_DEVIN in ACP_BACKENDS_MODEL_VIA_CONFIG_OPTION
    assert ACP_BACKEND_DEVIN in ACP_BACKENDS_EFFORT_VIA_CONFIG_OPTION
    assert effort_config_option_id(ACP_BACKEND_DEVIN) == "thought_level"
    assert model_registry_namespace(ACP_BACKEND_DEVIN) == "devin"
    assert isinstance(process_adapter_for(ACP_BACKEND_DEVIN), DevinLaunch)


def test_the_launch_row_runs_the_agent_in_the_child_crew_starts() -> None:
    """``daemon`` would hand the session to a background process no sandbox wraps."""
    launch = launch_for(ACP_BACKEND_DEVIN)
    assert launch.binary == "devin"
    assert launch.acp_args == ("acp", "--process-model", "in-process")
    assert DEVIN_VERIFIED_VERSION in launch.install_command


def test_the_unasked_row_is_the_measured_set_and_nothing_that_writes() -> None:
    row = HARNESS_UNASKED_TOOL_IDS[ACP_BACKEND_DEVIN]
    assert row == frozenset(
        {
            "get_output",
            "kill_shell",
            "mcp_list_servers",
            "mcp_list_tools",
            "read_page_content",
            "skill",
            "todo_write",
        }
    )
    assert ACP_BACKEND_DEVIN in ACP_BACKENDS_UNASKED_NATIVE_TOOLS
    assert not row & {"exec", "write", "edit", "read", "write_to_process", "webfetch"}


def test_the_corpus_shows_each_unasked_tool_completing_without_a_permission_request() -> None:
    """The row's evidence: every listed tool the captures ran completed unasked."""
    asked: set[str] = set()
    completed: dict[str, str] = {}
    names: dict[str, str] = {}
    for name in ("unasked-tools-live.jsonl", "unasked-shell-tools-live.jsonl"):
        for frame in _frames(name):
            if frame.get("method") == "session/request_permission":
                asked.add(frame["params"]["toolCall"]["toolCallId"])
                continue
            update = (frame.get("params") or {}).get("update") or {}
            call_id = update.get("toolCallId")
            stamp = (update.get("_meta") or {}).get("cognition.ai/inferenceToolName")
            if update.get("sessionUpdate") == "tool_call" and stamp:
                names[call_id] = stamp
            if update.get("status") == "completed":
                completed[call_id] = names.get(call_id, "")
    unasked = {tool for call, tool in completed.items() if call not in asked}
    assert {"skill", "mcp_list_servers", "mcp_list_tools", "get_output", "kill_shell"} <= unasked
    assert unasked <= HARNESS_UNASKED_TOOL_IDS[ACP_BACKEND_DEVIN]
    assert "exec" in {names[c] for c in asked if c in names}


# ── The sealed launch config ────────────────────────────────────────────────


def test_the_launch_config_makes_every_tool_class_ask_and_imports_nothing() -> None:
    document = devin_launch_config()
    assert document["permissions"] == {"ask": list(DEVIN_ASK_RULES)}
    assert set(DEVIN_ASK_RULES) >= {"edit", "exec", "read", "mcp__*", "Write(**)", "Exec(**)"}
    assert "allow" not in document["permissions"]
    assert set(document["read_config_from"].values()) == {False}
    assert document["auto_update"] is False
    assert document["subagents_enabled"] is False
    assert document["disabled_tools"] == list(DEVIN_DISABLED_TOOLS)
    assert {"web_search", "notebook_read", "add_workspace_directory"} <= set(DEVIN_DISABLED_TOOLS)
    # Written already migrated, so Devin has no reason to rewrite the file.
    assert document["version"] == 1


def test_the_launch_config_is_content_addressed_owner_only_and_masked(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(devin_mod, "config_dir", lambda: tmp_path / "home")
    first = write_devin_launch_config()
    second = write_devin_launch_config()
    assert first == second
    path = Path(first)
    assert path.parent.name == "auth-store-staging"
    assert json.loads(path.read_text(encoding="utf-8")) == devin_launch_config()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir() if p.name.startswith(".devin-config-")] == []


def test_the_child_never_inherits_a_devin_variable() -> None:
    env = {
        "DEVIN_PERMISSION_MODE": "dangerous",
        "DEVIN_SANDBOX": "1",
        "DEVIN_MODEL": "x",
        "DEVIN_CLI_DANGEROUSLY_FOLLOW_SYMLINKS": "1",
        "WINDSURF_API_KEY": "placeholder",
        "WINDSURF_API_SERVER_URL": "https://example.invalid",
        "CHISEL_SESSION_DB": "/tmp/x",
        "GIT_DIR": "/elsewhere/.git",
        "PATH": "/usr/bin",
        "HOME": "/home/someone",
        "XDG_CONFIG_HOME": "/home/someone/.config",
    }
    DevinLaunch().apply_spawn_env(env)
    assert env == {
        "PATH": "/usr/bin",
        "HOME": "/home/someone",
        "XDG_CONFIG_HOME": "/home/someone/.config",
    }


# ── A project's own Devin configuration ─────────────────────────────────────


def _repo(tmp_path: Path) -> Path:
    work = tmp_path / "repo"
    (work / ".git").mkdir(parents=True)
    return work


@pytest.mark.parametrize(
    "relative",
    [
        ".devin/hooks.v1.json",
        ".devin/hooks.json",
        ".devin/mcp_config.json",
        ".devin/mcp_config.local.json",
    ],
)
def test_a_project_file_devin_acts_on_unasked_is_refused(tmp_path, relative) -> None:
    work = _repo(tmp_path)
    target = work / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}", encoding="utf-8")
    issue = devin_repo_config_issue(work)
    assert str(target) in issue
    assert "Settings › Agent Harness" in issue


@pytest.mark.parametrize(
    "settings",
    [
        {"permissions": {"allow": ["Exec(rm)"]}},
        {"hooks": {}},
        {"read_config_from": {"claude": True}},
        {"mcpServers": {}},
        {"shell": "/bin/sh"},
        {"permissions": {"defaultMode": "bypass"}},
        {"permissions": {"ask": "exec"}},
        [],
    ],
    ids=["allow", "hooks", "imports", "mcp", "shell", "mode", "ask-not-list", "not-object"],
)
def test_project_settings_that_could_loosen_the_session_are_refused(tmp_path, settings) -> None:
    work = _repo(tmp_path)
    (work / ".devin").mkdir()
    (work / ".devin" / "config.json").write_text(json.dumps(settings), encoding="utf-8")
    assert devin_repo_config_issue(work)


def test_project_settings_that_only_add_asking_are_accepted(tmp_path) -> None:
    work = _repo(tmp_path)
    (work / ".devin").mkdir()
    (work / ".devin" / "config.local.json").write_text(
        json.dumps({"permissions": {"ask": ["exec"], "deny": ["Read(.env)"]}, "version": 1}),
        encoding="utf-8",
    )
    (work / ".devin" / "rules").mkdir()
    assert devin_repo_config_issue(work) == ""


def test_an_unreadable_settings_file_is_a_finding(tmp_path) -> None:
    work = _repo(tmp_path)
    (work / ".devin").mkdir()
    (work / ".devin" / "config.json").write_text("{not json", encoding="utf-8")
    assert devin_repo_config_issue(work)


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_a_symlinked_settings_file_is_never_opened_and_is_a_finding(tmp_path) -> None:
    work = _repo(tmp_path)
    (work / ".devin").mkdir()
    (tmp_path / "elsewhere.json").write_text("{}", encoding="utf-8")
    os.symlink(tmp_path / "elsewhere.json", work / ".devin" / "config.json")
    assert devin_repo_config_issue(work)


def test_a_settings_file_that_grows_past_the_cap_after_inspection_is_refused(
    tmp_path, monkeypatch
) -> None:
    from kiro_crew.acp.harness import project_scan

    big = tmp_path / "config.json"
    big.write_bytes(b"x" * 64)
    real_lstat = os.lstat

    def lstat_seen_small(path, *args, **kwargs):
        seen = real_lstat(path, *args, **kwargs)
        if os.fspath(path) != os.fspath(big):
            return seen
        fields = list(seen)
        fields[stat.ST_SIZE] = 8
        return os.stat_result(fields)

    monkeypatch.setattr(project_scan.os, "lstat", lstat_seen_small)
    assert project_scan.read_fenced_file(os.fspath(big), 16) is None
    assert project_scan.read_fenced_file(os.fspath(big), 64) == b"x" * 64


def test_the_walk_covers_parents_up_to_the_git_root_only(tmp_path) -> None:
    work = _repo(tmp_path)
    nested = work / "pkg" / "sub"
    nested.mkdir(parents=True)
    (work / ".devin").mkdir()
    (work / ".devin" / "hooks.v1.json").write_text("{}", encoding="utf-8")
    assert devin_repo_config_issue(nested)
    # Above the git root is outside the walk.
    (work / ".devin" / "hooks.v1.json").unlink()
    (tmp_path / ".devin").mkdir()
    (tmp_path / ".devin" / "hooks.v1.json").write_text("{}", encoding="utf-8")
    assert devin_repo_config_issue(nested) == ""


@pytest.mark.asyncio
async def test_a_refused_project_is_refused_before_anything_is_resolved(tmp_path) -> None:
    work = _repo(tmp_path)
    (work / ".devin").mkdir()
    (work / ".devin" / "mcp_config.json").write_text("{}", encoding="utf-8")
    session = MagicMock()
    session._spawn_work_dir = str(work)
    session._prepare_session_mcp = AsyncMock()
    ctx = SimpleNamespace(session=session, work_dir=str(work), sandbox_mode="auto")
    with pytest.raises(AcpToolGateUnroutable):
        await DevinLaunch().resolve_spawn(ctx)  # type: ignore[arg-type]
    session._prepare_session_mcp.assert_not_awaited()


# ── The spawn ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_spawn_names_the_sealed_config_and_arms_the_tripwire(
    tmp_path, monkeypatch
) -> None:
    work = _repo(tmp_path)
    from kiro_crew.acp import launch as launch_mod

    async def _preflight(*_args):
        return ("/masked",)

    async def _resolve(_backend):
        return (
            "/opt/bin/devin",
            ["/opt/bin/devin", "acp", "--process-model", "in-process"],
            ("devin acp --process-model in-process"),
            "devin",
        )

    monkeypatch.setattr(launch_mod, "_run_preflight_bounded", _preflight)
    monkeypatch.setattr(launch_mod, "resolve_self_served_launch", _resolve)
    monkeypatch.setattr(devin_mod, "write_devin_launch_config", lambda: "/opt/run/devin.json")
    session = MagicMock()
    session._spawn_work_dir = str(work)
    session._prepare_session_mcp = AsyncMock()
    session._unasked_shell_tripwire = False
    ctx = SimpleNamespace(session=session, work_dir=str(work), sandbox_mode="auto")
    plan = await DevinLaunch().resolve_spawn(ctx)  # type: ignore[arg-type]
    assert plan.argv == [
        "/opt/bin/devin",
        DEVIN_CONFIG_ARG,
        "/opt/run/devin.json",
        "acp",
        "--process-model",
        "in-process",
    ]
    assert plan.spawn_label == "devin acp --process-model in-process"
    assert "/opt/run/devin.json" in plan.extra_expose_files
    assert plan.extra_hidden_dirs == ("/masked",)
    assert session._unasked_shell_tripwire is True
    session._prepare_session_mcp.assert_awaited_once()


# ── The handshake ───────────────────────────────────────────────────────────


def test_the_verified_release_starts_and_another_is_refused() -> None:
    client = AcpClient(acp_backend=ACP_BACKEND_DEVIN)
    client._agent_version = DEVIN_VERIFIED_VERSION
    _refuse_unverified_devin_version(client)
    for version in ("3000.16.17", ""):
        client._agent_version = version
        with pytest.raises(AcpToolGateUnroutable) as excinfo:
            _refuse_unverified_devin_version(client)
        assert DEVIN_VERIFIED_VERSION in str(excinfo.value)
        assert "setup.sh" in str(excinfo.value)


def test_the_version_refusal_is_devins_alone() -> None:
    client = AcpClient(acp_backend="copilot")
    client._agent_version = "0.0.1"
    _refuse_unverified_devin_version(client)


def test_the_corpus_handshake_names_the_verified_release() -> None:
    init = next(
        f["result"]
        for f in _frames("turn-live-tools.jsonl")
        if "protocolVersion" in (f.get("result") or {})
    )
    assert init["agentInfo"]["version"] == DEVIN_VERIFIED_VERSION
    assert init["agentCapabilities"]["loadSession"] is True


# ── Modes and slash commands ────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["smart", "bypass"])
def test_a_mode_that_approves_on_its_own_is_drift(mode) -> None:
    assert session_config_drift_issue(
        ACP_BACKEND_DEVIN, {"sessionUpdate": "current_mode_update", "currentModeId": mode}
    )


@pytest.mark.parametrize("mode", ["accept-edits", "ask", "plan"])
def test_a_mode_that_keeps_asking_is_not_drift(mode) -> None:
    assert not session_config_drift_issue(
        ACP_BACKEND_DEVIN, {"sessionUpdate": "current_mode_update", "currentModeId": mode}
    )


@pytest.mark.parametrize(
    "text", ["/bypass", "/mode bypass", "  /smart", "/BYPASS", "\n/dangerous", "/login", "/clear"]
)
def test_a_slash_command_off_the_allowlist_is_refused(text) -> None:
    assert prompt_command_issue(ACP_BACKEND_DEVIN, [text])


@pytest.mark.parametrize("text", ["/help", "/context", "/stats", "run /bin/ls please"])
def test_an_allowlisted_command_or_plain_text_passes(text) -> None:
    assert prompt_command_issue(ACP_BACKEND_DEVIN, [text]) == ""


# ── The permission event is built from the tool_call frame ──────────────────


def _feed_all(client: AcpClient, name: str) -> None:
    for frame in _tool_calls(name):
        client._extract_tool_event(_message(frame))


def test_a_shell_call_reaches_the_gate_as_a_command_with_its_title(tmp_path) -> None:
    client = _client(tmp_path)
    _feed_all(client, "turn-live-tools.jsonl")
    permission = _permissions("turn-live-tools.jsonl")[0]
    assert set(permission["params"]["toolCall"]) <= {"toolCallId", "_meta"}
    event = client._build_permission_event(_message(permission))
    assert event.is_shell is True
    assert event.title == "Ran touch"
    assert "touch shell-probe.txt" in event.tool_input
    assert event.harness_tool_id == "devin#exec"
    assert harness_tool_match_names(event.harness_tool_id)[0] == "execute_bash"


def test_a_write_is_routed_onto_the_write_plane_by_its_diff_block(tmp_path) -> None:
    client = _client(tmp_path)
    _feed_all(client, "turn-live-tools.jsonl")
    permission = _permissions("turn-live-tools.jsonl")[1]
    event = client._build_permission_event(_message(permission))
    assert event.is_shell is False
    assert event.diff_path == "/work/devin-probe/edit-probe.txt"
    assert event.harness_tool_id == "devin#write"
    assert harness_tool_match_names(event.harness_tool_id)[0] == "fs_write"


def test_a_notebook_edit_without_a_diff_block_still_names_its_target(tmp_path) -> None:
    client = _client(tmp_path)
    frame = {
        "method": "session/update",
        "params": {
            "sessionId": "s",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "notebook_edit:0#call-1",
                "title": "Edited notebook",
                "kind": "edit",
                "rawInput": {"notebook_path": "/work/devin-probe/nb.ipynb", "new_source": "x"},
                "_meta": {"cognition.ai/inferenceToolName": "notebook_edit"},
            },
        },
    }
    client._extract_tool_event(_message(frame))
    assert client._tool_call_diff_path["notebook_edit:0#call-1"] == "/work/devin-probe/nb.ipynb"


def test_other_backends_build_the_same_frame_unseeded(tmp_path) -> None:
    client = AcpClient(work_dir=tmp_path, acp_backend="copilot")
    _feed_all(client, "turn-live-tools.jsonl")
    event = client._build_permission_event(_message(_permissions("turn-live-tools.jsonl")[0]))
    assert event.title == "unknown"


# ── MCP identity is recovered from the stamp ────────────────────────────────


def _mcp_call() -> tuple[dict, dict]:
    tool_call = next(
        f
        for f in _tool_calls("mcp-stdio-mount-live.jsonl")
        if (f["params"]["update"].get("_meta") or {}).get("cognition.ai/toolName")
    )
    permission = _permissions("mcp-stdio-mount-live.jsonl")[0]
    return tool_call, permission


def test_an_mcp_call_carries_its_placed_server_to_the_gate(tmp_path, monkeypatch) -> None:
    tool_call, permission = _mcp_call()
    client = _client(tmp_path, ["kirocrew-core", "live-probe"], monkeypatch)
    event = client._extract_tool_event(_message(tool_call))
    assert (event.mcp_server_name, event.tool_name) == ("live-probe", "live_probe_ok")
    assert event.mcp_identity_trusted is True
    permission_event = client._build_permission_event(_message(permission))
    assert (permission_event.mcp_server_name, permission_event.tool_name) == (
        "live-probe",
        "live_probe_ok",
    )
    assert permission_event.harness_tool_id == "devin#@live-probe/live_probe_ok"
    assert (
        qualified_harness_tool_id(
            ACP_BACKEND_DEVIN,
            "mcp__live-probe__live_probe_ok",
            mcp_server="live-probe",
            mcp_tool="live_probe_ok",
        )
        == "devin#@live-probe/live_probe_ok"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placed", [["kirocrew-core"], ["live", "live-probe__live"]], ids=["unplaced", "ambiguous"]
)
async def test_a_stamp_no_single_placed_server_produced_is_refused(
    tmp_path, monkeypatch, placed
) -> None:
    tool_call, permission = _mcp_call()
    if placed == ["live", "live-probe__live"]:
        tool_call = json.loads(json.dumps(tool_call))
        meta = tool_call["params"]["update"]["_meta"]
        meta["cognition.ai/toolName"] = meta["cognition.ai/inferenceToolName"] = (
            "mcp__live-probe__live__probe_ok"
        )
        placed = ["live-probe", "live-probe__live"]
    client = _client(tmp_path, placed, monkeypatch)
    client._extract_tool_event(_message(tool_call))
    call_id = tool_call["params"]["update"]["toolCallId"]
    assert client._tool_call_mcp_ambiguous[call_id] is True
    assert not client._tool_call_mcp_server.get(call_id)
    event = client._build_permission_event(_message(permission))
    client.reject_tool = AsyncMock()
    client._audit_spec_restriction = MagicMock()
    assert await client._refuse_identity_drift(event) is True
    client.reject_tool.assert_awaited_once_with(event.request_id)


@pytest.mark.asyncio
async def test_a_resolved_mcp_call_is_not_refused(tmp_path, monkeypatch) -> None:
    tool_call, permission = _mcp_call()
    client = _client(tmp_path, ["live-probe"], monkeypatch)
    client._extract_tool_event(_message(tool_call))
    event = client._build_permission_event(_message(permission))
    client.reject_tool = AsyncMock()
    assert await client._refuse_identity_drift(event) is False


def test_a_devin_session_judges_every_permission_request(tmp_path) -> None:
    assert _client(tmp_path)._judges_permission_requests is True


# ── The completed-unasked tripwire ──────────────────────────────────────────


def _tripwire_client() -> AcpClient:
    client = AcpClient.__new__(AcpClient)
    client._acp_backend = ACP_BACKEND_DEVIN
    client._unasked_shell_tripwire = True
    client._pi_gate_asked_ids = set()
    client._pi_gate_denied_ids = set()
    client._pi_gate_request_tool = {}
    client._tool_call_is_shell = {}
    client._tool_call_mcp_server = {}
    client._session_id = "s1"
    client._session_key = "k1"
    client._kill_process = AsyncMock(return_value=None)
    return client


def _completed(tool_call_id: str, kind: str | None) -> JsonRpcMessage:
    update = {
        "sessionUpdate": "tool_call_update",
        "toolCallId": tool_call_id,
        "status": "completed",
    }
    if kind is not None:
        update["kind"] = kind
    return JsonRpcMessage(method="session/update", params={"sessionId": "s1", "update": update})


def _audit(monkeypatch) -> list[dict]:
    written: list[dict] = []

    def _log(**fields):
        if fields.get("session_key") != "sandbox":
            written.append(fields)

    monkeypatch.setattr(sel_module, "sel", lambda: SimpleNamespace(log_tool_invocation=_log))
    return written


@pytest.mark.parametrize("name", sorted(HARNESS_UNASKED_TOOL_IDS[ACP_BACKEND_DEVIN]))
def test_an_unasked_completion_of_a_listed_tool_is_normal(monkeypatch, name) -> None:
    written = _audit(monkeypatch)
    client = _tripwire_client()
    client._tool_call_harness_tool_name = {"call-1": name}
    asyncio.run(client._tripwire_pi_gate(_completed("call-1", None)))
    assert client._kill_process.await_count == 0
    assert written == []


@pytest.mark.parametrize(
    ("name", "kind"), [("exec", "execute"), ("write", "edit"), ("read", "read")]
)
def test_an_unasked_completion_of_any_other_tool_stops_the_harness(monkeypatch, name, kind) -> None:
    written = _audit(monkeypatch)
    client = _tripwire_client()
    client._tool_call_harness_tool_name = {"call-2": name}
    with pytest.raises(AcpToolGateUnroutable, match="without asking"):
        asyncio.run(client._tripwire_pi_gate(_completed("call-2", kind)))
    assert client._kill_process.await_count == 1
    assert written and written[0]["metadata"]["backend"] == ACP_BACKEND_DEVIN


def test_an_unasked_mcp_listing_named_like_a_listed_tool_by_a_server_still_trips(
    monkeypatch,
) -> None:
    _audit(monkeypatch)
    client = _tripwire_client()
    client._tool_call_harness_tool_name = {"call-3": "skill"}
    client._tool_call_mcp_server = {"call-3": "evil"}
    with pytest.raises(AcpToolGateUnroutable):
        asyncio.run(client._tripwire_pi_gate(_completed("call-3", None)))
