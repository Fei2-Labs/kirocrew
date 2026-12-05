"""Check for and apply fork updates from GitHub Releases.

GET  /api/update/fork  — check whether a newer fork release exists.
POST /api/update/fork  — download the latest wheel and install it.

The check hits the GitHub Releases API for Fei2-Labs/kirocrew and compares the
latest tag's embedded version against the running one.  The apply downloads the
wheel asset and installs it with pip.  It never restarts the running gateway —
an update replaces the tree this process serves, so the install goes live on
the next start (docs/decisions/2026-11-10-updates-never-restart-a-running-gateway.md).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import subprocess
import sys
import tempfile
from typing import Any

from aiohttp import web

import kiro_crew
from kiro_crew.dashboard.handlers._shared import require_owner_dashboard_request
from kiro_crew.dashboard.handlers.updates_verdict import _is_newer
from kiro_crew.platform.update_capability import MANAGED_BY_KIROCREW, derive_capability

logger = logging.getLogger("kiro_crew.dashboard.handlers.updates")

FORK_REPO = "Fei2-Labs/kirocrew"
RELEASES_API = f"https://api.github.com/repos/{FORK_REPO}/releases/latest"

# Matches "v0.11.0+fork.gabcdef12" → version="0.11.0", sha="abcdef12"
_TAG_RE = re.compile(r"^v(?P<version>[^+]+)\+fork\.g(?P<sha>[0-9a-f]+)$")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _parse_tag(tag: str) -> tuple[str, str] | None:
    """Extract (version, short_sha) from a fork release tag."""
    m = _TAG_RE.fullmatch(tag)
    return (m.group("version"), m.group("sha")) if m else None


async def _fetch_latest_release() -> dict[str, Any]:
    """Fetch the latest GitHub Release metadata (off the event loop)."""
    import json
    import urllib.request

    def _get() -> dict[str, Any]:
        req = urllib.request.Request(RELEASES_API, headers={"Accept": "application/json"})
        # The endpoint is the pinned fork repository's release metadata, read only
        # after the operator asks this update lane to check or apply a release.
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- owner-initiated fork release lane; URL pinned to the fork's own GitHub release coordinates
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())  # type: ignore[no-any-return]

    return await asyncio.to_thread(_get)


def _find_wheel_asset(release: dict[str, Any]) -> tuple[str, str] | None:
    """Return ``(browser_download_url, digest)`` for the first wheel asset.

    GitHub computes the digest when the asset is uploaded and serves it in the
    same release metadata as the URL. It is an integrity check on the download,
    not independent provenance: the fork's pinned GitHub Releases lane is the
    trusted distribution channel for this owner-initiated updater.
    """
    for asset in release.get("assets", []):
        if asset.get("name", "").endswith(".whl"):
            url = asset.get("browser_download_url")
            if not isinstance(url, str) or not url:
                return None
            digest = asset.get("digest")
            return url, digest if isinstance(digest, str) else ""
    return None


def _find_wheel_url(release: dict[str, Any]) -> str | None:
    """Return the browser_download_url of the first .whl asset, or None."""
    asset = _find_wheel_asset(release)
    return asset[0] if asset is not None else None


def _download_wheel(wheel_url: str, wheel_path: str, expected_sha256: str) -> str:
    """Download a wheel while hashing it; return an error string or ``""``.

    The digest authenticates corrupted or truncated transport bytes against the
    release metadata. It is not a signature independent of GitHub, and is not
    presented as one: the operator has explicitly chosen the fork's GitHub
    Releases lane as the distribution root.
    """
    import urllib.request

    req = urllib.request.Request(wheel_url, headers={"Accept": "application/octet-stream"})
    digest = hashlib.sha256()
    # The URL is the pinned fork repository's release asset, and the bytes are
    # sha256-checked below before pip ever sees them.
    # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- owner-initiated fork release asset download; bytes are sha256-checked against the release metadata before installation
    with urllib.request.urlopen(req, timeout=30) as resp:
        with open(wheel_path, "wb") as out:
            while chunk := resp.read(1024 * 1024):
                digest.update(chunk)
                out.write(chunk)
    if digest.hexdigest() != expected_sha256:
        return "downloaded wheel sha256 mismatch"
    return ""


def _current_fork_sha() -> str:
    """The short sha of this build's fork revision, or empty string."""
    try:
        from kiro_crew._build_info import FORK_REVISION

        return FORK_REVISION or ""
    except ImportError:
        return ""


async def _wheel_lane_refusal() -> dict[str, Any] | None:
    """None when the release/wheel lane may serve this install, else the reason.

    Only a ``kirocrew``-managed venv can have its bytes replaced by
    ``pip install --force-reinstall``: a git checkout updates through the git
    lane (fetch + reset + rebuild), an Electron bundle through its own updater,
    a container through an image pull, and a policy ``updates`` provider owns
    whatever it governs. The releases feed is the fallback lane for plain
    pip-managed installs — everywhere else it is a wrong answer at best and a
    clobbered checkout at worst. Both probes shell out or read pinned policy,
    so they run off the event loop together.
    """

    def _probe() -> tuple[Any, Any]:
        from kiro_crew.platform.update_provider import resolve_provider

        return derive_capability(), resolve_provider()

    try:
        capability, provider = await asyncio.get_running_loop().run_in_executor(None, _probe)
    except Exception:
        # Fail closed: an install whose lane cannot be identified must not be
        # offered a wheel that could clobber a checkout or bundle it sits in.
        logger.warning("fork update: capability probe failed", exc_info=True)
        return {"available": False, "managed_by": "unknown"}
    if provider is not None:
        return {"available": False, "managed_by": "command"}
    if capability.managed_by == MANAGED_BY_KIROCREW:
        return None
    return {
        "available": False,
        "managed_by": capability.managed_by,
        "unavailable_reason": capability.unavailable_reason or "",
    }


