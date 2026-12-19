# SPDX-License-Identifier: Apache-2.0
"""A front-desk Bot does not do the work itself (``bot_desk_tools``).

``rfc-bot-delegates-to-specialist-bots.md`` section 5.5. A Bot whose owner listed Bots
it hands tasks to runs its own chat without the shell and the file writers, on the
harnesses that hold a per-session exclude (``ACP_BACKENDS_BOT_DESK_TOOL_LIMITS``);
on any other the owner's list is refused.
"""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from kiro_crew import bot_desk_tools
from kiro_crew.agent_sdk.backends import (
    ACP_BACKEND_CLAUDE,
    ACP_BACKEND_KAS,
    ACP_BACKENDS_BOT_DESK_TOOL_LIMITS,
    ACP_BACKENDS_MATE_WORKER_KIT,
)
from kiro_crew.config.loader import KiroCrewAgentConfig, KiroCrewConfig
from kiro_crew.mate_worker import MATE_CONDUCTOR_AGENT, MATE_CONDUCTOR_EXCLUDED_TOOLS

_BASE = {"name": MATE_CONDUCTOR_AGENT, "excludedTools": list(MATE_CONDUCTOR_EXCLUDED_TOOLS)}


@pytest.fixture(autouse=True)
def _owner_caller(_floor_monkeypatch):
    _floor_monkeypatch.setattr(
        "kiro_crew.dashboard.handlers.source_providers.is_owner_dashboard_request",
        lambda request: True,
    )


@pytest.fixture()
def bots():
    cfg = KiroCrewConfig.load()
    for name in ("desk", "design"):
        cfg.agents[name] = KiroCrewAgentConfig(
            kiro_agent="kirocrew", workspace="default", memory_store="default"
        )
    cfg.save()


def _session_of(monkeypatch, name: str | None):
    monkeypatch.setattr(
        "kiro_crew.members.member_identity_for_session",
        lambda key: {"slug": name, "name": name} if name else None,
    )


def test_the_desk_harnesses_are_the_ones_that_hold_a_per_session_exclude():
    assert ACP_BACKENDS_BOT_DESK_TOOL_LIMITS == frozenset({ACP_BACKEND_KAS, ACP_BACKEND_CLAUDE})
    # A desk's chat is a Bot chat: only a harness that carries its per-session spec.
    assert ACP_BACKENDS_BOT_DESK_TOOL_LIMITS <= ACP_BACKENDS_MATE_WORKER_KIT


class TestDeskSessionSpec:
    @pytest.mark.usefixtures("bots")
    def test_a_desk_chat_goes_without_the_shell_and_file_writers(self, monkeypatch):
        cfg = KiroCrewConfig.load()
        cfg.agents["desk"].delegates_to = ["design"]
        cfg.save()
        _session_of(monkeypatch, "desk")
        out = bot_desk_tools.desk_session_spec(dict(_BASE), "member-desk.k")
        assert out["excludedTools"] == [*MATE_CONDUCTOR_EXCLUDED_TOOLS, "execute_bash", "fs_write"]
        assert bot_desk_tools.desk_withholds(out)
        # The shared spec is never written: the input is untouched.
        assert _BASE["excludedTools"] == list(MATE_CONDUCTOR_EXCLUDED_TOOLS)

    @pytest.mark.usefixtures("bots")
    def test_a_bot_with_no_list_keeps_its_tools(self, monkeypatch):
        _session_of(monkeypatch, "desk")
        spec = dict(_BASE)
        assert bot_desk_tools.desk_session_spec(spec, "member-desk.k") is spec
        assert not bot_desk_tools.desk_withholds(spec)

    def test_a_chat_that_is_no_bot_keeps_its_tools(self, monkeypatch):
        _session_of(monkeypatch, None)
        spec = dict(_BASE)
        assert bot_desk_tools.desk_session_spec(spec, "chat-1") is spec

    def test_an_unreadable_config_keeps_the_spec(self, monkeypatch):
        _session_of(monkeypatch, "desk")

        def _broken():
            raise OSError("unreadable")

        monkeypatch.setattr("kiro_crew.config.loader.KiroCrewConfig.load", _broken)
        spec = dict(_BASE)
        assert bot_desk_tools.desk_session_spec(spec, "member-desk.k") is spec


