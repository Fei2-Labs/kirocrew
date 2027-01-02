"""The release wheel must carry the dashboard, and fork-release must prove it.

``scripts/verify_wheel_dashboard.py`` reads the built wheel's central directory
and fails when ``kiro_crew/static/dist/index.html`` is absent or empty, when
``kiro_crew/static/dist/assets/`` holds no non-empty file, or when a local
script or stylesheet in ``index.html`` is not in the wheel. These tests run the
script itself against tiny synthetic wheels, and pin the fork-release step order
so the copy and the checks cannot drift apart or move after publication.
"""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "verify_wheel_dashboard.py"
_FORK_RELEASE = _ROOT / ".github" / "workflows" / "fork-release.yml"
_BUILD = _ROOT / ".github" / "workflows" / "build.yml"
_WHEEL = "kirocrew-0.0.0-py3-none-any.whl"
_INDEX = "kiro_crew/static/dist/index.html"
_ASSETS_DIR = "kiro_crew/static/dist/assets/"
_ASSET = _ASSETS_DIR + "index-abc.js"
_INDEX_HTML = (
    "<!DOCTYPE html><html><head>"
    '<script type="module" crossorigin src="/assets/main-ABC.js"></script>'
    '<link rel="modulepreload" crossorigin href="/assets/vendor-react-XYZ.js">'
    '<link rel="stylesheet" crossorigin href="/assets/first-load-0.css">'
    "</head><body></body></html>"
)
_PLAIN_INDEX = "<!DOCTYPE html><html><body>dashboard</body></html>"
_ASSETS = {
    _ASSETS_DIR + "main-ABC.js": "console.log('boot')\n",
    _ASSETS_DIR + "vendor-react-XYZ.js": "export const react = {};\n",
    _ASSETS_DIR + "first-load-0.css": "body { margin: 0; }\n",
}


def _wheel(tmp_path: Path, members: dict[str, str | bytes]) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    with zipfile.ZipFile(dist / _WHEEL, "w") as archive:
        archive.writestr("kiro_crew/__init__.py", "__version__ = '0.0.0'\n")
        for member, content in members.items():
            archive.writestr(member, content)
    return dist


def _complete() -> dict[str, str]:
    return {_INDEX: _INDEX_HTML, **_ASSETS}


def _run(dist: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), str(dist)],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def test_a_wheel_with_the_dashboard_passes(tmp_path: Path) -> None:
    result = _run(_wheel(tmp_path, _complete()))
    assert result.returncode == 0, result.stderr
    assert "dashboard present" in result.stdout


def test_a_wheel_without_index_html_fails(tmp_path: Path) -> None:
    result = _run(_wheel(tmp_path, _ASSETS))
    assert result.returncode == 1
    assert f"missing {_INDEX}" in result.stderr


def test_a_wheel_with_an_empty_index_html_fails(tmp_path: Path) -> None:
    result = _run(_wheel(tmp_path, {**_complete(), _INDEX: ""}))
    assert result.returncode == 1
    assert f"empty {_INDEX}" in result.stderr


def test_a_wheel_with_an_empty_assets_folder_fails(tmp_path: Path) -> None:
    result = _run(_wheel(tmp_path, {_INDEX: _PLAIN_INDEX, _ASSETS_DIR: ""}))
    assert result.returncode == 1
    assert f"no files under {_ASSETS_DIR}" in result.stderr


def test_a_wheel_with_no_assets_folder_fails(tmp_path: Path) -> None:
    result = _run(_wheel(tmp_path, {_INDEX: _PLAIN_INDEX}))
    assert result.returncode == 1
    assert f"no files under {_ASSETS_DIR}" in result.stderr


def test_a_wheel_whose_assets_have_no_content_fails(tmp_path: Path) -> None:
    result = _run(_wheel(tmp_path, {_INDEX: _PLAIN_INDEX, _ASSET: ""}))
    assert result.returncode == 1
    assert f"no file under {_ASSETS_DIR} has content" in result.stderr


@pytest.mark.parametrize(
    ("dropped", "reference"),
    [
        (_ASSETS_DIR + "main-ABC.js", "/assets/main-ABC.js"),
        (_ASSETS_DIR + "first-load-0.css", "/assets/first-load-0.css"),
        (_ASSETS_DIR + "vendor-react-XYZ.js", "/assets/vendor-react-XYZ.js"),
    ],
)
def test_a_wheel_missing_a_referenced_local_asset_fails(
    tmp_path: Path, dropped: str, reference: str
) -> None:
    members = _complete()
    del members[dropped]
    result = _run(_wheel(tmp_path, members))
    assert result.returncode == 1
    assert f"references missing local script or stylesheet {reference!r}" in result.stderr


