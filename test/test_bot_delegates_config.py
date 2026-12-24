# SPDX-License-Identifier: Apache-2.0
"""The owner's ``delegates_to`` list: the Bots one Bot may hand a task to.

``rfc-bot-delegates-to-specialist-bots.md``. Empty by default; written only by the
owner's update route; cleaned by *drop, never refuse* on load and on save; and taught
to the Bot's own desk as one block naming each listed Bot and its role.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from chat_test_helpers import _make_state

from kiro_crew.bot_delegates import DELEGATES_MAX, clean_delegates
from kiro_crew.config.loader import KiroCrewAgentConfig, KiroCrewConfig
from kiro_crew.config.paths import config_dir
from kiro_crew.testing.synthetic_credentials import github_classic


@pytest.fixture(autouse=True)
def _owner_caller(_floor_monkeypatch):
    _floor_monkeypatch.setattr(
        "kiro_crew.dashboard.handlers.source_providers.is_owner_dashboard_request",
        lambda request: True,
    )


class TestClean:
    def test_none_is_an_empty_list_that_says_nothing(self):
        assert clean_delegates(None, "desk") == ([], [])

    def test_a_non_list_is_left_out_whole(self):
        cleaned = clean_delegates("design", "desk")
        assert cleaned.kept == []
        assert len(cleaned.warnings) == 1

    def test_each_bad_value_is_left_out_and_named_by_its_place(self):
        cleaned = clean_delegates(
            ["design", "design", "desk", "default", 7, " ", "x" * 300, "release"], "desk"
        )
        assert cleaned.kept == ["design", "release"]
        assert [w.split(" ")[2] for w in cleaned.warnings] == ["2", "3", "4", "5", "6", "7"]
        # A value is named by its place, never quoted.
        assert not any("x" * 300 in w for w in cleaned.warnings)

    def test_names_are_compared_verbatim(self):
        assert clean_delegates([" design"], "desk").kept == [" design"]

    def test_a_save_leaves_out_a_name_that_is_no_bot(self):
        cleaned = clean_delegates(["design", "ghost"], "desk", known={"design", "desk"})
        assert cleaned.kept == ["design"]
        assert cleaned.warnings == ["delegates_to entry 2 names no Bot; it was left out"]

    def test_the_list_is_bounded(self):
        names = [f"bot{i}" for i in range(DELEGATES_MAX + 3)]
        cleaned = clean_delegates(names, "desk")
        assert cleaned.kept == names[:DELEGATES_MAX]
        assert len(cleaned.warnings) == 3


class TestConfigField:
    def test_defaults_to_empty(self):
        assert KiroCrewAgentConfig(kiro_agent="x").delegates_to == []

    def test_round_trips_through_save_and_load(self):
        cfg = KiroCrewConfig.load()
        cfg.agents["desk"] = KiroCrewAgentConfig(kiro_agent="kirocrew", delegates_to=["design"])
        cfg.agents["design"] = KiroCrewAgentConfig(kiro_agent="kirocrew")
        cfg.save()
        again = KiroCrewConfig.load()
        assert again.agents["desk"].delegates_to == ["design"]
        assert again.agents["design"].delegates_to == []

    @pytest.mark.parametrize(
        "junk, kept",
        [
            ("design", []),
            ({"design": True}, []),
            ([1, None, "design", "design", "desk"], ["design"]),
        ],
    )
    def test_a_hand_edited_value_is_cleaned_on_load(self, junk, kept):
        cfg = KiroCrewConfig.load()
        cfg.agents["desk"] = KiroCrewAgentConfig(kiro_agent="kirocrew")
        cfg.save()
        path = config_dir() / "config.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["agents"]["desk"]["delegates_to"] = junk
        path.write_text(json.dumps(data), encoding="utf-8")
        assert KiroCrewConfig.load().agents["desk"].delegates_to == kept


def _crud_app() -> web.Application:
    from kiro_crew.dashboard.handlers import api_kirocrew_agent_update

    app = web.Application()
    app.router.add_put("/api/agents/{name}", api_kirocrew_agent_update)
    return app


@pytest.fixture()
def two_bots():
    cfg = KiroCrewConfig.load()
    for name in ("desk", "design"):
        cfg.agents[name] = KiroCrewAgentConfig(
            kiro_agent="kirocrew", workspace="default", memory_store="default"
        )
    cfg.save()


class TestUpdateEndpoint:
    @pytest.mark.asyncio
    @pytest.mark.usefixtures("two_bots")
    async def test_the_owner_saves_the_list_and_hears_what_was_left_out(self):
        async with TestClient(TestServer(_crud_app())) as client:
            resp = await client.put(
                "/api/agents/desk", json={"delegates_to": ["design", "ghost", "desk"]}
            )
            assert resp.status == 200
            body = await resp.json()
        assert KiroCrewConfig.load().agents["desk"].delegates_to == ["design"]
        assert any("entry 2 names no Bot" in w for w in body.get("warnings", []))
        assert any("entry 3 names this Bot itself" in w for w in body.get("warnings", []))

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("two_bots")
    async def test_a_non_list_keeps_the_saved_list(self):
        async with TestClient(TestServer(_crud_app())) as client:
            await client.put("/api/agents/desk", json={"delegates_to": ["design"]})
            resp = await client.put("/api/agents/desk", json={"delegates_to": "design"})
            assert resp.status == 200
        assert KiroCrewConfig.load().agents["desk"].delegates_to == ["design"]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("two_bots")
    async def test_an_empty_list_clears_it(self):
        async with TestClient(TestServer(_crud_app())) as client:
            await client.put("/api/agents/desk", json={"delegates_to": ["design"]})
            await client.put("/api/agents/desk", json={"delegates_to": []})
        assert KiroCrewConfig.load().agents["desk"].delegates_to == []


class TestDeskBlock:
    def _cfg(self, **desk):
        cfg = KiroCrewConfig.load()
        cfg.agents["desk"] = KiroCrewAgentConfig(kiro_agent="kirocrew", **desk)
        cfg.agents["design"] = KiroCrewAgentConfig(
            kiro_agent="kirocrew", display_name="Designer", description="Draws the UI."
        )
        cfg.agents["release"] = KiroCrewAgentConfig(kiro_agent="kirocrew")
        return cfg

    def test_each_listed_bot_is_named_with_its_label_and_role(self):
        from kiro_crew.context_assembly.member import _delegates_part

        cfg = self._cfg(delegates_to=["design", "release", "ghost"])
        block = _delegates_part(cfg, cfg.agents["desk"])
        assert block.startswith("[BOTS YOU HAND TASKS TO]")
        assert "- design (Designer): Draws the UI." in block
        # A Bot with no label of its own and no description is its name alone.
        assert "\n- release\n" in block
        # A name that is no Bot is not offered.
        assert "ghost" not in block
        assert "session_create" in block and "`agent`" in block

    def test_a_bot_with_no_list_is_taught_nothing(self):
        from kiro_crew.context_assembly.member import _delegates_part

        cfg = self._cfg()
        assert _delegates_part(cfg, cfg.agents["desk"]) == ""

    def test_a_role_is_bounded(self):
        from kiro_crew.context_assembly.member import _DELEGATE_ROLE_CHARS, _delegates_part

        cfg = self._cfg(delegates_to=["design"])
        cfg.agents["design"].description = "d" * (_DELEGATE_ROLE_CHARS + 50)
        block = _delegates_part(cfg, cfg.agents["desk"])
        assert "d" * _DELEGATE_ROLE_CHARS in block
        assert "d" * (_DELEGATE_ROLE_CHARS + 1) not in block


@pytest.mark.parametrize(
    "mounted, withheld, shown",
    [
        (True, False, True),
        # This session lacks the session_* tools: it cannot hand anything on.
        (False, False, False),
        # A turn that is not the Bot's own desk (a worker, a cron) is never told.
        (True, True, False),
    ],
)
def test_the_desk_is_taught_the_list_only_where_it_can_hand_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path, mounted, withheld, shown
):
    from types import SimpleNamespace

    from kiro_crew import context as ctx
    from kiro_crew import member_mate_tools
    from kiro_crew.context_assembly import member

    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    cfg = ctx.KiroCrewConfig()
    cfg.agents["Atlas"] = SimpleNamespace(
        description="",
        triggers="",
        kiro_agent="",
        workspace="",
        member_id="",
        delegates_to=["design"],
    )
    cfg.agents["design"] = KiroCrewAgentConfig(kiro_agent="kirocrew", description="Draws the UI.")
    monkeypatch.setattr(ctx.KiroCrewConfig, "load", staticmethod(lambda *a, **k: cfg))
    monkeypatch.setattr(member_mate_tools, "binding_ledger_off_reason", lambda _b: "")
    monkeypatch.setattr(ctx, "_member_backend_can_dispatch", lambda *_a: True)
    text = member.build_member_section(
        "Atlas", include_briefing=False, dispatch_mounted=mounted, desk_withheld=withheld
    )
    assert ("[BOTS YOU HAND TASKS TO]" in text) is shown
    assert ("- design: Draws the UI." in text) is shown
    # The hand-off's exception to the dispatch steps rides with the list, where the
    # ledger tools are.
    assert ("is recorded for you as an item in your work ledger" in text) is shown
    monkeypatch.setattr(member_mate_tools, "binding_ledger_off_reason", lambda _b: "config")
    text = member.build_member_section(
        "Atlas", include_briefing=False, dispatch_mounted=mounted, desk_withheld=withheld
    )
    assert "is recorded for you as an item in your work ledger" not in text


@pytest.mark.asyncio
async def test_roster_rows_carry_the_list_for_the_profile_switches(tmp_path):
    """``GET /api/members`` ships each Bot's ``delegates_to`` so the Profile tab can
    show its switches; a name the roster mask would change is left out."""
    from kiro_crew.dashboard.handlers.members import api_members

    secret = github_classic()
    desk = KiroCrewAgentConfig(kiro_agent="desk", delegates_to=["spec"])
    # Stored by code, not the loader, so the roster's own guard is what leaves it out.
    desk.delegates_to.append(secret)
    fake = SimpleNamespace(
        agents={"desk": desk, "spec": KiroCrewAgentConfig(kiro_agent="spec")},
        default_agent="spec",
        memory_stores={},
        degraded_sections=frozenset(),
    )

    @web.middleware
    async def _auth(request: web.Request, handler):
        request.setdefault("app", "")
        request.setdefault("user", "local-app")
        return await handler(request)

    app = web.Application(middlewares=[_auth])
    app["state"] = _make_state(tmp_path)
    app.router.add_get("/api/members", api_members)
    with patch("kiro_crew.dashboard.handlers.members.KiroCrewConfig.load", return_value=fake):
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/api/members")
            assert resp.status == 200
            text = await resp.text()
    rows = {r["name"]: r for r in json.loads(text)["members"]}
    assert rows["desk"]["delegates_to"] == ["spec"]
    assert rows["spec"]["delegates_to"] == []
    assert secret not in text