class TestClaudeBuiltins:
    def test_a_desk_conductor_keeps_no_shell_or_writer(self):
        from kiro_crew.providers.mirrors.claude_code import _session_builtin_tools

        spec = {**_BASE, "excludedTools": [*_BASE["excludedTools"], "execute_bash", "fs_write"]}
        kept = _session_builtin_tools(MATE_CONDUCTOR_AGENT, spec, "member-desk.k")
        assert kept is not None
        for tool in ("Bash", "PowerShell", "Write", "Edit", "MultiEdit", "NotebookEdit"):
            assert tool not in kept
        assert "Read" in kept

    def test_any_other_conductor_keeps_the_whole_preset(self):
        from kiro_crew.providers.mirrors.claude_code import _session_builtin_tools

        assert _session_builtin_tools(MATE_CONDUCTOR_AGENT, dict(_BASE), "member-desk.k") is None


class TestHarnessRefusal:
    @pytest.mark.parametrize("backend", sorted(ACP_BACKENDS_BOT_DESK_TOOL_LIMITS))
    def test_a_desk_harness_is_not_refused(self, monkeypatch, backend):
        monkeypatch.setattr(bot_desk_tools, "bot_backend", lambda cfg, name: backend)
        assert bot_desk_tools.desk_harness_refusal(None, "desk") is None

    @pytest.mark.parametrize("backend", ["kiro", "codex", "pi", ""])
    def test_any_other_harness_is_refused_and_named_a_fix(self, monkeypatch, backend):
        monkeypatch.setattr(bot_desk_tools, "bot_backend", lambda cfg, name: backend)
        reason = bot_desk_tools.desk_harness_refusal(None, "desk")
        assert reason and "desk" in reason and "Agent harness" in reason


def _crud_app() -> web.Application:
    from kiro_crew.dashboard.handlers import api_kirocrew_agent_update

    app = web.Application()
    app.router.add_put("/api/agents/{name}", api_kirocrew_agent_update)
    return app


class TestOwnerRoute:
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("bots")
    async def test_a_list_on_a_harness_that_keeps_the_shell_is_refused(self, monkeypatch):
        monkeypatch.setattr(bot_desk_tools, "bot_backend", lambda cfg, name: "codex")
        async with TestClient(TestServer(_crud_app())) as client:
            resp = await client.put("/api/agents/desk", json={"delegates_to": ["design"]})
            assert resp.status == 409
            body = await resp.json()
        assert body["code"] == "delegates_harness_unsupported"
        assert KiroCrewConfig.load().agents["desk"].delegates_to == []

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("bots")
    async def test_clearing_the_list_is_never_refused(self, monkeypatch):
        cfg = KiroCrewConfig.load()
        cfg.agents["desk"].delegates_to = ["design"]
        cfg.save()
        monkeypatch.setattr(bot_desk_tools, "bot_backend", lambda cfg, name: "codex")
        async with TestClient(TestServer(_crud_app())) as client:
            resp = await client.put("/api/agents/desk", json={"delegates_to": []})
            assert resp.status == 200
        assert KiroCrewConfig.load().agents["desk"].delegates_to == []

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("bots")
    async def test_a_new_desk_has_its_chat_reloaded(self, monkeypatch):
        reloaded: list[str] = []

        async def _reload(state, name):
            reloaded.append(name)
            return "reloaded"

        monkeypatch.setattr(bot_desk_tools, "reload_desk_chat", _reload)
        async with TestClient(TestServer(_crud_app())) as client:
            await client.put("/api/agents/desk", json={"delegates_to": ["design"]})
            # The list changes but the Bot stays a desk: its tools do not move.
            await client.put("/api/agents/desk", json={"delegates_to": ["design"]})
            await client.put("/api/agents/desk", json={"delegates_to": []})
        assert reloaded == ["desk", "desk"]