def test_a_missing_base_path_reference_fails(tmp_path: Path) -> None:
    index = (
        "<!DOCTYPE html><html><head>"
        '<script type="module" crossorigin src="/proxy/kirocrew/assets/main-ABC.js"></script>'
        '<link rel="stylesheet" href="/proxy/kirocrew/assets/missing.css">'
        "</head></html>"
    )
    result = _run(_wheel(tmp_path, {_INDEX: index, **_ASSETS}))
    assert result.returncode == 1
    assert (
        "references missing local script or stylesheet '/proxy/kirocrew/assets/missing.css'"
        in result.stderr
    )


def test_base_path_and_relative_references_resolve(tmp_path: Path) -> None:
    index = (
        "<!DOCTYPE html><html><head>"
        '<script type="module" crossorigin src="/proxy/kirocrew/assets/main-ABC.js"></script>'
        '<link rel="modulepreload" href="assets/vendor-react-XYZ.js">'
        '<link rel="stylesheet" crossorigin href="/assets/first-load-0.css">'
        "</head></html>"
    )
    result = _run(_wheel(tmp_path, {_INDEX: index, **_ASSETS}))
    assert result.returncode == 0, result.stderr


def test_external_data_and_anchor_references_are_ignored(tmp_path: Path) -> None:
    index = (
        "<!DOCTYPE html><html><head>"
        '<script src="https://cdn.example.test/app.js"></script>'
        '<script src="//cdn.example.test/lib.js"></script>'
        '<link rel="stylesheet" href="https://cdn.example.test/app.css">'
        '<link rel="stylesheet" href="data:text/css,body%7Bcolor:red%7D">'
        '<link rel="modulepreload" href="#boot">'
        '<link rel="icon" href="/missing-icon.png">'
        '</head><body><a href="/assets/missing.js">docs</a></body></html>'
    )
    result = _run(_wheel(tmp_path, {_INDEX: index, _ASSET: "console.log('x')\n"}))
    assert result.returncode == 0, result.stderr


def test_a_dist_directory_with_no_wheel_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "dist").mkdir()
    result = _run(tmp_path / "dist")
    assert result.returncode == 2
    assert "no wheel found" in result.stderr


def _steps(workflow: Path, job: str) -> list[dict]:
    document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    return document["jobs"][job]["steps"]


def _index(steps: list[dict], name: str) -> int:
    for position, step in enumerate(steps):
        if step.get("name") == name:
            return position
    raise AssertionError(f"no step named {name!r}")


def test_fork_release_stages_the_frontend_like_build() -> None:
    fork_steps = _steps(_FORK_RELEASE, "build")
    build_steps = _steps(_BUILD, "build-wheel")
    stage = fork_steps[_index(fork_steps, "Stage frontend into package")]
    expected = build_steps[_index(build_steps, "Stage frontend into package")]
    assert stage["run"] == expected["run"]


def test_fork_release_verifies_the_dashboard_before_publishing() -> None:
    steps = _steps(_FORK_RELEASE, "build")
    frontend = _index(steps, "Build frontend")
    staged = _index(steps, "Stage frontend into package")
    wheel = _index(steps, "Build wheel")
    dashboard = _index(steps, "Verify the wheel ships the dashboard")
    release = _index(steps, "Create GitHub Release")
    assert frontend < staged < wheel < dashboard < release
    assert "scripts/verify_wheel_dashboard.py" in steps[dashboard]["run"]


def test_fork_release_scans_for_internal_hosts_before_publishing() -> None:
    steps = _steps(_FORK_RELEASE, "build")
    dashboard = _index(steps, "Verify the wheel ships the dashboard")
    host_scan = _index(steps, "Verify the build ships no internal host")
    release = _index(steps, "Create GitHub Release")
    assert dashboard < host_scan < release
    assert "scripts/verify_no_internal_host.py" in steps[host_scan]["run"]


@pytest.mark.parametrize("present", ["index", "assets"])
def test_the_workflow_check_fails_when_either_part_is_missing(tmp_path: Path, present: str) -> None:
    members = {_ASSET: "console.log('x')\n"} if present == "index" else {_INDEX: _PLAIN_INDEX}
    result = _run(_wheel(tmp_path, members))
    assert result.returncode == 1
