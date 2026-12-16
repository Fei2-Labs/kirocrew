"""The security-scope review diff covers the surface the lane measures.

The same-repo lane builds that diff in its credential-free ``diff`` job and
``generate`` only downloads it; the fork lane builds it in ``generate`` after
resolving scope. These tests run the real diff-construction shell with stubbed
``git``/builder edges so the extraction, pathspecs and fail-closed ordering are
pinned by behavior, not only by workflow text.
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
SAME_DIFF_STEP = "Build the review diff (base-owned builder, data only)"
SAME_CHECK_STEP = "Refuse an oversized or empty diff"
FORK_DIFF_STEP = "Fetch authentic diff (data only — never applied to the tree)"
FORCED_EXPR = "${{ contains(github.event.pull_request.labels.*.name, 'security-scope-review') }}"

# Same platform boundary as the sibling shallow-fetch tests in
# test_ai_review_shallow_fetch.py: the lanes themselves run bash on Linux
# runners, and that is where this behavior is covered.
pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None or shutil.which("git") is None,
    reason="runs the lanes' bash steps against a stubbed git; Linux/macOS runners cover it",
)


BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
UPSTREAM_SHA = "c" * 40
SURFACE_ENTRIES = ("src/kiro_crew/security/", "scripts/deny_diff.py", "docs/two words/")
# (workflow, diff step, whether the same-repo base builder is present). The
# fork lane has no builder mode; its raw git construction is its production path.
DIFF_CASES = (
    (SAME_REPO, SAME_DIFF_STEP, True),
    (SAME_REPO, SAME_DIFF_STEP, False),
    (FORK, FORK_DIFF_STEP, False),
)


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


def _write_python3_stub(stub_dir: Path) -> None:
    """A deterministic ``python3`` that reaches this interpreter, never a shim."""
    _write_stub(stub_dir / "python3", f'exec "{sys.executable}" "$@"\n')


def _write_fake_builder(path: Path) -> None:
    path.write_text(
        """import os
import sys

with open(os.environ["BUILDER_ARGV"], "w", encoding="utf-8") as handle:
    handle.write("\\n".join(sys.argv[1:]))
rc = int(os.environ.get("GIT_DIFF_RC", "0"))
if rc:
    raise SystemExit(rc)
with open(os.environ["PATCH"], "w", encoding="utf-8") as handle:
    handle.write(os.environ.get("GIT_DIFF_STDOUT", ""))
