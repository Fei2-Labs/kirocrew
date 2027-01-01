"""Ratchet: a change may not add a bare by-name rename to a product or test file.

On Windows a rename onto a file fails with ``PermissionError`` (WinError 5 / 32) while
any other handle is open on either path: an AV scanner, the search indexer, a reader
in another thread. A bare ``os.replace`` then loses the write on the first fault, so
writers rename through ``atomic_write.replace_with_retry`` (or ``rename_with_retry``
for a move that must never overwrite). A test is a writer too: a fixture file it
rewrites after the code under test read it is what a scanner holds next.

This module counts, per product file under ``src/`` and per file under ``test/``,
the calls that rename by name and do not
retry: ``os.replace(a, b)``, ``os.rename(a, b)``, and the one-argument
``path.replace(b)`` / ``path.rename(b)``. A rename through ``src_dir_fd`` /
``dst_dir_fd`` is POSIX-only and not counted. The tree already holds many; each file a
change touches is held to its count at the merge-base.

* A file's count may not rise; a new file starts at 0, a deleted file passes.
* A rename moved with its function from another file in the same change is not new.
* A rename that is safe bare (a directory staged under a fresh name, a path no other
  process can know yet) carries ``# rename-ok: <reason>`` on its line.

``test_windows_replace_retry_sweep.py`` checks the writers already converted; this one
stops a new bare rename landing beside them. The flake-pattern ratchet's K23 covers
the reader side of the same race. A test that stands in for a foreign writer racing
the code keeps its bare rename with ``# rename-ok: <reason>``.
"""

from __future__ import annotations

import ast
import os
import re
import warnings
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

import pytest
from source_corpus import repo_root
from test_flake_pattern_ratchet import (
    _drop_ambient_git,
    _is_python_test_file,
    _moved_into,
    _run_git,
    ratchet_scope,
)
from test_ratchet_scope import assert_fixture_ignores_ambient_git

#: Env var that forces an explicit base, as ``FLAKE_RATCHET_BASE`` does for its ratchet.
BASE_ENV = "RENAME_RATCHET_BASE"
#: A ``rename-ok`` reason shorter than this is not a reason.
MIN_REASON_CHARS = 10
_RENAME_OK = re.compile(r"#\s*rename-ok:\s*(?P<reason>\S.*?)\s*$")
_RENAMES = frozenset({"replace", "rename"})
#: ``(class, enclosing function text)``: the shape the flake-pattern ratchet's move rule reads.
_Site = tuple[str, str]


def _counted(rel: str) -> bool:
    if not rel.endswith(".py"):
        return False
    if rel.startswith("test/"):
        return True
    return rel.startswith("src/") and not _is_python_test_file(rel)


def _rename_ok(line: str) -> bool:
    found = _RENAME_OK.search(line)
    return bool(found and len(found["reason"]) >= MIN_REASON_CHARS)


def is_bare_rename(node: ast.Call) -> bool:
    """``os.replace(a, b)`` / ``os.rename(a, b)``, or ``p.replace(b)`` / ``p.rename(b)``."""
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr not in _RENAMES:
        return False
    if any(kw.arg in {"src_dir_fd", "dst_dir_fd"} for kw in node.keywords):
        return False
    owner = func.value
    if isinstance(owner, ast.Name) and owner.id == "dataclasses":
        return False
    if (isinstance(owner, ast.Name) and owner.id == "os") or (
        isinstance(owner, ast.Attribute) and owner.attr == "os"
    ):
        return len(node.args) == 2
    # One positional and no keyword: a Path method, not ``str.replace(old, new)``
    # or ``datetime.replace(tzinfo=...)``.
    return len(node.args) == 1 and not node.keywords


def _findings(source: str) -> Iterable[tuple[_Site, bool]]:
    """``(site identity, excused by rename-ok)`` per bare rename: the identity is the
    enclosing function's unparsed text, so a site that moves with its function keeps it."""
    if "replace" not in source and "rename" not in source:
        return
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return
    lines = source.splitlines()
    stack: list[tuple[ast.AST, ast.AST | None]] = [(tree, None)]
    while stack:
        node, function = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node
        if isinstance(node, ast.Call) and is_bare_rename(node):
            span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
            excused = any(_rename_ok(lines[n - 1]) for n in span if 0 < n <= len(lines))
            yield ("bare-rename", ast.unparse(function or node)), excused
        stack.extend((child, function) for child in ast.iter_child_nodes(node))


