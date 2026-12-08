"""Lane gating for the fork's GitHub-Releases update path.

``/api/update/fork`` predates the capability model: it answered "a release
exists whose sha differs from HEAD" as an upgrade, which on a git checkout —
the fleet's only install shape — lit an "Upgrade to 0.13.0" button for a
release OLDER than the running build, and its apply endpoint would have
``pip install --force-reinstall``ed a wheel over the editable checkout.
``_wheel_lane_refusal`` now restricts the lane to ``kirocrew``-managed venvs
and ``_release_is_newer`` orders by effective version before the sha tiebreak.
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

import kiro_crew
from kiro_crew.dashboard.handlers import updates, updates_fork
from kiro_crew.platform import update_capability, update_provider


def _capability(managed_by: str, *, reason: str = ""):
    return update_capability.UpdateCapability(
        supported=True,
        managed_by=managed_by,
        mode=update_capability.MODE_NOTIFY,
        can_download=True,
        can_apply=False,
        requires_restart=True,
        unavailable_reason=reason,
    )


class TestWheelLaneRefusal:
    @pytest.mark.asyncio
    async def test_git_checkout_is_refused(self, monkeypatch):
        monkeypatch.setattr(
            updates,
            "derive_capability",
            lambda: _capability(update_capability.MANAGED_BY_GIT),
        )
        monkeypatch.setattr(update_provider, "resolve_provider", lambda: None)
        verdict = await updates_fork._wheel_lane_refusal()
        assert verdict is not None
        assert verdict["managed_by"] == "git"

    @pytest.mark.asyncio
    async def test_managed_venv_is_allowed(self, monkeypatch):
        monkeypatch.setattr(
            updates,
            "derive_capability",
            lambda: _capability(update_capability.MANAGED_BY_KIROCREW),
        )
        monkeypatch.setattr(update_provider, "resolve_provider", lambda: None)
        assert await updates_fork._wheel_lane_refusal() is None

    @pytest.mark.asyncio
    async def test_policy_provider_owns_the_lane(self, monkeypatch):
        monkeypatch.setattr(
            updates,
            "derive_capability",
            lambda: _capability(update_capability.MANAGED_BY_KIROCREW),
        )
        monkeypatch.setattr(update_provider, "resolve_provider", lambda: object())
        verdict = await updates_fork._wheel_lane_refusal()
        assert verdict is not None
        assert verdict["managed_by"] == "command"

    @pytest.mark.asyncio
    async def test_probe_failure_fails_closed(self, monkeypatch):
        def _boom():
            raise RuntimeError("git missing")

        monkeypatch.setattr(updates, "derive_capability", _boom)
        verdict = await updates_fork._wheel_lane_refusal()
        assert verdict is not None
        assert verdict["managed_by"] == "unknown"


class TestReleaseIsNewer:
    """Version ordering decides; sha only breaks a same-version tie."""

    @pytest.fixture(autouse=True)
    def _pin_build(self, _floor_monkeypatch):
        _floor_monkeypatch.setattr(kiro_crew, "__version__", "0.13.0.1")
        _floor_monkeypatch.setattr(updates_fork, "_current_fork_sha", lambda: "fe68bd64")

    def test_an_older_release_is_not_an_upgrade(self):
        # The pinned case: latest release v0.13.0 vs running 0.13.0.1 must not
        # read available merely because the shas differ.
        available, remote_version, _ = updates_fork._release_is_newer("v0.13.0+fork.g00000000")
        assert available is False
        assert remote_version == "0.13.0"

    def test_a_newer_release_is_an_upgrade(self):
        for tag in ("v0.13.0.2+fork.gabcdef12", "v0.14.0+fork.gabcdef12"):
            assert updates_fork._release_is_newer(tag)[0] is True

    def test_same_version_same_sha_is_not_an_upgrade(self):
        assert updates_fork._release_is_newer("v0.13.0.1+fork.gfe68bd64")[0] is False

    def test_same_version_different_sha_is_an_upgrade(self):
        # A rebuild of the same version is a different build; only the sha
        # tells them apart, so the release stream's deliberate cuts still show.
        assert updates_fork._release_is_newer("v0.13.0.1+fork.g00000000")[0] is True

    def test_unparseable_version_falls_back_to_sha(self, monkeypatch):
        monkeypatch.setattr(kiro_crew, "__version__", "not-a-version")
        assert updates_fork._release_is_newer("v0.13.0+fork.g00000000")[0] is True
        assert updates_fork._release_is_newer("v0.13.0+fork.gfe68bd64")[0] is False


class TestApplyNeverRestartsARunningGateway:
    """A successful apply installs the wheel and reports ``restart_required`` —
    it never schedules a restart of the process serving the response (the update
    replaces the tree this process runs from, so it goes live on the next
    start).
    """

    @pytest.mark.asyncio
    async def test_successful_apply_schedules_no_restart(self, monkeypatch, tmp_path):
        monkeypatch.setattr(updates_fork.tempfile, "mkdtemp", lambda **k: str(tmp_path))

        def _reexec_never(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("reexec_python_module must not be called directly")

        monkeypatch.setattr("kiro_crew.platform_compat.reexec_python_module", _reexec_never)
        monkeypatch.setattr(updates, "require_owner_dashboard_request", lambda *a, **k: _none())
        monkeypatch.setattr(updates_fork, "_wheel_lane_refusal", lambda: _none())
        monkeypatch.setattr(
            updates_fork,
            "_fetch_latest_release",
            lambda: _release(),
        )
        monkeypatch.setattr(
            updates_fork, "_release_is_newer", lambda tag: (True, "0.14.0", "abc123")
        )
        monkeypatch.setattr(
            updates_fork,
            "_find_wheel_asset",
            lambda rel: ("https://example/x.whl", "sha256:" + "0" * 64),
        )
        monkeypatch.setattr(updates_fork, "_download_wheel", lambda *a, **k: "")

        class _Ok:
            returncode = 0
            stderr = ""

        monkeypatch.setattr(updates_fork.subprocess, "run", lambda *a, **k: _Ok())

        state = SimpleNamespace(_background_tasks=set())
        request = SimpleNamespace(app={"state": state})

        resp = await updates_fork.api_update_fork_apply(request)
        assert resp.status == 200
        body = json.loads(resp.text)
        assert body["ok"] is True
        assert body["installed_tag"] == "v0.14.0+fork.gabc123"
        assert body["restart_required"] is True
        assert body["message"] == "Installed. Restart the gateway to run it."
        assert not state._background_tasks


class TestWheelAssetIntegrity:
    def test_find_wheel_asset_reads_the_github_digest(self):
        asset = {
            "name": "kirocrew-0.14.0-py3-none-any.whl",
            "browser_download_url": "https://example/x.whl",
            "digest": "sha256:" + "a" * 64,
        }
        assert updates_fork._find_wheel_asset({"assets": [asset]}) == (
            "https://example/x.whl",
            "sha256:" + "a" * 64,
        )

    def test_download_writes_the_wheel_when_the_digest_matches(self, monkeypatch, tmp_path):
        payload = b"wheel-bytes" * 100
        expected = hashlib.sha256(payload).hexdigest()

        class _Response:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _size=-1):
                return self._chunks.pop(0) if self._chunks else b""

        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda _req, timeout: _Response([payload[:100], payload[100:]]),
        )
        wheel = tmp_path / "x.whl"
        assert updates_fork._download_wheel("https://example/x.whl", str(wheel), expected) == ""
        assert wheel.read_bytes() == payload

    def test_download_refuses_a_digest_mismatch(self, monkeypatch, tmp_path):
        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _size=-1):
                return b""

        monkeypatch.setattr("urllib.request.urlopen", lambda _req, timeout: _Response())
        error = updates_fork._download_wheel(
            "https://example/x.whl", str(tmp_path / "x.whl"), "0" * 64
        )
        assert error == "downloaded wheel sha256 mismatch"

    @pytest.mark.asyncio
    async def test_apply_refuses_a_wheel_asset_without_a_digest(self, monkeypatch, tmp_path):
        monkeypatch.setattr(updates_fork.tempfile, "mkdtemp", lambda **k: str(tmp_path))
        monkeypatch.setattr(updates, "require_owner_dashboard_request", lambda *a, **k: _none())
        monkeypatch.setattr(updates_fork, "_wheel_lane_refusal", lambda: _none())
        monkeypatch.setattr(updates_fork, "_fetch_latest_release", lambda: _release())
        monkeypatch.setattr(
            updates_fork, "_release_is_newer", lambda tag: (True, "0.14.0", "abc123")
        )
        monkeypatch.setattr(
            updates_fork, "_find_wheel_asset", lambda rel: ("https://example/x.whl", "")
        )

        def _download_never(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("a wheel without a digest must not be downloaded")

        monkeypatch.setattr(updates_fork, "_download_wheel", _download_never)
        request = SimpleNamespace(app={"state": SimpleNamespace(_background_tasks=set())})
        resp = await updates_fork.api_update_fork_apply(request)
        assert resp.status == 502
        assert json.loads(resp.text)["code"] == "fork_release_wheel_digest_missing"

    @pytest.mark.asyncio
    async def test_apply_never_installs_a_wheel_whose_digest_mismatches(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(updates_fork.tempfile, "mkdtemp", lambda **k: str(tmp_path))
        monkeypatch.setattr(updates, "require_owner_dashboard_request", lambda *a, **k: _none())
        monkeypatch.setattr(updates_fork, "_wheel_lane_refusal", lambda: _none())
        monkeypatch.setattr(updates_fork, "_fetch_latest_release", lambda: _release())
        monkeypatch.setattr(
            updates_fork, "_release_is_newer", lambda tag: (True, "0.14.0", "abc123")
        )
        monkeypatch.setattr(
            updates_fork,
            "_find_wheel_asset",
            lambda rel: ("https://example/x.whl", "sha256:" + "0" * 64),
        )
        monkeypatch.setattr(
            updates_fork, "_download_wheel", lambda *a, **k: "downloaded wheel sha256 mismatch"
        )

        def _pip_never(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("a wheel that failed its digest check must not be installed")

        monkeypatch.setattr(updates_fork.subprocess, "run", _pip_never)
        request = SimpleNamespace(app={"state": SimpleNamespace(_background_tasks=set())})
        resp = await updates_fork.api_update_fork_apply(request)
        assert resp.status == 500
        body = json.loads(resp.text)
        assert body["code"] == "fork_update_install_failed"
        assert body["error"] == "downloaded wheel sha256 mismatch"

    @pytest.mark.parametrize("url", [None, "", 7])
    def test_a_wheel_asset_without_a_usable_url_is_no_asset(self, url):
        asset = {"name": "kirocrew-0.14.0-py3-none-any.whl", "browser_download_url": url}
        release = {"assets": [asset]}
        assert updates_fork._find_wheel_asset(release) is None
        assert updates_fork._find_wheel_url(release) is None

    def test_find_wheel_url_returns_the_wheel_assets_url(self):
        release = {
            "assets": [
                {"name": "notes.txt", "browser_download_url": "https://example/notes.txt"},
                {
                    "name": "kirocrew-0.14.0-py3-none-any.whl",
                    "browser_download_url": "https://example/x.whl",
                },
            ]
        }
        assert updates_fork._find_wheel_url(release) == "https://example/x.whl"


async def _none():
    return None


async def _release():
    return {"tag_name": "v0.14.0+fork.gabc123"}