""",
        encoding="utf-8",
    )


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
sub="${1-}"
if [[ "${1-}" == --attr-source=* ]]; then
  sub="${2-}"
fi
case "$sub" in
  cat-file|fetch)
    exit 0
    ;;
  rev-parse)
    # The base-branch probe falls back to BASE_SHA here. The attribute probe
    # succeeds, selecting the attr-source bootstrap spelling.
    if [[ "${1-}" == --attr-source=* ]]; then exit 0; fi
    exit 1
    ;;
  ls-tree)
    if [ "${BUILDER_PRESENT:-false}" = "true" ]; then
      printf '%s\\n' '.github/scripts/review_diff.py'
    fi
    exit 0
    ;;
  show)
    if [ "${BUILDER_PRESENT:-false}" = "true" ]; then
      cat "$FAKE_BUILDER"
      exit 0
    fi
    exit 1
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
    builder_present: bool = False,
    lane_text: str | None = None,
    write_lane: bool = True,
    diff_stdout: str = "patch-body\n",
    diff_rc: str = "0",
    whole_range: str = "false",
    upstream_sha: str = "",
) -> tuple[subprocess.CompletedProcess[str], Path, Path, Path]:
    bash = _bash()
    if bash is None:
        pytest.skip("the workflow diff steps are Bash")
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    _write_git_stub(stub_dir)
    _write_python3_stub(stub_dir)
    fake_builder = tmp_path / "fake_review_diff.py"
    _write_fake_builder(fake_builder)
    lane = tmp_path / "security-scope-review.yml"
    if write_lane:
        lane.write_text(lane_text if lane_text is not None else _lane_text(), encoding="utf-8")
    script = _script_file(tmp_path, _step_script(_workflow(workflow), step_name))
    patch = tmp_path / "authentic.patch"
    git_log = tmp_path / "git-calls.log"
    builder_argv = tmp_path / "builder-argv.txt"
    env = {
        "PATH": os.pathsep.join([str(stub_dir), "/usr/local/bin", "/usr/bin", "/bin"]),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "LC_ALL": "C",
        "BASE_SHA": BASE_SHA,
        "BASE_REF": "main",
        "HEAD_SHA": HEAD_SHA,
        "UPSTREAM_SYNC_SHA": upstream_sha,
        "PATCH": str(patch),
        "LANE": str(lane),
        "WHOLE_RANGE": whole_range,
        "GIT_LOG": str(git_log),
        "GIT_DIFF_STDOUT": diff_stdout,
        "GIT_DIFF_RC": diff_rc,
        "BUILDER_PRESENT": "true" if builder_present else "false",
        "FAKE_BUILDER": str(fake_builder),
        "BUILDER_ARGV": str(builder_argv),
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
    return result, git_log, patch, builder_argv


def _run_same_repo_check(tmp_path: Path, patch_body: str) -> subprocess.CompletedProcess[str]:
    bash = _bash()
    if bash is None:
        pytest.skip("the workflow diff check is Bash")
    script = _script_file(tmp_path, _step_script(_workflow(SAME_REPO), SAME_CHECK_STEP), "check.sh")
    patch = tmp_path / "authentic.patch"
    patch.write_text(patch_body, encoding="utf-8")
    return subprocess.run(
        [bash, "-e", script],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=_child_env(
            {
                "PATH": os.pathsep.join(["/usr/local/bin", "/usr/bin", "/bin"]),
                "HOME": str(tmp_path),
                "TMPDIR": str(tmp_path),
                "LC_ALL": "C",
                "HEAD_SHA": HEAD_SHA,
                "PATCH": str(patch),
            }
        ),
        timeout=FALLBACK_TIMEOUT_SECS,
    )


def _diff_calls(git_log: Path) -> list[list[str]]:
    if not git_log.exists():
        return []
    calls: list[list[str]] = []
    for line in git_log.read_text(encoding="utf-8").splitlines():
        argv = re.findall(r"<([^>]*)>", line)
        if "diff" in argv:
            calls.append(argv[argv.index("diff") :])
    return calls


def _builder_args(builder_argv: Path) -> list[str]:
    if not builder_argv.exists():
        return []
    return builder_argv.read_text(encoding="utf-8").splitlines()


def _assert_surface_argv(
    workflow: str,
    builder_present: bool,
    git_log: Path,
    builder_argv: Path,
    *,
    expected_range: str,
) -> None:
    if workflow == SAME_REPO and builder_present:
        argv = _builder_args(builder_argv)
        assert argv[:3] == ["--base-commit", BASE_SHA, expected_range]
        separator = argv.index("--")
        assert argv[separator + 1 :] == list(SURFACE_ENTRIES)
        return
    calls = _diff_calls(git_log)
    assert len(calls) == 1, git_log.read_text(encoding="utf-8")
    argv = calls[0]
    assert argv[:3] == ["diff", "--no-color", expected_range]
    separator = argv.index("--")
    assert argv[separator + 1 :] == list(SURFACE_ENTRIES)


@pytest.mark.parametrize(("workflow", "step_name", "builder_present"), DIFF_CASES)
def test_the_review_diff_is_built_from_extracted_surface_pathspecs(
    workflow: str, step_name: str, builder_present: bool, tmp_path: Path
) -> None:
    result, git_log, patch, builder_argv = _run_diff_step(
        tmp_path,
        workflow,
        step_name,
        builder_present=builder_present,
    )

    assert result.returncode == 0, _proc_log(result)
    _assert_surface_argv(
        workflow,
        builder_present,
        git_log,
        builder_argv,
        expected_range=f"{BASE_SHA}...{HEAD_SHA}",
    )
    assert patch.read_text(encoding="utf-8") == "patch-body\n"


@pytest.mark.parametrize("builder_present", (True, False))
def test_the_same_repo_upstream_sync_base_compose_with_the_surface(
    builder_present: bool, tmp_path: Path
) -> None:
    result, git_log, patch, builder_argv = _run_diff_step(
        tmp_path,
        SAME_REPO,
        SAME_DIFF_STEP,
        builder_present=builder_present,
        upstream_sha=UPSTREAM_SHA,
    )

    assert result.returncode == 0, _proc_log(result)
    _assert_surface_argv(
        SAME_REPO,
        builder_present,
        git_log,
        builder_argv,
        expected_range=f"{UPSTREAM_SHA}...{HEAD_SHA}",
    )
    assert patch.read_text(encoding="utf-8") == "patch-body\n"


@pytest.mark.parametrize(("workflow", "step_name", "builder_present"), DIFF_CASES)
def test_a_label_forced_review_keeps_the_whole_range(
    workflow: str, step_name: str, builder_present: bool, tmp_path: Path
) -> None:
    result, git_log, patch, builder_argv = _run_diff_step(
        tmp_path,
        workflow,
        step_name,
        builder_present=builder_present,
        lane_text="",
        whole_range="true",
    )

    assert result.returncode == 0, _proc_log(result)
    if workflow == SAME_REPO and builder_present:
        argv = _builder_args(builder_argv)
        assert argv[-1] == "--"
    else:
        calls = _diff_calls(git_log)
        assert len(calls) == 1, git_log.read_text(encoding="utf-8")
        argv = calls[0]
        assert argv[-1] == "--"
        assert not any(entry in argv for entry in SURFACE_ENTRIES)
    assert patch.read_text(encoding="utf-8") == "patch-body\n"


@pytest.mark.parametrize(("workflow", "step_name", "builder_present"), DIFF_CASES)
def test_an_empty_surface_extraction_fails_closed(
    workflow: str, step_name: str, builder_present: bool, tmp_path: Path
) -> None:
    result, _, patch, _ = _run_diff_step(
        tmp_path,
        workflow,
        step_name,
        builder_present=builder_present,
        lane_text=_lane_text(()),
    )

    assert result.returncode != 0, _proc_log(result)
    assert "extracted 0 surface path(s)" in result.stdout
    assert not patch.exists() or patch.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize(("workflow", "step_name", "builder_present"), DIFF_CASES)
def test_a_missing_or_empty_lane_file_fails_closed(
    workflow: str, step_name: str, builder_present: bool, tmp_path: Path
) -> None:
    # Both unreadable shapes are one refusal: an empty file first, then no file.
    result, _, _, _ = _run_diff_step(
        tmp_path,
        workflow,
        step_name,
        builder_present=builder_present,
        lane_text="",
    )
    assert result.returncode != 0, _proc_log(result)
    assert "missing or empty" in result.stdout

    missing_tmp = tmp_path / "missing-lane"
    missing_tmp.mkdir()
    result, _, _, _ = _run_diff_step(
        missing_tmp,
        workflow,
        step_name,
        builder_present=builder_present,
        write_lane=False,
    )
    assert result.returncode != 0, _proc_log(result)
    assert "missing or empty" in result.stdout


@pytest.mark.parametrize(("workflow", "step_name", "builder_present"), DIFF_CASES)
def test_a_git_diff_failure_fails_closed(
    workflow: str, step_name: str, builder_present: bool, tmp_path: Path
) -> None:
    result, _, _, _ = _run_diff_step(
        tmp_path,
        workflow,
        step_name,
        builder_present=builder_present,
        diff_rc="23",
    )

    assert result.returncode != 0, _proc_log(result)


@pytest.mark.parametrize("builder_present", (True, False))
def test_an_in_scope_empty_surface_diff_fails_where_the_same_repo_lane_reads_it(
    builder_present: bool, tmp_path: Path
) -> None:
    result, _, patch, _ = _run_diff_step(
        tmp_path,
        SAME_REPO,
        SAME_DIFF_STEP,
        builder_present=builder_present,
        diff_stdout="",
    )

    # Stage 0 cannot know whether an unlabelled empty surface patch is simply an
    # out-of-scope pull request. It may therefore upload the empty file; the
    # in-scope-only consumer is the fail-closed boundary.
    assert result.returncode == 0, _proc_log(result)
    assert patch.exists() and patch.read_text(encoding="utf-8") == ""
    check = _run_same_repo_check(tmp_path, "")
    assert check.returncode != 0, _proc_log(check)
    assert "empty diff" in check.stdout


def test_an_in_scope_empty_surface_diff_fails_the_fork_lane_at_construction(
    tmp_path: Path,
) -> None:
    result, _, _, _ = _run_diff_step(tmp_path, FORK, FORK_DIFF_STEP, diff_stdout="")

    assert result.returncode != 0, _proc_log(result)
    assert "empty diff" in result.stdout


def _patch_cap(script: str) -> int:
    """The byte cap a lane's patch step fails closed above (its ``-gt <n>`` test)."""
    match = re.search(r"-gt (\d+) \]", script)
    assert match, "the step carries no patch size cap"
    return int(match.group(1))


