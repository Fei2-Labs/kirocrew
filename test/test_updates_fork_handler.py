"""``/api/update/fork``: the check, the apply, and every way each one refuses or fails.

The release feed and the wheel download are replaced at the seams the module
already has (``_fetch_latest_release``, ``urllib.request.urlopen``) and ``pip``
at ``subprocess.run``, so nothing here reaches the network or installs anything.
The lane-gating and ordering contracts have their own file
(``test_fork_update_lane``); this one covers the handlers around them.
"""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import make_mocked_request

import kiro_crew
from kiro_crew.dashboard.handlers import updates, updates_fork
from kiro_crew.platform import update_capability

SHA = "a" * 64
TAG = "v0.14.0+fork.gabc123"
_PIP_LIMIT_SECS = 120
WHEEL_URL = "https://example.invalid/kirocrew-0.14.0-py3-none-any.whl"


def _release(tag: str = TAG, *, digest: str | None = "sha256:" + SHA, assets=None) -> dict:
    if assets is None:
        asset = {"name": "kirocrew-0.14.0-py3-none-any.whl", "browser_download_url": WHEEL_URL}
        if digest is not None:
            asset["digest"] = digest
        assets = [asset]
    return {"tag_name": tag, "html_url": "https://example.invalid/rel", "assets": assets}


#: Names more than one ``updates`` owner binds: patched through the facade, whose
#: mirror reaches every holder and whose undo restores each one.
_SHARED = frozenset({"derive_capability", "require_owner_dashboard_request"})


def _stub_async(monkeypatch, name: str, value=None, *, raises: Exception | None = None):
    async def _fn(*args, **kwargs):
        if raises is not None:
            raise raises
        return value

    monkeypatch.setattr(updates if name in _SHARED else updates_fork, name, _fn)


class _Done:
    def __init__(self, returncode: int = 0, stderr: str = "") -> None:
        self.returncode = returncode
        self.stderr = stderr


@pytest.fixture
def lane(monkeypatch, tmp_path):
    """An apply that is allowed to proceed: owner ok, lane open, a newer release."""
    box = SimpleNamespace(release=_release(), downloads=[], pip=[], pip_results=[_Done()])
    monkeypatch.setattr(updates_fork.tempfile, "mkdtemp", lambda **k: str(tmp_path))
    _stub_async(monkeypatch, "require_owner_dashboard_request", None)
    _stub_async(monkeypatch, "_wheel_lane_refusal", None)

    async def _fetch():
        return box.release

    monkeypatch.setattr(updates_fork, "_fetch_latest_release", _fetch)
    monkeypatch.setattr(updates_fork, "_release_is_newer", lambda tag: (True, "0.14.0", "abc123"))

    def _download(url, path, expected):
        box.downloads.append((url, path, expected))
        return ""

    monkeypatch.setattr(updates_fork, "_download_wheel", _download)

    def _run(cmd, **kwargs):
        box.pip.append((list(cmd), kwargs))
        result = box.pip_results[min(len(box.pip) - 1, len(box.pip_results) - 1)]
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(updates_fork.subprocess, "run", _run)
    return box


def _request(method: str = "POST"):
    return make_mocked_request(
        method, "/api/update/fork", app={"state": SimpleNamespace(_background_tasks=set())}
    )


async def _apply():
    resp = await updates_fork.api_update_fork_apply(_request())
    return resp.status, json.loads(resp.text)


# ── tag parsing and the wheel asset ──


@pytest.mark.parametrize(
    "tag,expected",
    [
        ("v0.11.0+fork.gabcdef12", ("0.11.0", "abcdef12")),
        ("v0.13.0.1+fork.g00ff", ("0.13.0.1", "00ff")),
        ("0.11.0+fork.gabc", None),
        ("v0.11.0", None),
        ("v0.11.0+fork.gXYZ", None),
        ("v0.11.0+fork.gabc\n", None),
        ("", None),
    ],
)
def test_parse_tag_reads_version_and_sha_or_refuses(tag, expected):
    assert updates_fork._parse_tag(tag) == expected


def test_a_release_with_no_wheel_has_no_wheel_asset():
    assert updates_fork._find_wheel_asset({"assets": [{"name": "notes.txt"}]}) is None
    assert updates_fork._find_wheel_asset({}) is None


