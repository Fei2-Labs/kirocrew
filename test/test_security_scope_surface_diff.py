"""The security-scope review diff covers the surface the lane measures.

Both lanes resolve ``in_scope`` before they apply the patch-size and empty-patch
refusals. These tests run the real diff-construction shell with a stubbed ``git``
so the extraction, pathspecs and fail-closed ordering are pinned by behavior,
not only by workflow text.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ai_review_workflows_helpers import (
    _bash,
    _child_env,
    _proc_log,
    _script_file,
    _step_by_name,
    _step_script,
    _workflow,
    _write_stub,
)

from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

SAME_REPO = "security-scope-review.yml"
FORK = "fork-security-scope-review.yml"
SAME_DIFF_STEP = "Prefetch the diff as a data file (never applied, never executed)"
FORK_DIFF_STEP = "Fetch authentic diff (data only — never applied to the tree)"
DIFF_STEPS = (
    (SAME_REPO, SAME_DIFF_STEP),
    (FORK, FORK_DIFF_STEP),
)

# Same platform boundary as the sibling shallow-fetch tests in
# test_ai_review_shallow_fetch.py: the lanes themselves run bash on Linux
# runners, and that is where this behavior is covered.
pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None or shutil.which("git") is None,
    reason="runs the lanes' bash steps against a stubbed git; Linux/macOS runners cover it",
)


BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
SURFACE_ENTRIES = ("src/kiro_crew/security/", "scripts/deny_diff.py")


def _lane_text(entries: tuple[str, ...] = SURFACE_ENTRIES) -> str:
    lines = [
        "# SCOPE-SURFACE-BEGIN",
        "surface(",
        *(f"  '{entry}'" for entry in entries),
        "  not-a-quoted-surface-entry",
        ")",
        "# SCOPE-SURFACE-END",
    ]
    return "\n".join(lines) + "\n"


def _write_git_stub(stub_dir: Path) -> None:
    _write_stub(
        stub_dir / "git",
        """{
  printf 'call'
  for arg in "$@"; do
    printf ' <%s>' "$arg"
  done
  printf '\\n'
} >> "$GIT_LOG"
case "${1-}" in
  cat-file|fetch)
    exit 0
    ;;
  diff)
    printf '%s' "${GIT_DIFF_STDOUT:-}"
    exit "${GIT_DIFF_RC:-0}"
    ;;