def sites(source: str) -> tuple[Counter[_Site], Counter[_Site]]:
    """``(counted, present)``: identity -> count, without and with the excused lines."""
    counted: Counter[_Site] = Counter()
    present: Counter[_Site] = Counter()
    for site, ok in _findings(source):
        present[site] += 1
        if not ok:
            counted[site] += 1
    return counted, present


def count(source: str) -> int:
    return sum(sites(source)[0].values())


def _sites_at(
    root: Path,
    base: str | None,
    rel: str | None,
    base_texts: dict[str, str | None] | None = None,
) -> tuple[Counter[_Site], Counter[_Site]]:
    if rel is None or not rel.endswith(".py"):
        return Counter(), Counter()
    if base is not None:
        # Fork: read from the one batch read when the caller made it
        # (.fork-sync.yml flake-ratchet-batch-base-reads).
        if base_texts is not None and rel in base_texts:
            text = base_texts[rel]
        else:
            text = ratchet_scope.show_at(base, rel, cwd=root)
    else:
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = None
    return sites(text) if text is not None else (Counter(), Counter())


def change_risen(root: Path, base: str) -> dict[str, tuple[int, int]]:
    """``path -> (count now, count allowed)`` for every file this change raises."""
    paths: list[str | None] = []
    befores: list[Counter[_Site]] = []
    nows: list[Counter[_Site]] = []
    gones: list[Counter[_Site]] = []
    pairs = ratchet_scope.change_files(base, cwd=root)
    olds = [old for old, _new in pairs if old is not None and old.endswith(".py")]
    base_texts = ratchet_scope.show_many_at(base, olds, cwd=root)
    for old, new in sorted(pairs, key=lambda pair: str(pair[1] or pair[0])):
        before, _ = _sites_at(root, base, old, base_texts)
        now, now_present = _sites_at(root, None, new)
        if old is not None and not _counted(old) and (new is None or not _counted(new)):
            # An uncounted file holds no count of its own; it only lends the sites
            # it gave up, so a function moved out of an app's own tests keeps them
            # and one it still holds lends nothing.
            before, now, now_present = before - now_present, Counter(), Counter()
        elif new is not None and not _counted(new):
            now = Counter()
        paths.append(new)
        befores.append(before)
        nows.append(now)
        gones.append(before - now_present)
    was = [sum(before.values()) for before in befores]
    total = [sum(now.values()) for now in nows]
    unforgiven = _moved_into(
        [max(0, w - c) for w, c in zip(was, total)],
        gones,
        [now - before for before, now in zip(befores, nows)],
        [max(0, c - w) if path is not None else 0 for path, w, c in zip(paths, was, total)],
    )
    return {
        path: (c, c - excess)
        for path, c, excess in zip(paths, total, unforgiven)
        if path is not None and excess > 0
    }


#: Set workflow-wide in ci.yml and python-next.yml: the whole-tree scan below is
#: enforced by Fast Gate's "Flake Pattern Ratchet" job, step "Run the bare-rename
#: ratchet against this change's base" (.fork-sync.yml
#: bare-rename-scan-owned-by-fast-gate). Only that one test reads it.
COVERED_BY_FAST_GATE_ENV = "KIROCREW_BARE_RENAME_RATCHET_COVERED_BY_FAST_GATE"
#: The upstream sync point a fork-sync pull request merges, named by Fast Gate from
#: ``code-review-history.sh``'s ``upstream_sha``. Unset on an ordinary change.
UPSTREAM_ENV = "RENAME_RATCHET_UPSTREAM"