def test_a_non_string_digest_reads_as_empty():
    asset = {"name": "x.whl", "browser_download_url": WHEEL_URL, "digest": 5}
    assert updates_fork._find_wheel_asset({"assets": [asset]}) == (WHEEL_URL, "")


def test_the_digest_pattern_accepts_only_lowercase_sha256_hex():
    ok = updates_fork._SHA256_DIGEST_RE.fullmatch
    assert ok("sha256:" + SHA)
    assert not ok("sha256:" + "A" * 64)
    assert not ok("sha1:" + "a" * 40)
    assert not ok("sha256:" + "a" * 63)
    assert not ok("")


# ── the build's own sha ──


def test_current_fork_sha_reads_the_build_revision(monkeypatch):
    import kiro_crew._build_info as build_info

    monkeypatch.setattr(build_info, "FORK_REVISION", "deadbeef", raising=False)
    assert updates_fork._current_fork_sha() == "deadbeef"


def test_current_fork_sha_is_empty_for_a_falsy_revision(monkeypatch):
    import kiro_crew._build_info as build_info

    monkeypatch.setattr(build_info, "FORK_REVISION", None, raising=False)
    assert updates_fork._current_fork_sha() == ""


def test_current_fork_sha_is_empty_when_the_build_info_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "kiro_crew._build_info", None)
    assert updates_fork._current_fork_sha() == ""


# ── the release fetch ──