esac
exit 0
""",
    )


def _run_diff_step(
    tmp_path: Path,
    workflow: str,
    step_name: str,
    *,
    lane_text: str | None = None,
    diff_stdout: str = "patch-body\n",
    diff_rc: str = "0",
    whole_range: str = "false",
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    bash = _bash()
    if bash is None:
        pytest.skip("the workflow diff steps are Bash")
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    _write_git_stub(stub_dir)
    lane = tmp_path / "security-scope-review.yml"
    lane.write_text(lane_text if lane_text is not None else _lane_text(), encoding="utf-8")
    script = _script_file(tmp_path, _step_script(_workflow(workflow), step_name))
    patch = tmp_path / "authentic.patch"
    git_log = tmp_path / "git-calls.log"
    env = {
        "PATH": os.pathsep.join([str(stub_dir), "/usr/local/bin", "/usr/bin", "/bin"]),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "LC_ALL": "C",
        "BASE_SHA": BASE_SHA,
        "HEAD_SHA": HEAD_SHA,
        "UPSTREAM_SYNC_SHA": "",
        "PATCH": str(patch),
        "LANE": str(lane),
        "WHOLE_RANGE": whole_range,
        "GIT_LOG": str(git_log),
        "GIT_DIFF_STDOUT": diff_stdout,
        "GIT_DIFF_RC": diff_rc,
    }
    result = subprocess.run(
        [bash, "-e", script],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=_child_env(env),
        timeout=FALLBACK_TIMEOUT_SECS,
    )
    return result, git_log, patch


def _diff_calls(git_log: Path) -> list[list[str]]:
    if not git_log.exists():
        return []
    calls: list[list[str]] = []
    for line in git_log.read_text(encoding="utf-8").splitlines():
        if line.startswith("call <diff>"):
            calls.append(re.findall(r"<([^>]*)>", line))
    return calls


@pytest.mark.parametrize(("workflow", "step_name"), DIFF_STEPS)
def test_the_review_diff_is_built_from_extracted_surface_pathspecs(
    workflow: str, step_name: str, tmp_path: Path
) -> None:
    result, git_log, patch = _run_diff_step(tmp_path, workflow, step_name)

    assert result.returncode == 0, _proc_log(result)
    calls = _diff_calls(git_log)
    assert len(calls) == 1, git_log.read_text(encoding="utf-8")
    argv = calls[0]
    assert argv[:3] == ["diff", "--no-color", f"{BASE_SHA}...{HEAD_SHA}"]
    separator = argv.index("--")
    assert argv[separator + 1 :] == list(SURFACE_ENTRIES)
    assert patch.read_text(encoding="utf-8") == "patch-body\n"


@pytest.mark.parametrize(("workflow", "step_name"), DIFF_STEPS)
def test_a_label_forced_review_keeps_the_whole_range(
    workflow: str, step_name: str, tmp_path: Path
) -> None:
    result, git_log, patch = _run_diff_step(
        tmp_path,
        workflow,
        step_name,
        lane_text="",
        whole_range="true",
    )

    assert result.returncode == 0, _proc_log(result)
    calls = _diff_calls(git_log)
    assert len(calls) == 1, git_log.read_text(encoding="utf-8")
    argv = calls[0]
    assert argv[-1] == "--"
    assert not any(entry in argv for entry in SURFACE_ENTRIES)
    assert patch.read_text(encoding="utf-8") == "patch-body\n"


@pytest.mark.parametrize(("workflow", "step_name"), DIFF_STEPS)
def test_an_empty_surface_extraction_fails_closed(
    workflow: str, step_name: str, tmp_path: Path
) -> None:
    result, _, patch = _run_diff_step(
        tmp_path,
        workflow,
        step_name,
        lane_text=_lane_text(()),
    )

    assert result.returncode != 0, _proc_log(result)
    assert "extracted 0 surface path(s)" in result.stdout
    assert not patch.exists() or patch.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize(("workflow", "step_name"), DIFF_STEPS)
def test_an_in_scope_empty_surface_diff_fails_closed(
    workflow: str, step_name: str, tmp_path: Path
) -> None:
    result, _, _ = _run_diff_step(tmp_path, workflow, step_name, diff_stdout="")

    assert result.returncode != 0, _proc_log(result)
    assert "empty diff" in result.stdout


@pytest.mark.parametrize(("workflow", "step_name"), DIFF_STEPS)
def test_a_git_diff_failure_fails_closed(workflow: str, step_name: str, tmp_path: Path) -> None:
    result, _, _ = _run_diff_step(tmp_path, workflow, step_name, diff_rc="23")

    assert result.returncode != 0, _proc_log(result)
    assert "could not diff" in result.stdout


def test_every_extraction_uses_the_sentinel_contract() -> None:
    scripts = [
        _step_script(_workflow(FORK), "Resolve review scope"),
        *(_step_script(_workflow(workflow), step) for workflow, step in DIFF_STEPS),
    ]
    for script in scripts:
        assert "surface=()" in script
        assert "while IFS= read -r entry; do" in script
        assert (
            "awk '/SCOPE-SURFACE-BEGIN/ { f = 1; next }" in script
            or 'awk -v begin="$surface_begin" -v end="$surface_end"' in script
        )
        assert (
            '/SCOPE-SURFACE-END/ { f = 0 } f\' "$LANE"' in script
            or "'$0 ~ begin { f = 1; next } $0 ~ end { f = 0 } f'" in script
        )
        assert "sed -nE" in script and "([^']+)" in script
        assert 'if [ "${#surface[@]}" -lt 2 ]; then' in script


def test_the_one_megabyte_cap_is_not_weakened() -> None:
    for workflow, step_name in DIFF_STEPS:
        script = _step_script(_workflow(workflow), step_name)
        assert "-gt 1000000" in script, workflow
        assert "empty diff" in script, workflow


def test_an_out_of_scope_empty_patch_cannot_fail_the_fork_lane() -> None:
    doc = yaml.safe_load(_workflow(FORK))
    steps = doc["jobs"]["generate"]["steps"]
    names = [str(step.get("name") or step.get("uses")) for step in steps]
    head_objects = steps[names.index("Fetch the pull request head objects")]
    scope = steps[names.index("Resolve review scope")]
    diff = steps[names.index(FORK_DIFF_STEP)]

    assert names.index("Fetch the pull request head objects") < names.index("Resolve review scope")
    assert names.index("Resolve review scope") < names.index(FORK_DIFF_STEP)
    assert "git diff" not in str(head_objects.get("run") or "")
    assert "PATCH" not in (head_objects.get("env") or {})
    condition = str(diff.get("if") or "")
    assert "steps.scope.outputs.in_scope == 'true'" in condition
    assert "steps.human_override.outputs.active != 'true'" in condition
    assert "-gt 1000000" in str(diff.get("run") or "")
    assert '[ ! -s "$PATCH" ]' in str(diff.get("run") or "")
    assert scope.get("id") == "scope"


def test_the_scope_resolvers_wire_the_whole_range_escape() -> None:
    same_scope = _step_script(_workflow(SAME_REPO), "Resolve review scope")
    fork_scope = _step_script(_workflow(FORK), "Resolve review scope")
    assert 'echo "whole_range=true" >> "$GITHUB_OUTPUT"' in same_scope
    assert fork_scope.count('echo "whole_range=true" >> "$GITHUB_OUTPUT"') == 2
    for workflow, step_name in DIFF_STEPS:
        step = _step_by_name(workflow, "generate", step_name)
        assert (step.get("env") or {}).get("WHOLE_RANGE") == (
            "${{ steps.scope.outputs.whole_range }}"
        )


def test_the_same_repo_patch_checks_remain_behind_the_scope_gate() -> None:
    step = _step_by_name(SAME_REPO, "generate", "Prefetch the diff as a data file")
    assert "steps.scope.outputs.in_scope == 'true'" in str(step.get("if") or "")
    script = str(step.get("run") or "")
    assert script.index('"${#surface[@]}" -lt 2') < script.index("-gt 1000000")
    assert script.index('"${#surface[@]}" -lt 2') < script.index('[ ! -s "$PATCH" ]')