def _not_inherited(
    risen: dict[str, tuple[int, int]], base: str, upstream: str, root: Path
) -> dict[str, tuple[int, int]]:
    """*risen* without the sites the upstream sync point itself carried.

    Fork: a sync merges upstream's history, and a rename upstream wrote is not one
    this change added. Each site is matched by its identity (``sites``: its kind and
    the enclosing function's source), so only upstream's own lines are excused: a
    rename the fork wrote stays counted, in a file upstream also changed and in the
    merge itself. A file stays while any of its sites is in neither the base nor the
    sync point. ``pytest.fail`` when the sync point cannot be read, never a quiet
    fallback to the base alone.
    """
    if not risen:
        return risen
    if not ratchet_scope._readable(upstream, cwd=root):
        pytest.fail(f"{UPSTREAM_ENV}={upstream} is not readable here; the sync point is missing")
    paths = sorted(risen)
    up = ratchet_scope.show_many_at(upstream, paths, cwd=root)
    before = ratchet_scope.show_many_at(base, paths, cwd=root)
    kept = {}
    for path in paths:
        try:
            now_text = (root / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            kept[path] = risen[path]
            continue
        allowed = sites(before[path] or "")[0] | sites(up[path] or "")[0]
        if sites(now_text)[0] - allowed:
            kept[path] = risen[path]
    return kept


def test_no_changed_product_or_test_file_gains_a_bare_rename() -> None:
    if os.environ.get(COVERED_BY_FAST_GATE_ENV) == "1":
        pytest.skip(
            "the whole-tree bare-rename scan is enforced by Fast Gate's 'Flake Pattern "
            "Ratchet' job (step 'Run the bare-rename ratchet against this change's base'), "
            f"which resolves the upstream sync point; {COVERED_BY_FAST_GATE_ENV}=1 here"
        )
    root = repo_root()
    base, how = ratchet_scope.change_merge_base(BASE_ENV, cwd=root)
    if base is None:
        warnings.warn(f"bare-rename ratchet compared nothing: {how}", UserWarning, stacklevel=1)
        return
    upstream = os.environ.get(UPSTREAM_ENV, "")
    print(f"compared with {base} ({how})" + (f", inheriting {upstream}" if upstream else ""))
    risen = change_risen(root, base)
    if upstream:
        risen = _not_inherited(risen, base, upstream, root)
    detail = "\n".join(
        f"  {path}: {now} > {allowed}" for path, (now, allowed) in sorted(risen.items())
    )
    assert not risen, (
        "this change adds a bare by-name rename to a product or test file; on Windows it loses the "
        "write to any handle held on either path (WinError 5 / 32). Rename through "
        "kiro_crew.atomic_write.replace_with_retry (or rename_with_retry), or carry "
        f"`# rename-ok: <reason>` on its line. Counts against {base[:12]} ({how}):\n{detail}"
    )


# -- the detector counts what it says, and only that --------------------------------

_POSITIVES = (
    "import os\ndef f(a, b):\n    os.replace(a, b)\n",
    "import os\ndef f(a, b):\n    os.rename(a, b)\n",
    "def f(tmp, path):\n    tmp.replace(path)\n",
    "def f(tmp, path):\n    tmp.rename(path)\n",
    "def f(a, b):\n    self.os.replace(a, b)\n",
)
_NEAR_MISSES = (
    "def f(s):\n    return s.replace('a', 'b')\n",
    "def f(d):\n    return d.replace(tzinfo=None)\n",
    "import dataclasses\ndef f(x):\n    return dataclasses.replace(x)\n",
    "import os\ndef f(a, b, fd):\n    os.replace(a, b, src_dir_fd=fd, dst_dir_fd=fd)\n",
    "from kiro_crew.atomic_write import replace_with_retry\ndef f(a, b):\n"
    "    replace_with_retry(a, b)\n",
    "import os\ndef f(a, b):\n    os.replace(a, b)  # rename-ok: staged under a fresh uuid name\n",
)


@pytest.mark.parametrize("source", _POSITIVES)
def test_a_bare_rename_is_counted(source: str) -> None:
    assert count(source) == 1


@pytest.mark.parametrize("source", _NEAR_MISSES)
def test_a_retried_or_excused_or_non_path_call_is_not_counted(source: str) -> None:
    assert count(source) == 0


def test_a_rename_ok_needs_a_reason() -> None:
    assert count("import os\ndef f(a, b):\n    os.replace(a, b)  # rename-ok: tmp\n") == 1


def test_product_files_under_src_and_files_under_test_are_counted() -> None:
    assert _counted("src/kiro_crew/eval/tasks.py")
    assert not _counted("src/kiro_crew/apps/builtins/x/tests/test_a.py")
    assert _counted("test/test_a.py")
    assert _counted("test/helpers_a.py")
    assert not _counted("test/fixtures/a.json")
    assert not _counted("scripts/a.py")


# -- the change in front of the ratchet ----------------------------------------------

_WRITER = "import os\ndef write_{name}(tmp, path):\n    os.replace(tmp, path)\n"
_SAFE = (
    "from kiro_crew.atomic_write import replace_with_retry\n"
    "def write(tmp, path):\n    replace_with_retry(tmp, path)\n"
)


@pytest.fixture
def git_repo(tmp_path, monkeypatch):
    """A repo whose ``main`` holds a product file with one bare rename, on a branch."""
    _drop_ambient_git(monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GITHUB_BASE_REF", "GITHUB_EVENT_NAME", BASE_ENV):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "repo"
    (root / "src" / "kiro_crew").mkdir(parents=True)
    (root / "src" / "kiro_crew" / "a.py").write_text(_WRITER.format(name="a"), encoding="utf-8")
    (root / "src" / "kiro_crew" / "b.py").write_text(_SAFE, encoding="utf-8")
    _run_git(root, "init", "-q")
    _run_git(root, "checkout", "-q", "-b", "main")
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-q", "-m", "base")
    _run_git(root, "checkout", "-q", "-b", "change")
    return root


def _base(root: Path) -> str:
    base, how = ratchet_scope.change_merge_base(BASE_ENV, cwd=root, env={})
    assert base is not None, how
    return base


def test_the_git_fixture_ignores_ambient_git_state(request, monkeypatch, tmp_path) -> None:
    assert_fixture_ignores_ambient_git(request, monkeypatch, tmp_path, "git_repo")


def test_a_new_bare_rename_in_a_changed_file_is_named(git_repo) -> None:
    (git_repo / "src" / "kiro_crew" / "b.py").write_text(_WRITER.format(name="b"), encoding="utf-8")
    assert change_risen(git_repo, _base(git_repo)) == {"src/kiro_crew/b.py": (1, 0)}


def test_a_new_bare_rename_in_a_test_file_is_named(git_repo) -> None:
    (git_repo / "test").mkdir()
    (git_repo / "test" / "test_x.py").write_text(_WRITER.format(name="x"), encoding="utf-8")
    assert change_risen(git_repo, _base(git_repo)) == {"test/test_x.py": (1, 0)}


def test_a_site_moved_out_of_an_uncounted_file_is_not_new(git_repo) -> None:
    app_tests = git_repo / "src" / "kiro_crew" / "apps" / "x" / "tests"
    app_tests.mkdir(parents=True)
    (app_tests / "test_a.py").write_text(_WRITER.format(name="m"), encoding="utf-8")
    _run_git(git_repo, "checkout", "-q", "main")
    _run_git(git_repo, "add", "-A")
    _run_git(git_repo, "commit", "-q", "-m", "app test on main")
    _run_git(git_repo, "checkout", "-q", "-b", "move")
    (app_tests / "test_a.py").write_text("X = 1\n", encoding="utf-8")
    (git_repo / "test").mkdir()
    (git_repo / "test" / "helpers_m.py").write_text(_WRITER.format(name="m"), encoding="utf-8")
    assert change_risen(git_repo, _base(git_repo)) == {}


def test_a_site_copied_out_of_an_uncounted_file_is_new(git_repo) -> None:
    scripts = git_repo / "scripts"
    scripts.mkdir()
    (scripts / "tool.py").write_text(_WRITER.format(name="m"), encoding="utf-8")
    _run_git(git_repo, "checkout", "-q", "main")
    _run_git(git_repo, "add", "-A")
    _run_git(git_repo, "commit", "-q", "-m", "script on main")
    _run_git(git_repo, "checkout", "-q", "-b", "copy")
    (scripts / "tool.py").write_text(_WRITER.format(name="m") + "\nX = 1\n", encoding="utf-8")
    (git_repo / "test").mkdir()
    (git_repo / "test" / "helpers_m.py").write_text(_WRITER.format(name="m"), encoding="utf-8")
    assert change_risen(git_repo, _base(git_repo)) == {"test/helpers_m.py": (1, 0)}


def test_a_legacy_site_and_a_converted_one_keep_the_change_green(git_repo) -> None:
    (git_repo / "src" / "kiro_crew" / "b.py").write_text(_SAFE + "\n# edited\n", encoding="utf-8")
    assert change_risen(git_repo, _base(git_repo)) == {}
    (git_repo / "src" / "kiro_crew" / "a.py").write_text(_SAFE, encoding="utf-8")
    assert change_risen(git_repo, _base(git_repo)) == {}


def test_a_site_moved_with_its_function_is_not_new(git_repo) -> None:
    (git_repo / "src" / "kiro_crew" / "a.py").write_text("X = 1\n", encoding="utf-8")
    (git_repo / "src" / "kiro_crew" / "c.py").write_text(_WRITER.format(name="a"), encoding="utf-8")
    assert change_risen(git_repo, _base(git_repo)) == {}
    (git_repo / "src" / "kiro_crew" / "c.py").write_text(
        _WRITER.format(name="a") + _WRITER.format(name="c").replace("import os\n", ""),
        encoding="utf-8",
    )
    assert change_risen(git_repo, _base(git_repo)) == {"src/kiro_crew/c.py": (2, 1)}


def _push_base(root: Path, before: str, *, forced: bool = False) -> tuple[str, str]:
    """The base Fast Gate's push run resolves, from the env its step sets."""
    env = {
        "GITHUB_EVENT_NAME": "push",
        "RATCHET_PUSH_BEFORE": before,
        "RATCHET_PUSH_FORCED": "true" if forced else "false",
    }
    base, how = ratchet_scope.change_merge_base(BASE_ENV, cwd=root, env=env)
    assert base is not None, how
    return base, how


def _commit_all(root: Path, message: str) -> str:
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-q", "-m", message)
    return _run_git(root, "rev-parse", "HEAD")


def test_a_push_of_two_commits_is_judged_from_the_commit_before_the_push(git_repo) -> None:
    before = _run_git(git_repo, "rev-parse", "HEAD")
    (git_repo / "src" / "kiro_crew" / "b.py").write_text(_WRITER.format(name="b"), encoding="utf-8")
    _commit_all(git_repo, "adds a bare rename")
    (git_repo / "notes.txt").write_text("later\n", encoding="utf-8")
    _commit_all(git_repo, "an unrelated commit on top")
    # The last commit alone carries no rename: the first parent misses it.
    assert change_risen(git_repo, _run_git(git_repo, "rev-parse", "HEAD^")) == {}
    base, how = _push_base(git_repo, before)
    assert base == before and "before this push" in how
    assert change_risen(git_repo, base) == {"src/kiro_crew/b.py": (1, 0)}


def test_an_ordinary_merge_push_is_judged_from_the_commit_before_it(git_repo) -> None:
    (git_repo / "src" / "kiro_crew" / "b.py").write_text(_WRITER.format(name="b"), encoding="utf-8")
    _commit_all(git_repo, "adds a bare rename")
    _run_git(git_repo, "checkout", "-q", "main")
    before = _run_git(git_repo, "rev-parse", "HEAD")
    _run_git(git_repo, "merge", "-q", "--no-ff", "-m", "merge change", "change")
    assert _run_git(git_repo, "rev-parse", "HEAD^1") == before
    base, _how = _push_base(git_repo, before)
    assert base == before
    assert change_risen(git_repo, base) == {"src/kiro_crew/b.py": (1, 0)}


def test_a_new_branch_push_keeps_the_first_parent(git_repo) -> None:
    (git_repo / "src" / "kiro_crew" / "b.py").write_text(_WRITER.format(name="b"), encoding="utf-8")
    _commit_all(git_repo, "adds a bare rename")
    parent = _run_git(git_repo, "rev-parse", "HEAD^")
    base, how = _push_base(git_repo, "0" * 40)
    assert base == parent and "first parent" in how and "new branch" in how
    assert change_risen(git_repo, base) == {"src/kiro_crew/b.py": (1, 0)}


def test_a_force_push_keeps_the_first_parent(git_repo) -> None:
    (git_repo / "notes.txt").write_text("old\n", encoding="utf-8")
    replaced = _commit_all(git_repo, "the tip the force push replaces")
    _run_git(git_repo, "reset", "-q", "--hard", "HEAD^")
    (git_repo / "src" / "kiro_crew" / "b.py").write_text(_WRITER.format(name="b"), encoding="utf-8")
    _commit_all(git_repo, "adds a bare rename")
    parent = _run_git(git_repo, "rev-parse", "HEAD^")
    # The replaced tip is still readable, and is not this push's history.
    base, how = _push_base(git_repo, replaced, forced=True)
    assert base == parent and "force push" in how
    assert change_risen(git_repo, base) == {"src/kiro_crew/b.py": (1, 0)}


def test_an_unreadable_pre_push_commit_keeps_the_first_parent(git_repo) -> None:
    (git_repo / "src" / "kiro_crew" / "b.py").write_text(_WRITER.format(name="b"), encoding="utf-8")
    _commit_all(git_repo, "adds a bare rename")
    base, how = _push_base(git_repo, "1" * 40)
    assert base == _run_git(git_repo, "rev-parse", "HEAD^") and "not readable" in how


def _synced(git_repo: Path) -> str:
    """Merge an upstream branch that wrote one bare rename; return its commit."""
    _run_git(git_repo, "checkout", "-q", "-b", "upstream", "main")
    (git_repo / "test").mkdir()
    (git_repo / "test" / "test_up.py").write_text(_WRITER.format(name="up"), encoding="utf-8")
    _run_git(git_repo, "add", "-A")
    _run_git(git_repo, "commit", "-q", "-m", "upstream")
    upstream = _run_git(git_repo, "rev-parse", "HEAD")
    _run_git(git_repo, "checkout", "-q", "change")
    _run_git(git_repo, "merge", "-q", "--no-edit", "upstream")
    return upstream


def test_a_rename_inherited_from_the_sync_point_is_not_this_changes(git_repo) -> None:
    upstream = _synced(git_repo)
    base = _base(git_repo)
    risen = change_risen(git_repo, base)
    assert risen == {"test/test_up.py": (1, 0)}
    assert _not_inherited(risen, base, upstream, git_repo) == {}


def test_a_fork_rename_beside_upstreams_stays_red(git_repo) -> None:
    upstream = _synced(git_repo)
    extra = _WRITER.format(name="fork").replace("import os\n", "")
    (git_repo / "test" / "test_up.py").write_text(
        _WRITER.format(name="up") + extra, encoding="utf-8"
    )
    base = _base(git_repo)
    assert _not_inherited(change_risen(git_repo, base), base, upstream, git_repo) == {
        "test/test_up.py": (2, 0)
    }


def test_a_rename_rewritten_in_the_merge_itself_stays_red(git_repo) -> None:
    """Same count as upstream, but the merge changed the line's function: not upstream's."""
    upstream = _synced(git_repo)
    (git_repo / "test" / "test_up.py").write_text(
        _WRITER.format(name="up").replace("tmp, path", "src, dst"), encoding="utf-8"
    )
    _run_git(git_repo, "commit", "-q", "-a", "--amend", "--no-edit")
    base = _base(git_repo)
    risen = change_risen(git_repo, base)
    assert _not_inherited(risen, base, upstream, git_repo) == risen != {}


def test_a_missing_sync_point_is_red(git_repo) -> None:
    _synced(git_repo)
    base = _base(git_repo)
    with pytest.raises(pytest.fail.Exception, match="sync point is missing"):
        _not_inherited(change_risen(git_repo, base), base, "0" * 40, git_repo)


def test_the_scan_skips_only_when_fast_gate_owns_it(monkeypatch) -> None:
    monkeypatch.setenv(COVERED_BY_FAST_GATE_ENV, "1")
    with pytest.raises(pytest.skip.Exception, match="Fast Gate's 'Flake Pattern Ratchet' job"):
        test_no_changed_product_or_test_file_gains_a_bare_rename()
    # Any other value, or none, scans: a local run is never skipped.
    monkeypatch.setattr(ratchet_scope, "change_merge_base", lambda *a, **k: (None, "no base"))
    for value in ("0", "", "true"):
        monkeypatch.setenv(COVERED_BY_FAST_GATE_ENV, value)
        with pytest.warns(UserWarning, match="compared nothing"):
            test_no_changed_product_or_test_file_gains_a_bare_rename()
    monkeypatch.delenv(COVERED_BY_FAST_GATE_ENV)
    with pytest.warns(UserWarning, match="compared nothing"):
        test_no_changed_product_or_test_file_gains_a_bare_rename()


def test_only_the_whole_tree_scan_reads_the_fast_gate_variable() -> None:
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    readers = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name != "test_only_the_whole_tree_scan_reads_the_fast_gate_variable"
        and node.name
        not in (
            "test_the_scan_skips_only_when_fast_gate_owns_it",
            "test_fast_gate_runs_the_whole_scan_and_fails_closed",
        )
        and any(
            isinstance(n, ast.Name) and n.id == "COVERED_BY_FAST_GATE_ENV" for n in ast.walk(node)
        )
    }
    assert readers == {"test_no_changed_product_or_test_file_gains_a_bare_rename"}


def test_fast_gate_runs_the_whole_scan_and_fails_closed() -> None:
    """Fork: the shard skip is honest only while Fast Gate runs the scan, never skips
    it there, and reddens on a missing sync point or a scan that compared nothing."""
    import yaml

    workflows = repo_root() / ".github" / "workflows"
    gate = yaml.safe_load((workflows / "fast-gate.yml").read_text(encoding="utf-8"))
    job = gate["jobs"]["flake-pattern-ratchet"]
    assert job["name"] == "Flake Pattern Ratchet"
    (step,) = [
        s
        for s in job["steps"]
        if s.get("name") == "Run the bare-rename ratchet against this change's base"
    ]
    assert "if" not in step
    assert step["env"]["UPSTREAM_SHA"] == "${{ steps.diffbase.outputs.upstream_sha }}"
    assert step["env"]["UPSTREAM_MOVED"] == "${{ steps.diffbase.outputs.upstream_moved }}"
    run = step["run"]
    assert f"unset {COVERED_BY_FAST_GATE_ENV}" in run
    assert f'export {UPSTREAM_ENV}="$UPSTREAM_SHA"' in run
    assert (
        "test_bare_rename_ratchet.py::test_no_changed_product_or_test_file_gains_a_bare_rename"
        in run
    )
    assert run.count("exit 1") == 3
    assert 'grep -q "compared nothing"' in run
    for name in ("ci.yml", "python-next.yml"):
        env = yaml.safe_load((workflows / name).read_text(encoding="utf-8"))["env"]
        assert env[COVERED_BY_FAST_GATE_ENV] == "1", name
    assert COVERED_BY_FAST_GATE_ENV not in gate.get("env", {})
    # Fork: the push of a merged sync names its sync point too, before the
    # unprivileged boundary, and only a named one reaches the scan.
    (push,) = [s for s in job["steps"] if s.get("id") == "pushsync"]
    assert push["if"] == "github.event_name == 'push'"
    assert "push-sync-point.sh" in push["run"]
    names = [s.get("name") or s.get("uses", "") for s in job["steps"]]
    assert names.index(push["name"]) < next(i for i, n in enumerate(names) if "run-as-runner" in n)
    assert step["env"]["PUSH_UPSTREAM_SHA"] == "${{ steps.pushsync.outputs.upstream_sha }}"
    assert 'export RENAME_RATCHET_UPSTREAM="$PUSH_UPSTREAM_SHA"' in run
    # A push is judged from the commit before it, which the privileged step fetches;
    # the flake ratchet shares the resolver and gets the same base.
    (flake,) = [
        s
        for s in job["steps"]
        if s.get("name") == "Run the flake-pattern ratchet against this change's base"
    ]
    for scan in (step, flake):
        assert scan["env"]["RATCHET_PUSH_BEFORE"] == "${{ github.event.before }}"
        assert scan["env"]["RATCHET_PUSH_FORCED"] == "${{ github.event.forced }}"
    assert push["env"]["FORCED"] == "${{ github.event.forced }}"
    assert 'git fetch --no-tags --depth=1 origin "$BEFORE"' in push["run"]