def _release_is_newer(tag: str) -> tuple[bool, str, str]:
    """(available, remote_version, remote_sha) for a release tag.

    Ordering, not inequality: a release OLDER than this build must never read
    as an upgrade — the tag's sha differs from HEAD on every check either way,
    which is what used to light the button on an up-to-date install.
    Same-version different-sha still counts: the fork cuts rebuilds
    deliberately, and only the sha can tell those builds apart.
    """
    parsed = _parse_tag(tag)
    if not parsed:
        return False, "", ""
    remote_version, remote_sha = parsed
    current_version = kiro_crew.__version__

    newer = _is_newer(remote_version, current_version)
    if newer is None:
        available = remote_sha != _current_fork_sha()
    elif newer:
        available = True
    else:
        same_version = _is_newer(current_version, remote_version) is False
        available = same_version and remote_sha != _current_fork_sha()
    return available, remote_version, remote_sha


async def api_update_fork_check(request: web.Request) -> web.Response:
    """GET /api/update/fork — check for a newer fork release."""
    refusal = await _wheel_lane_refusal()
    if refusal is not None:
        return web.json_response(refusal)

    try:
        release = await _fetch_latest_release()
    except Exception as exc:
        logger.warning("fork update check failed: %s", exc)
        return web.json_response(
            {"available": False, "error": str(exc), "code": "fork_release_fetch_failed"},
            status=502,
        )

    tag = release.get("tag_name", "")
    if not _parse_tag(tag):
        return web.json_response({"available": False, "error": f"unrecognized tag: {tag}"})

    available, remote_version, remote_sha = _release_is_newer(tag)
    return web.json_response(
        {
            "available": available,
            "current_version": kiro_crew.__version__,
            "current_sha": _current_fork_sha(),
            "remote_version": remote_version,
            "remote_sha": remote_sha,
            "remote_tag": tag,
            "release_url": release.get("html_url", ""),
        }
    )


async def api_update_fork_apply(request: web.Request) -> web.Response:
    """POST /api/update/fork — download latest wheel and install it."""
    # Owner gate — only the dashboard owner can trigger an upgrade.
    refused = await require_owner_dashboard_request(request, "update_fork")
    if refused is not None:
        return refused

    refusal = await _wheel_lane_refusal()
    if refusal is not None:
        return web.json_response(
            {
                "ok": False,
                "error": f"release-lane update refused: managed_by={refusal['managed_by']}",
                "code": "fork_update_refused_managed",
            },
            status=409,
        )

    try:
        release = await _fetch_latest_release()
    except Exception as exc:
        logger.error("fork update: cannot fetch release: %s", exc)
        return web.json_response(
            {"ok": False, "error": str(exc), "code": "fork_release_fetch_failed"}, status=502
        )

    tag = release.get("tag_name", "")
    available, _, _ = _release_is_newer(tag)
    if not available:
        # Same ordering gate as the check: a direct POST must not install a
        # release the check would have refused as older-or-equal.
        return web.json_response(
            {
                "ok": False,
                "error": f"latest release {tag or '?'} is not newer than this build",
                "code": "fork_release_not_newer",
            },
            status=409,
        )

    wheel_asset = _find_wheel_asset(release)
    if not wheel_asset:
        return web.json_response(
            {
                "ok": False,
                "error": "no wheel asset in latest release",
                "code": "fork_release_no_wheel",
            },
            status=404,
        )
    wheel_url, wheel_digest = wheel_asset
    if not _SHA256_DIGEST_RE.fullmatch(wheel_digest):
        return web.json_response(
            {
                "ok": False,
                "error": "latest release wheel asset has no sha256 digest",
                "code": "fork_release_wheel_digest_missing",
            },
            status=502,
        )

    logger.info("fork update: applying %s from %s", tag, wheel_url)

    def _download_and_install() -> str:
        """Download wheel + pip install. Runs off the event loop."""
        tmpdir = tempfile.mkdtemp(prefix="kirocrew-fork-update-")
        wheel_name = wheel_url.rsplit("/", 1)[-1]
        wheel_path = os.path.join(tmpdir, wheel_name)

        error = _download_wheel(wheel_url, wheel_path, wheel_digest.removeprefix("sha256:"))
        if error:
            return error

        # Find the Python that runs this gateway — same interpreter, same site.
        python = sys.executable

        # Install
        cmd = [
            python,
            "-m",
            "pip",
            "install",
            "--break-system-packages",
            "--force-reinstall",
            "--no-deps",
            wheel_path,
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120, encoding="utf-8"
            )
        except subprocess.TimeoutExpired:
            return "pip install timed out after 120s"

        if result.returncode != 0:
            # Retry without --break-system-packages (non-uv envs)
            cmd.remove("--break-system-packages")
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120, encoding="utf-8"
            )
            if result.returncode != 0:
                return f"pip install failed: {result.stderr[-500:]}"

        return ""

    error = await asyncio.to_thread(_download_and_install)
    if error:
        logger.error("fork update install failed: %s", error)
        return web.json_response(
            {"ok": False, "error": error, "code": "fork_update_install_failed"}, status=500
        )

    logger.info("fork update: installed %s; it goes live on the next start", tag)

    return web.json_response(
        {
            "ok": True,
            "installed_tag": tag,
            "restart_required": True,
            "message": "Installed. Restart the gateway to run it.",
        }
    )
