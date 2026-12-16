"""Unit tests for scripts/new_test_stability_scope.py.

Tests filter_stability_scope, the pure function that selects which changed
test files the stability gate should repeat.  No git subprocess is invoked.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from new_test_stability_scope import (  # noqa: E402
    filter_stability_scope,
    narrow_to_fork_written,
    paths_changed_since,
)

# Basic inclusion / exclusion


def test_leaf_test_file_kept():
    assert filter_stability_scope(["test/test_foo.py"], set()) == ["test/test_foo.py"]


def test_conftest_excluded():
    assert filter_stability_scope(["test/conftest.py"], set()) == []


def test_shared_helper_excluded():
    # source_corpus.py does not match test_*.py
    assert filter_stability_scope(["test/source_corpus.py"], set()) == []


def test_data_file_excluded():
    assert filter_stability_scope(["test/windows-expected-failures.txt"], set()) == []


def test_src_file_excluded():
    assert filter_stability_scope(["src/kiro_crew/session.py"], set()) == []


def test_subdirectory_test_excluded():
    # test/workflows/test_foo.py: name portion is "workflows/test_foo.py",
    # which contains a path separator and is not a bare leaf name.
    assert filter_stability_scope(["test/workflows/test_foo.py"], set()) == []


# Corpus gate exclusion


def test_corpus_gate_excluded():
    gates = {"test/test_coverage_omit_contract.py"}
    result = filter_stability_scope(["test/test_coverage_omit_contract.py"], gates)
    assert result == []


def test_non_gate_kept_when_gate_set_non_empty():
    gates = {"test/test_corpus_gate.py"}
    result = filter_stability_scope(["test/test_foo.py"], gates)
    assert result == ["test/test_foo.py"]


# Order and deduplication (order is preserved, list is the input)


def test_order_preserved():
    paths = ["test/test_b.py", "test/test_a.py", "test/test_c.py"]
    assert filter_stability_scope(paths, set()) == paths


def test_empty_inputs():
    assert filter_stability_scope([], set()) == []
    assert filter_stability_scope([], {"test/test_gate.py"}) == []


# Mixed input (src changes + test changes, the non-leaf PR shape)


def test_mixed_pr_diff_keeps_only_test_files():
    paths = [
        "src/kiro_crew/agent.py",
        "test/test_agent.py",
        "test/conftest.py",
        "pyproject.toml",
    ]
    assert filter_stability_scope(paths, set()) == ["test/test_agent.py"]


@pytest.mark.parametrize(
    "path,expected",
    [
        ("test/test_valid.py", True),
        ("test/test_a_b_c.py", True),
        ("test/conftest.py", False),
        ("test/test_.py", False),  # stem must have at least one char after test_
        ("test/test_foo_bar.py", True),
        ("test/test_foo-bar.py", False),  # hyphens not in _LEAF_NAME
    ],
)
def test_leaf_name_pattern(path: str, expected: bool) -> None:
    result = filter_stability_scope([path], set())
    assert bool(result) == expected


def test_a_sync_repeats_only_files_that_differ_from_upstream_too():
    vs_base = ["test/test_a.py", "test/test_b.py", "test/test_c.py"]
    vs_upstream = ["test/test_c.py", "test/test_a.py", "test/test_fork_only.py"]
    assert narrow_to_fork_written(vs_base, vs_upstream) == [
        "test/test_a.py",
        "test/test_c.py",
    ]


def test_the_stability_step_narrows_a_sync_to_the_probed_upstream():
    workflow = (
        Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
    ).read_text(encoding="utf-8")
    step = workflow.split("- name: Select test files to repeat", 1)[1]
    step = step.split("- name:", 1)[0]
    assert "STABILITY_HEAD: ${{ github.event.pull_request.head.sha }}" in step
    assert "bash .github/scripts/code-review-history.sh" in step
    assert "export STABILITY_UPSTREAM" in step


def test_the_upstream_side_diffs_upstream_to_head_even_on_a_merge_commit(monkeypatch):
    import new_test_stability_scope as scope

    calls = []

    def fake_git(*args):
        calls.append(args)
        return "test/test_a.py\0test/test_b.py\0"

    monkeypatch.setattr(scope, "_git_strict", fake_git)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert paths_changed_since("abc123") == ["test/test_a.py", "test/test_b.py"]
    assert calls == [("diff", "--name-only", "-z", "--diff-filter=d", "abc123", "HEAD")]