@pytest.mark.asyncio
async def test_fetch_latest_release_reads_the_pinned_releases_endpoint(monkeypatch):
    seen = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"tag_name": TAG}).encode("utf-8")

    def _urlopen(req, timeout):
        seen["url"] = req.full_url
        seen["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    assert await updates_fork._fetch_latest_release() == {"tag_name": TAG}
    assert seen["url"] == updates_fork.RELEASES_API
    assert updates_fork.RELEASES_API.startswith("https://api.github.com/repos/")
    assert seen["timeout"] == 15


# ── GET /api/update/fork ──


@pytest.fixture
def check(monkeypatch):
    box = SimpleNamespace(refusal=None, release=_release(), error=None)

    async def _refusal():
        return box.refusal

    async def _fetch():
        if box.error is not None:
            raise box.error
        return box.release

    monkeypatch.setattr(updates_fork, "_wheel_lane_refusal", _refusal)
    monkeypatch.setattr(updates_fork, "_fetch_latest_release", _fetch)
    monkeypatch.setattr(updates_fork, "_current_fork_sha", lambda: "c0de0001")
    monkeypatch.setattr(kiro_crew, "__version__", "0.13.0")
    return box


async def _check():
    resp = await updates_fork.api_update_fork_check(_request("GET"))
    return resp.status, json.loads(resp.text)


@pytest.mark.asyncio
async def test_check_reports_the_lane_refusal_without_touching_the_network(check, monkeypatch):
    check.refusal = {"available": False, "managed_by": "git", "unavailable_reason": "checkout"}

    async def _never():  # pragma: no cover - must not run
        raise AssertionError("a refused lane must not fetch the release feed")

    monkeypatch.setattr(updates_fork, "_fetch_latest_release", _never)
    status, body = await _check()
    assert status == 200
    assert body == check.refusal


@pytest.mark.asyncio
async def test_check_reports_a_newer_release_with_both_builds(check):
    status, body = await _check()
    assert status == 200
    assert body == {
        "available": True,
        "current_version": "0.13.0",
        "current_sha": "c0de0001",
        "remote_version": "0.14.0",
        "remote_sha": "abc123",
        "remote_tag": TAG,
        "release_url": "https://example.invalid/rel",
    }


@pytest.mark.asyncio
async def test_check_reports_nothing_available_for_the_running_build(check):
    check.release = _release("v0.13.0+fork.gc0de0001")
    status, body = await _check()
    assert status == 200
    assert body["available"] is False
    assert body["remote_version"] == "0.13.0"


@pytest.mark.asyncio
async def test_check_reports_nothing_available_for_an_older_release(check):
    check.release = _release("v0.12.0+fork.g1234567")
    assert (await _check())[1]["available"] is False


@pytest.mark.asyncio
async def test_check_tolerates_a_release_without_a_page_url(check):
    check.release = {"tag_name": TAG}
    assert (await _check())[1]["release_url"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("tag", ["nightly", "v0.14.0", ""])
async def test_check_refuses_an_unrecognized_tag_as_not_available(check, tag):
    check.release = {"tag_name": tag}
    status, body = await _check()
    assert status == 200
    assert body == {"available": False, "error": f"unrecognized tag: {tag}"}


@pytest.mark.asyncio
async def test_check_answers_502_with_a_code_when_the_feed_is_unreachable(check):
    check.error = OSError("network down")
    status, body = await _check()
    assert status == 502
    assert body == {
        "available": False,
        "error": "network down",
        "code": "fork_release_fetch_failed",
    }


# ── the capability probe behind the lane gate ──


def _capability(managed_by: str, reason: str | None = None):
    return update_capability.UpdateCapability(
        supported=True,
        managed_by=managed_by,
        mode=update_capability.MODE_NOTIFY,
        can_download=True,
        can_apply=False,
        requires_restart=True,
        unavailable_reason=reason,
    )


@pytest.mark.asyncio
async def test_a_refused_lane_with_no_reason_reports_an_empty_reason(monkeypatch):
    from kiro_crew.platform import update_provider

    monkeypatch.setattr(
        updates, "derive_capability", lambda: _capability(update_capability.MANAGED_BY_GIT)
    )
    monkeypatch.setattr(update_provider, "resolve_provider", lambda: None)
    assert await updates_fork._wheel_lane_refusal() == {
        "available": False,
        "managed_by": update_capability.MANAGED_BY_GIT,
        "unavailable_reason": "",
    }


@pytest.mark.asyncio
async def test_a_refused_lane_reports_the_capability_reason(monkeypatch):
    from kiro_crew.platform import update_provider

    monkeypatch.setattr(
        updates,
        "derive_capability",
        lambda: _capability(update_capability.MANAGED_BY_GIT, "a git checkout"),
    )
    monkeypatch.setattr(update_provider, "resolve_provider", lambda: None)
    verdict = await updates_fork._wheel_lane_refusal()
    assert verdict["unavailable_reason"] == "a git checkout"


# ── POST /api/update/fork: the refusals ──


@pytest.mark.asyncio
async def test_apply_refuses_a_caller_who_is_not_the_dashboard_owner(monkeypatch):
    """The real owner gate: a request with no owner claims is refused before anything else."""

    async def _never(*a, **k):  # pragma: no cover - must not run
        raise AssertionError("a non-owner must not reach the lane probe or the feed")

    monkeypatch.setattr(updates_fork, "_wheel_lane_refusal", _never)
    monkeypatch.setattr(updates_fork, "_fetch_latest_release", _never)
    monkeypatch.setattr(updates_fork.subprocess, "run", _never)
    status, body = await _apply()
    assert status in (401, 403)
    assert body.get("ok") is not True
    assert "installed_tag" not in body


@pytest.mark.asyncio
async def test_apply_returns_the_owner_gates_refusal_unchanged(lane, monkeypatch):
    from aiohttp import web

    refusal = web.json_response({"error": "owner only", "code": "owner_only"}, status=403)
    _stub_async(monkeypatch, "require_owner_dashboard_request", refusal)
    status, body = await _apply()
    assert (status, body["code"]) == (403, "owner_only")
    assert lane.downloads == [] and lane.pip == []


@pytest.mark.asyncio
async def test_apply_names_the_owner_operation_it_gates(lane, monkeypatch):
    seen = []

    async def _gate(request, operation):
        seen.append(operation)

    monkeypatch.setattr(updates, "require_owner_dashboard_request", _gate)
    await _apply()
    assert seen == ["update_fork"]


@pytest.mark.asyncio
async def test_apply_is_409_when_another_lane_manages_the_install(lane, monkeypatch):
    _stub_async(monkeypatch, "_wheel_lane_refusal", {"available": False, "managed_by": "git"})
    status, body = await _apply()
    assert status == 409
    assert body == {
        "ok": False,
        "error": "release-lane update refused: managed_by=git",
        "code": "fork_update_refused_managed",
    }
    assert lane.downloads == [] and lane.pip == []


@pytest.mark.asyncio
async def test_apply_is_502_when_the_release_feed_fails(lane, monkeypatch):
    async def _boom():
        raise OSError("feed down")

    monkeypatch.setattr(updates_fork, "_fetch_latest_release", _boom)
    status, body = await _apply()
    assert (status, body["code"], body["error"]) == (502, "fork_release_fetch_failed", "feed down")
    assert lane.downloads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tag,shown", [(TAG, TAG), ("", "?")])
async def test_apply_is_409_when_the_release_is_not_newer(lane, monkeypatch, tag, shown):
    lane.release = _release(tag)
    monkeypatch.setattr(updates_fork, "_release_is_newer", lambda t: (False, "", ""))
    status, body = await _apply()
    assert status == 409
    assert body["code"] == "fork_release_not_newer"
    assert body["error"] == f"latest release {shown} is not newer than this build"
    assert lane.downloads == [] and lane.pip == []


@pytest.mark.asyncio
async def test_apply_is_404_when_the_release_has_no_wheel(lane):
    lane.release = _release(assets=[{"name": "notes.txt"}])
    status, body = await _apply()
    assert (status, body["code"]) == (404, "fork_release_no_wheel")
    assert lane.downloads == [] and lane.pip == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "digest", [None, "", "md5:abc", "sha256:" + "A" * 64, "sha256:" + "a" * 63, "a" * 64]
)
async def test_apply_is_502_unless_the_digest_is_a_lowercase_sha256(lane, digest):
    lane.release = _release(digest=digest)
    status, body = await _apply()
    assert (status, body["code"]) == (502, "fork_release_wheel_digest_missing")
    assert lane.downloads == [] and lane.pip == []


# ── POST /api/update/fork: download and install ──


@pytest.mark.asyncio
async def test_apply_downloads_the_wheel_by_name_and_checks_its_digest_without_the_prefix(
    lane, tmp_path
):
    status, body = await _apply()
    assert status == 200
    assert body == {
        "ok": True,
        "installed_tag": TAG,
        "restart_required": True,
        "message": "Installed. Restart the gateway to run it.",
    }
    [(url, path, expected)] = lane.downloads
    assert url == WHEEL_URL
    assert path == str(tmp_path / "kirocrew-0.14.0-py3-none-any.whl")
    assert expected == SHA


@pytest.mark.asyncio
async def test_apply_installs_with_this_interpreter_and_without_dependencies(lane, tmp_path):
    await _apply()
    [(cmd, kwargs)] = lane.pip
    assert cmd == [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--break-system-packages",
        "--force-reinstall",
        "--no-deps",
        str(tmp_path / "kirocrew-0.14.0-py3-none-any.whl"),
    ]
    assert kwargs["timeout"] == _PIP_LIMIT_SECS
    assert kwargs["capture_output"] is True


@pytest.mark.asyncio
async def test_apply_retries_without_break_system_packages_and_succeeds(lane):
    lane.pip_results = [_Done(1, "externally-managed"), _Done(0)]
    status, body = await _apply()
    assert status == 200 and body["ok"] is True
    first, second = (cmd for cmd, _ in lane.pip)
    assert "--break-system-packages" in first
    assert "--break-system-packages" not in second
    assert second[-1] == first[-1]


@pytest.mark.asyncio
async def test_apply_reports_the_tail_of_pips_stderr_when_both_installs_fail(lane):
    lane.pip_results = [_Done(1, "first"), _Done(1, "noise-" * 200 + "THE-END")]
    status, body = await _apply()
    assert (status, body["code"]) == (500, "fork_update_install_failed")
    assert body["error"].startswith("pip install failed: ")
    assert body["error"].endswith("THE-END")
    assert len(body["error"]) == len("pip install failed: ") + 500
    assert "installed_tag" not in body


@pytest.mark.asyncio
async def test_apply_reports_a_pip_timeout_without_retrying(lane):
    lane.pip_results = [subprocess.TimeoutExpired("pip", _PIP_LIMIT_SECS)]
    status, body = await _apply()
    assert status == 500
    assert body == {
        "ok": False,
        "error": "pip install timed out after 120s",
        "code": "fork_update_install_failed",
    }
    assert len(lane.pip) == 1


@pytest.mark.asyncio
async def test_apply_never_runs_pip_when_the_download_fails(lane, monkeypatch):
    monkeypatch.setattr(
        updates_fork, "_download_wheel", lambda *a: "downloaded wheel sha256 mismatch"
    )
    status, body = await _apply()
    assert (status, body["code"]) == (500, "fork_update_install_failed")
    assert body["error"] == "downloaded wheel sha256 mismatch"
    assert lane.pip == []