#: The cap the upstream same-repo lane carries. The fork lane follows it, so a
#: deliberate upstream change moves both lanes together; this floor only stops a
#: sync from quietly dropping the cap back to something small or removing it.
_PATCH_CAP_FLOOR = 1_000_000


def test_the_same_repo_consumer_still_refuses_an_oversized_patch(tmp_path: Path) -> None:
    cap = _patch_cap(_step_script(_workflow(SAME_REPO), SAME_CHECK_STEP))
    result = _run_same_repo_check(tmp_path, "x" * (cap + 1))

    assert result.returncode != 0, _proc_log(result)
    assert "diff exceeds" in result.stdout


def test_every_extraction_uses_the_sentinel_contract() -> None:
    scripts = [
        _step_script(_workflow(FORK), "Resolve review scope"),
        _step_script(_workflow(FORK), FORK_DIFF_STEP),
        _step_script(_workflow(SAME_REPO), SAME_DIFF_STEP),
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


def test_the_patch_cap_is_not_weakened() -> None:
    same_check = _step_script(_workflow(SAME_REPO), SAME_CHECK_STEP)
    fork_diff = _step_script(_workflow(FORK), FORK_DIFF_STEP)
    assert "empty diff" in same_check
    assert "empty diff" in fork_diff
    # One cap for both lanes, never below the floor.
    assert _patch_cap(same_check) == _patch_cap(fork_diff) >= _PATCH_CAP_FLOOR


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
    assert _patch_cap(str(diff.get("run") or "")) >= _PATCH_CAP_FLOOR
    assert '[ ! -s "$PATCH" ]' in str(diff.get("run") or "")
    assert scope.get("id") == "scope"


def test_the_scope_resolvers_wire_the_whole_range_escape() -> None:
    same_workflow = yaml.safe_load(_workflow(SAME_REPO))
    same_scope = _step_by_name(SAME_REPO, "generate", "Resolve review scope")
    same_build = _step_by_name(SAME_REPO, "diff", "Build the review diff")
    fork_scope = _step_script(_workflow(FORK), "Resolve review scope")
    fork_diff = _step_by_name(FORK, "generate", "Fetch authentic diff")

    # Same-repo jobs share one pull_request event payload, so the first job can
    # read the label without waiting for generate's scope output. Keeping the two
    # expressions byte-identical is what makes the parallel reads one contract.
    assert (same_scope.get("env") or {}).get("FORCED") == FORCED_EXPR
    assert (same_build.get("env") or {}).get("WHOLE_RANGE") == FORCED_EXPR
    assert 'echo "whole_range=true" >> "$GITHUB_OUTPUT"' in str(same_scope.get("run") or "")
    assert fork_scope.count('echo "whole_range=true" >> "$GITHUB_OUTPUT"') == 2
    assert (fork_diff.get("env") or {}).get("WHOLE_RANGE") == (
        "${{ steps.scope.outputs.whole_range }}"
    )
    # The evolved same-repo generate job never constructs the patch: it consumes
    # only the Stage-0 artifact, so it has no WHOLE_RANGE input to consume.
    generate_text = yaml.safe_dump(same_workflow["jobs"]["generate"])
    assert "git diff --no-color" not in generate_text
    assert "WHOLE_RANGE" not in generate_text


def test_the_same_repo_patch_checks_remain_behind_the_scope_gate() -> None:
    download = _step_by_name(SAME_REPO, "generate", "Prefetch the diff the diff job built")
    check = _step_by_name(SAME_REPO, "generate", SAME_CHECK_STEP)
    for step in (download, check):
        condition = str(step.get("if") or "")
        assert "steps.scope.outputs.in_scope == 'true'" in condition
        assert "steps.human_override.outputs.active != 'true'" in condition
    script = str(check.get("run") or "")
    cap_test = f"-gt {_patch_cap(script)} ]"
    assert script.index(cap_test) < script.index('[ ! -s "$PATCH" ]')
