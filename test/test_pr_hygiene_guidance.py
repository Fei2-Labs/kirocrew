"""PR Hygiene's green log stays quiet.

Every step has to assemble its `::error::` prefix at runtime. Actions echoes each
`run:` block's source into the log whether that branch executes or not, so a
literal annotation string is printed by passing runs too, where it reads as a real
failure.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "pr-hygiene.yml"


def _hygiene_job() -> dict[str, Any]:
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return document["jobs"]["pr-hygiene"]


class TestTheGreenLogDoesNotImpersonateAFailure:
    def test_no_step_writes_an_annotation_literally(self) -> None:
        # The whole defect: a literal prefix is printed by a passing run too,
        # because Actions renders the script source regardless of what executes.
        offenders = [
            step.get("name")
            for step in _hygiene_job()["steps"]
            if "::error::" in (step.get("run") or "")
        ]
        assert offenders == []

    def test_every_failing_step_still_assembles_a_real_annotation(self) -> None:
        # Removing the literal must not mute the annotation. A step that can fail
        # and has no way to say so is the opposite defect.
        failing = [step for step in _hygiene_job()["steps"] if "exit 1" in (step.get("run") or "")]
        assert failing, "expected pr-hygiene steps that can fail"
        for step in failing:
            assert "err()" in step["run"], f"{step.get('name')} cannot emit an annotation"


class TestTheCommitCountGate:
    """Fork main's two-commit gate is restored, with only the sync exemption narrowed."""

    def _step(self) -> dict[str, Any]:
        steps = _hygiene_job()["steps"]
        (step,) = [step for step in steps if step.get("name") == "Enforce commit count"]
        return step

    def test_the_gate_is_present_before_the_body_checks(self) -> None:
        names = [step.get("name") for step in _hygiene_job()["steps"]]
        assert (
            names.index("Validate PR title (conventional commits)")
            < names.index("Enforce commit count")
            < names.index("Require the PR template sections")
        )

    def test_ordinary_pull_requests_are_still_limited_to_two_commits(self) -> None:
        step = self._step()
        assert "if" not in step, "the exemption lives inside the step, not as a broad workflow skip"
        assert step["env"]["MAX_COMMITS"] == "2"
        assert step["env"]["BASE"] == "${{ github.event.pull_request.base.sha }}"
        assert step["env"]["HEAD"] == "${{ github.event.pull_request.head.sha }}"
        run = step["run"]
        assert 'git rev-list --count "$BASE".."$HEAD"' in run
        assert '[ "$COMMIT_COUNT" -lt 1 ] || [ "$COMMIT_COUNT" -gt "$MAX_COMMITS" ]' in run
        assert "Rebase, do not merge" in run

    def test_the_upstream_sync_exemption_is_narrow_and_precedes_the_count(self) -> None:
        step = self._step()
        assert step["env"]["UPSTREAM_SYNC_SHA"] == "${{ steps.diffbase.outputs.upstream_sha }}"
        run = step["run"]
        assert "merge-not-rebase" in run
        assert "only when the base-owned probe emitted a sync point" in run
        exempt = run.index('if [ -n "$UPSTREAM_SYNC_SHA" ]; then')
        count = run.index('git rev-list --count "$BASE".."$HEAD"')
        assert exempt < count
        assert "commit count not applicable" in run


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None or shutil.which("git") is None,
    reason="executes the workflow shell against real git; Linux/macOS runners cover it",
)
def test_the_commit_count_step_counts_two_as_green_and_sync_as_exempt(tmp_path: Path) -> None:
    """The restored gate is executable behavior, not just a workflow string."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            timeout=FALLBACK_TIMEOUT_SECS,
            text=True,
            encoding="utf-8",
        ).stdout.strip()

    def commit(name: str) -> str:
        (repo / name).write_text(name, encoding="utf-8")
        git("add", name)
        git("commit", "-q", "-m", name)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    git("config", "commit.gpgsign", "false")
    base = commit("base")
    git("switch", "-q", "-c", "topic")
    commit("one")
    head = commit("two")
    step = next(
        step for step in _hygiene_job()["steps"] if step.get("name") == "Enforce commit count"
    )

    def run(upstream_sha: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=repo,
            env={
                **os.environ,
                "BASE": base,
                "HEAD": head,
                "BASE_REF": "main",
                "MAX_COMMITS": "2",
                "UPSTREAM_SYNC_SHA": upstream_sha,
            },
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    res = run()
    assert res.returncode == 0 and "2 of at most 2" in res.stdout, res.stdout + res.stderr
    head = commit("three")
    res = run()
    assert res.returncode == 1 and "has 3" in res.stdout, res.stdout + res.stderr
    res = run("a" * 40)
    assert res.returncode == 0 and "commit count not applicable" in res.stdout, (
        res.stdout + res.stderr
    )
