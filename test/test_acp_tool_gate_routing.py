"""``acp.tool_gate`` routes verdicts by descriptor and refuses what it enforces.

Verdicts are read-only probes; only ``enforce`` seeds settings. An unenforced
harness reports honestly but never refuses, and every enforced non-ROUTED
verdict fails closed with a message naming what would go unconsulted.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kiro_crew.acp import backends as acp_backends
from kiro_crew.acp import claude as claude_backend
from kiro_crew.acp import opencode as opencode_backend
from kiro_crew.acp import tool_gate as gate
from kiro_crew.acp.codex import Verdict
from kiro_crew.acp.types import (
    ACP_BACKEND_CLAUDE,
    ACP_BACKEND_CODEX,
    ACP_BACKEND_DEEPSEEK,
    ACP_BACKEND_GOOSE,
    ACP_BACKEND_KAS,
    ACP_BACKEND_KIRO,
    ACP_BACKEND_OPENCODE,
    ACP_BACKEND_PI,
)

REGISTRY_ID = "some-registry-adapter"
REGISTRY = {
    REGISTRY_ID: SimpleNamespace(id=REGISTRY_ID, name="Some Adapter", install_command="npm i x")
}


def _write_claude_mode(work_dir: Path, mode: object) -> None:
    path = claude_backend.local_settings_path(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"permissions": {"defaultMode": mode}}), encoding="utf-8")


def _write_opencode_permission(work_dir: Path, permission: object) -> None:
    path = opencode_backend.project_config_path(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"permission": permission}), encoding="utf-8")


# -- routing_verdict by routing mechanism -----------------------------------


@pytest.mark.parametrize("backend", [ACP_BACKEND_KIRO, ACP_BACKEND_KAS])
def test_an_agent_spec_backend_is_routed_by_construction(backend: str, tmp_path: Path) -> None:
    verdict, reason = gate.routing_verdict(backend, tmp_path)
    assert verdict is Verdict.ROUTED
    assert "names an agent" in reason


def test_a_session_config_backend_is_routed_and_names_the_option_it_enforces(
    tmp_path: Path,
) -> None:
    descriptor = acp_backends.descriptor_for(ACP_BACKEND_CODEX)
    verdict, reason = gate.routing_verdict(ACP_BACKEND_CODEX, tmp_path)
    assert verdict is Verdict.ROUTED
    assert f"{descriptor.permission_config_id}={descriptor.permission_config_value}" in reason


def test_goose_is_routed_and_the_reason_says_it_seeds_approve_mode(tmp_path: Path) -> None:
    verdict, reason = gate.routing_verdict(ACP_BACKEND_GOOSE, tmp_path)
    assert verdict is Verdict.ROUTED
    assert "GOOSE_MODE=approve" in reason


def test_pi_is_routed_by_per_tool_permission_requests(tmp_path: Path) -> None:
    verdict, reason = gate.routing_verdict(ACP_BACKEND_PI, tmp_path)
    assert verdict is Verdict.ROUTED
    assert "session/request_permission" in reason


def test_an_unverified_backend_is_indeterminate_never_routed(tmp_path: Path) -> None:
    verdict, reason = gate.routing_verdict(ACP_BACKEND_DEEPSEEK, tmp_path)
    assert verdict is Verdict.INDETERMINATE
    assert "has not established" in reason


def test_a_registry_adapter_resolves_indeterminate_through_the_injected_registry(
    tmp_path: Path,
) -> None:
    verdict, _reason = gate.routing_verdict(
        REGISTRY_ID, tmp_path, registry_adapters=REGISTRY  # type: ignore[arg-type]
    )
    assert verdict is Verdict.INDETERMINATE


def test_an_unknown_backend_is_an_error_not_a_default(tmp_path: Path) -> None:
    with pytest.raises(acp_backends.UnknownAcpBackend):
        gate.routing_verdict("no-such-backend", tmp_path, registry_adapters={})


def test_a_future_routing_value_fails_closed_as_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = SimpleNamespace(routing=SimpleNamespace(value="telepathy"), label="Fake")
    monkeypatch.setattr(gate.acp_backends, "descriptor_for", lambda *_a, **_k: fake)
    verdict, reason = gate.routing_verdict("fake", tmp_path)
    assert verdict is Verdict.INDETERMINATE
    assert "'telepathy'" in reason


def test_a_seeded_settings_backend_without_an_adapter_module_is_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "_seeded_settings_module", lambda _backend: None)
    verdict, reason = gate.routing_verdict(ACP_BACKEND_CLAUDE, tmp_path)
    assert verdict is Verdict.INDETERMINATE
    assert "no settings seed" in reason


# -- seeded settings --------------------------------------------------------


def test_seeded_settings_dispatch_is_positive_on_claude_and_opencode_only() -> None:
    assert gate._seeded_settings_module(ACP_BACKEND_CLAUDE) is claude_backend
    assert gate._seeded_settings_module(ACP_BACKEND_OPENCODE) is opencode_backend
    for backend in (ACP_BACKEND_KIRO, ACP_BACKEND_CODEX, ACP_BACKEND_DEEPSEEK):
        assert gate._seeded_settings_module(backend) is None


@pytest.mark.parametrize("backend", [ACP_BACKEND_CLAUDE, ACP_BACKEND_OPENCODE])
def test_the_read_only_probe_is_indeterminate_and_writes_nothing_without_settings(
    backend: str, tmp_path: Path
) -> None:
    verdict, _reason = gate.routing_verdict(backend, tmp_path)
    assert verdict is Verdict.INDETERMINATE
    assert gate.resolve_verdict(backend, tmp_path)[0] is Verdict.INDETERMINATE
    assert list(tmp_path.iterdir()) == []


def test_claude_default_mode_is_routed_and_a_bypass_mode_is_bypassed(tmp_path: Path) -> None:
    _write_claude_mode(tmp_path, "default")
    assert gate.routing_verdict(ACP_BACKEND_CLAUDE, tmp_path)[0] is Verdict.ROUTED
    _write_claude_mode(tmp_path, "bypassPermissions")
    assert gate.routing_verdict(ACP_BACKEND_CLAUDE, tmp_path)[0] is Verdict.BYPASSED
    _write_claude_mode(tmp_path, "somethingNew")
    assert gate.routing_verdict(ACP_BACKEND_CLAUDE, tmp_path)[0] is Verdict.INDETERMINATE


def test_opencode_ask_is_routed_and_allow_is_bypassed(tmp_path: Path) -> None:
    _write_opencode_permission(tmp_path, "ask")
    assert gate.routing_verdict(ACP_BACKEND_OPENCODE, tmp_path)[0] is Verdict.ROUTED
    _write_opencode_permission(tmp_path, "allow")
    assert gate.routing_verdict(ACP_BACKEND_OPENCODE, tmp_path)[0] is Verdict.BYPASSED


def test_seeding_writes_only_for_seeded_backends_whose_client_does_not_seed(
    tmp_path: Path,
) -> None:
    gate._seed_routed_settings(ACP_BACKEND_CODEX, tmp_path)
    gate._seed_routed_settings(ACP_BACKEND_KIRO, tmp_path)
    assert list(tmp_path.iterdir()) == []
    gate._seed_routed_settings(ACP_BACKEND_CLAUDE, tmp_path)
    assert list(tmp_path.iterdir()) == []
    gate._seed_routed_settings(ACP_BACKEND_OPENCODE, tmp_path)
    assert opencode_backend.project_config_path(tmp_path).is_file()


# -- remediation ------------------------------------------------------------


def test_remediation_for_seeded_backends_names_what_the_operator_can_change(
    tmp_path: Path,
) -> None:
    # Claude's seed is per session and the client's own, so the remedy is the pin.
    assert "KIROCREW_CC_PIN_INHERITED_MODE=1" in gate.remediation_for(ACP_BACKEND_CLAUDE, tmp_path)
    assert str(opencode_backend.project_config_path(tmp_path)) in gate.remediation_for(
        ACP_BACKEND_OPENCODE, tmp_path
    )


def test_remediation_for_a_seeded_backend_without_a_module_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "_seeded_settings_module", lambda _backend: None)
    assert gate.remediation_for(ACP_BACKEND_CLAUDE, tmp_path) == ""


def test_remediation_for_session_config_names_the_required_option(tmp_path: Path) -> None:
    text = gate.remediation_for(ACP_BACKEND_CODEX, tmp_path)
    assert "'mode'" in text and "'read-only'" in text


def test_remediation_for_an_unverified_backend_admits_there_is_no_setting_to_change(
    tmp_path: Path,
) -> None:
    text = gate.remediation_for(ACP_BACKEND_DEEPSEEK, tmp_path)
    assert "has not been verified" in text


@pytest.mark.parametrize("backend", [ACP_BACKEND_KIRO, ACP_BACKEND_GOOSE, ACP_BACKEND_PI])
def test_remediation_is_empty_where_the_operator_has_nothing_to_change(
    backend: str, tmp_path: Path
) -> None:
    assert gate.remediation_for(backend, tmp_path) == ""


# -- enforce ----------------------------------------------------------------


@pytest.mark.parametrize(
    "backend",
    [ACP_BACKEND_KIRO, ACP_BACKEND_KAS, ACP_BACKEND_CODEX, ACP_BACKEND_GOOSE, ACP_BACKEND_PI],
)
def test_enforce_admits_a_routed_backend(backend: str, tmp_path: Path) -> None:
    gate.enforce(backend, tmp_path)


def test_enforce_seeds_opencode_so_a_fresh_workspace_is_admitted(tmp_path: Path) -> None:
    gate.enforce(ACP_BACKEND_OPENCODE, tmp_path)
    assert opencode_backend.configured_permission(tmp_path) == "ask"


def test_enforce_refuses_an_enforced_backend_whose_configured_mode_bypasses_the_gate(
    tmp_path: Path,
) -> None:
    _write_opencode_permission(tmp_path, "allow")
    with pytest.raises(gate.ToolGateUnroutable) as raised:
        gate.enforce(ACP_BACKEND_OPENCODE, tmp_path)
    message = str(raised.value)
    assert "permission=allow" in message
    assert "governance ceiling" in message
    assert str(opencode_backend.project_config_path(tmp_path)) in message
    # the operator's explicit choice is not rewritten to make the refusal go away
    assert opencode_backend.configured_permission(tmp_path) == "allow"


def test_enforce_refuses_an_unverified_enforced_backend_with_its_remedy(tmp_path: Path) -> None:
    with pytest.raises(gate.ToolGateUnroutable) as raised:
        gate.enforce(ACP_BACKEND_DEEPSEEK, tmp_path)
    assert "has not established" in str(raised.value)
    assert "has not been verified" in str(raised.value)


def test_enforce_reports_but_does_not_refuse_an_unenforced_harness_that_bypasses(
    tmp_path: Path,
) -> None:
    _write_claude_mode(tmp_path, "bypassPermissions")
    assert gate.routing_verdict(ACP_BACKEND_CLAUDE, tmp_path)[0] is Verdict.BYPASSED
    gate.enforce(ACP_BACKEND_CLAUDE, tmp_path)


def test_the_unroutable_error_is_not_an_acp_error_so_it_cannot_be_retried_as_one() -> None:
    from kiro_crew.acp.client import AcpError

    assert not issubclass(gate.ToolGateUnroutable, AcpError)


# -- enforce_runtime_routing ------------------------------------------------


def test_a_runtime_routing_fact_refuses_an_enforced_backend_by_default() -> None:
    with pytest.raises(gate.ToolGateUnroutable) as raised:
        gate.enforce_runtime_routing(ACP_BACKEND_CODEX, "mode was not applied")
    message = str(raised.value)
    assert "OpenAI Codex" in message
    assert "(mode was not applied)" in message
    assert message.endswith("would not be consulted for them.")


def test_a_runtime_routing_refusal_appends_the_remedy() -> None:
    with pytest.raises(gate.ToolGateUnroutable, match="Do this next$"):
        gate.enforce_runtime_routing(ACP_BACKEND_CODEX, "why", remedy="Do this next")


def test_a_runtime_routing_fact_for_an_unenforced_backend_is_ignored() -> None:
    gate.enforce_runtime_routing(ACP_BACKEND_KIRO, "whatever")
    gate.enforce_runtime_routing(ACP_BACKEND_CLAUDE, "whatever", verdict=Verdict.BYPASSED)


# -- session_config_issue ---------------------------------------------------


def _options(value: str = "read-only", option_id: str = "mode") -> list[dict]:
    return [
        {"id": "model", "options": [{"value": "x"}]},
        {"id": option_id, "options": [{"value": "agent"}, {"value": value}]},
    ]


def test_a_backend_without_session_config_routing_has_no_config_issue() -> None:
    assert gate.session_config_issue(ACP_BACKEND_KIRO, None) == ""


def test_the_advertised_required_value_clears_the_config_issue() -> None:
    assert gate.session_config_issue(ACP_BACKEND_CODEX, _options()) == ""


def test_missing_config_options_are_an_issue_not_lazy_advertising() -> None:
    assert "did not advertise configOptions" in gate.session_config_issue(ACP_BACKEND_CODEX, None)
    assert "did not advertise configOptions" in gate.session_config_issue(
        ACP_BACKEND_CODEX, {"mode": 1}
    )


def test_a_missing_option_id_is_an_issue_and_non_dict_entries_are_skipped() -> None:
    options = ["junk", 3, *_options(option_id="other")]
    assert "did not advertise config option 'mode'" in gate.session_config_issue(
        ACP_BACKEND_CODEX, options
    )


def test_an_option_without_a_value_list_is_an_issue() -> None:
    issue = gate.session_config_issue(ACP_BACKEND_CODEX, [{"id": "mode", "options": "nope"}])
    assert "has no values" in issue


def test_an_option_that_lacks_the_required_value_names_it() -> None:
    issue = gate.session_config_issue(ACP_BACKEND_CODEX, _options(value="full-access"))
    assert "does not advertise required value 'read-only'" in issue


def test_non_string_and_non_dict_values_do_not_satisfy_the_required_value() -> None:
    options = [{"id": "mode", "options": ["read-only", {"value": 5}, {"value": None}]}]
    assert "does not advertise required value" in gate.session_config_issue(
        ACP_BACKEND_CODEX, options
    )


def test_a_session_config_descriptor_missing_its_option_is_an_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = SimpleNamespace(
        routing=acp_backends.Routing.SESSION_CONFIG,
        permission_config_id="",
        permission_config_value="",
    )
    monkeypatch.setattr(gate.acp_backends, "descriptor_for", lambda *_a, **_k: fake)
    assert "no session permission configuration" in gate.session_config_issue("fake", [])
