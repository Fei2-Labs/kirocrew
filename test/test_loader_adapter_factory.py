"""Registry-selected adapter provider factory."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from kiro_crew.config.loader_adapter_factory import create_adapter_provider_factory

DEFAULT_MODEL = "auto"
ADVERTISED = frozenset({"advertised-backend"})


class RecordingLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str, *args: object) -> None:
        self.warnings.append(message % args)


class FakeConfig:
    def __init__(self, *, model: str = DEFAULT_MODEL, stub_servers: Any = (), **gateway: Any):
        self.agent = SimpleNamespace(
            model=model,
            sandbox="strict",
            tool_search=True,
            tool_search_min_pct=11,
            tool_search_min_tokens=222,
        )
        self.mcp_gateway = SimpleNamespace(
            stub_servers=stub_servers,
            overlay_dir=gateway.get("overlay_dir", ""),
            socket_path=gateway.get("socket_path", ""),
        )
        self.effective_calls: list[tuple] = []
        self.effort = "high"

    def _resolve_agent_model(self) -> str:
        return "resolved-model"

    def acp_effective_model(self, agent, override, *, global_model, namespace) -> str:
        self.effective_calls.append((agent, override, global_model, namespace))
        return override or global_model

    def resolve_session_effort(self, agent, crew_agent) -> str:
        return self.effort


def _build(config: FakeConfig, **overrides: Any):
    built: list[dict[str, Any]] = []

    def provider_builder(**kwargs: Any) -> dict[str, Any]:
        built.append(kwargs)
        return kwargs

    args: dict[str, Any] = dict(
        factory_backend="pi",
        provider_builder=provider_builder,
        registry_model_ids=False,
        tool_search_supported=True,
        default_model=DEFAULT_MODEL,
        session_work_dir=lambda key: Path("/work") / str(key),
        capabilities_for=lambda backend: SimpleNamespace(model_id_namespace=f"ns-{backend}"),
        default_overlay_dir=lambda: "/default/overlay",
        default_socket_path=lambda: "/default/socket",
        is_valid_effort=lambda e: e in {"low", "high"},
        logger=RecordingLogger(),
        model_supports_effort=lambda m: m == "capable",
        resolve_cc_permission_mode=lambda mode, backend: f"{backend}:{mode}",
        resolve_crew_identity=lambda cfg, agent, crew: crew or agent or "crew-default",
        acp_backends_effort_from_advertised_option=ADVERTISED,
    )
    args.update(overrides)
    return create_adapter_provider_factory(config, **args), built


def test_session_is_built_with_backend_config_and_work_dir() -> None:
    config = FakeConfig(model="capable")
    factory, built = _build(config)

    provider = factory(session_key="s1", agent="a1", channel_id="c1", extra_env={"K": "V"})

    assert provider is built[0]
    assert provider["work_dir"] == Path("/work/s1")
    assert provider["acp_backend"] == "pi"
    assert provider["sandbox_mode"] == "strict"
    assert provider["agent"] == "a1"
    assert provider["crew_agent"] == "a1"
    assert provider["channel_id"] == "c1"
    assert provider["extra_env"] == {"K": "V"}
    assert provider["tool_search"] is True
    assert (provider["tool_search_min_pct"], provider["tool_search_min_tokens"]) == (11, 222)
    assert provider["permission_mode"] == "pi:None"
    assert config.effective_calls == [("a1", None, "capable", "ns-pi")]


def test_explicit_cwd_wins_over_session_work_dir(tmp_path: Path) -> None:
    factory, _ = _build(FakeConfig())

    provider = factory(session_key="s1", cwd=str(tmp_path))

    assert provider["work_dir"] == tmp_path


def test_tool_search_is_unset_when_backend_does_not_support_it() -> None:
    factory, _ = _build(FakeConfig(), tool_search_supported=False)

    assert factory()["tool_search"] is None


def test_registry_model_ids_resolve_only_the_default_model() -> None:
    default_cfg = FakeConfig(model=DEFAULT_MODEL)
    pinned_cfg = FakeConfig(model="my-model")
    default_factory, _ = _build(default_cfg, registry_model_ids=True)
    pinned_factory, _ = _build(pinned_cfg, registry_model_ids=True)

    assert default_factory()["model"] == "resolved-model"
    assert pinned_factory()["model"] == "my-model"


def test_not_inheriting_config_model_drops_agent_and_global_pin() -> None:
    config = FakeConfig(model="capable")
    factory, _ = _build(config)

    provider = factory(agent="a1", inherit_config_model=False, model_override="explicit")

    assert config.effective_calls == [(None, "explicit", "", "ns-pi")]
    assert provider["model"] == "explicit"


def test_gateway_paths_default_when_stubs_exist() -> None:
    factory, _ = _build(FakeConfig(stub_servers=["srv"]))

    provider = factory()

    assert provider["mcp_gateway_overlay"] == "/default/overlay"
    assert provider["mcp_gateway_socket"] == "/default/socket"


def test_gateway_configured_paths_win_over_defaults() -> None:
    config = FakeConfig(stub_servers=["srv"], overlay_dir="/o", socket_path="/s")
    factory, _ = _build(config)

    provider = factory()

    assert provider["mcp_gateway_overlay"] == "/o"
    assert provider["mcp_gateway_socket"] == "/s"


def test_gateway_is_absent_without_stub_servers() -> None:
    factory, _ = _build(FakeConfig(stub_servers=[]))

    provider = factory()

    assert provider["mcp_gateway_overlay"] is None
    assert provider["mcp_gateway_socket"] is None


def test_capable_model_carries_effort_forward() -> None:
    config = FakeConfig(model="capable")
    factory, _ = _build(config)

    assert factory()["effort_per_model"] == {"capable": "high"}


def test_explicit_effort_override_beats_resolved_effort() -> None:
    factory, _ = _build(FakeConfig(model="capable"))

    assert factory(reasoning_effort_override="low")["effort_per_model"] == {"capable": "low"}


def test_advertised_effort_backend_keeps_effort_for_any_valid_model() -> None:
    factory, _ = _build(FakeConfig(model="other"), factory_backend="advertised-backend")

    assert factory()["effort_per_model"] == {"other": "high"}


def test_no_effort_is_recorded_without_a_level() -> None:
    config = FakeConfig(model="capable")
    config.effort = ""
    factory, _ = _build(config)

    assert factory()["effort_per_model"] == {}


def test_dropped_config_effort_warns_once_per_model_and_level() -> None:
    log = RecordingLogger()
    factory, _ = _build(FakeConfig(model="incapable"), logger=log)

    first = factory(session_key="s1")
    factory(session_key="s2")

    assert first["effort_per_model"] == {}
    assert len(log.warnings) == 1
    assert "'high'" in log.warnings[0]
    assert "incapable" in log.warnings[0]


def test_dropped_explicit_effort_warns_every_time() -> None:
    log = RecordingLogger()
    factory, _ = _build(FakeConfig(model="incapable"), logger=log)

    factory(reasoning_effort_override="low")
    factory(reasoning_effort_override="low")

    assert len(log.warnings) == 2
    assert "session ?" in log.warnings[0]


def test_empty_model_effort_drop_is_reported_as_auto() -> None:
    log = RecordingLogger()
    factory, _ = _build(FakeConfig(model=""), logger=log)

    factory(session_key="s9")

    assert any("model 'auto'" in m and "session s9" in m for m in log.warnings)


def test_invalid_effort_level_is_silently_ignored() -> None:
    log = RecordingLogger()
    config = FakeConfig(model="capable")
    config.effort = "bogus"
    factory, _ = _build(config, logger=log)

    provider = factory()

    assert provider["effort_per_model"] == {}
    assert log.warnings == []


def test_unknown_keyword_arguments_are_swallowed_and_permission_mode_is_resolved() -> None:
    factory, _ = _build(FakeConfig())

    provider = factory(permission_mode="plan", shared_scratch=Path("/scratch"), junk=1)

    assert provider["permission_mode"] == "pi:plan"
    assert provider["shared_scratch"] == Path("/scratch")
    assert "junk" not in provider
