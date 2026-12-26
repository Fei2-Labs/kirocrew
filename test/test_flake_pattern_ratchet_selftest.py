"""The flake-pattern ratchet's self-tests: the detectors' cases and the verdict's.

Split out of ``test_flake_pattern_ratchet.py`` for the 2,000-line file cap. That
module keeps the machinery, the gate (``test_no_changed_file_gains_a_flaky_shape``)
and the burn-down ``main()``; everything proving the machinery does what it says
lives here — the detectors' positive, negative and mutation cases, the pinned
semgrep engine's model, and the merge-base and move-semantics cases. fast-gate.yml's
flake-pattern-ratchet job runs both modules as its self-test before the gate.
"""

from __future__ import annotations

import ast
import os
import re
from collections import Counter
from pathlib import Path

import pytest
import yaml
from flake_pattern_elapsed_floor import K26_CASES
from flake_pattern_js_detectors import JS_DETECTORS
from flake_pattern_k8 import K8_CASES
from flake_pattern_log_capture import K25_CASES
from flake_pattern_module_eviction import K5_CASES
from flake_pattern_read_after_exists import K23_CASES
from flake_pattern_registry_pin import J7_CASES, K22_CASES
from flake_pattern_shared_total import K21_CASES, K21_FIXTURE_WALK
from flake_pattern_silent_park import K24_CASES
from source_corpus import repo_root
from test_flake_pattern_ratchet import (
    _READS_SOURCE,
    BASE_ENV,
    PY_DETECTORS,
    PY_TRIGGERS,
    SEMGREP_MAX_TARGET_BYTES,
    _drop_ambient_git,
    _is_js_test_file,
    _is_python_test_file,
    _Module,
    _run_git,
    change_risen,
    count_js,
    count_python,
    merge_base,
    semgrep_cannot_read,
)
from test_ratchet_scope import assert_fixture_ignores_ambient_git

pytestmark = pytest.mark.xdist_group(name="tree_scan_flake_ratchet")


# ── the detectors find what they say, and only that ───────────────────

#: class -> (snippets the detector must count once each, a near miss it must not count).
PY_CASES: dict[str, tuple[tuple[str, ...], str]] = {
    "K3-stdlib-clock-patch": (
        (
            "import asyncio\ndef test_x(monkeypatch):\n    monkeypatch.setattr(asyncio, 'sleep', f)\n",
            "def test_x():\n    with patch('kiro_crew.providers.acp.asyncio.sleep', new=f):\n"
            "        pass\n",
            "import datetime\ndef test_x(monkeypatch):\n"
            "    monkeypatch.setattr(datetime, 'datetime', Frozen)\n",
            "def test_x(monkeypatch):\n    monkeypatch.setattr(subject.asyncio, 'sleep', f)\n",
            "def test_x(monkeypatch):\n"
            "    monkeypatch.setattr('kiro_crew.acp.client.datetime.datetime', Frozen)\n",
            "import asyncio\nfrom unittest import mock\ndef test_x():\n"
            "    with mock.patch.object(asyncio, 'sleep', f):\n        pass\n",
        ),
        # The right seam, a non-clock attribute, and the shapes the time rule refuses.
        "import os\nimport time\nimport time as _t\nimport unittest.mock\n"
        "from unittest import mock\ndef test_x(monkeypatch):\n"
        "    monkeypatch.setattr(subject, 'time', fake)\n    monkeypatch.setattr(os, 'getcwd', f)\n"
        "    monkeypatch.setattr('time.tzname', t)\n    monkeypatch.setattr(time, 'monotonic', f)\n"
        "    monkeypatch.setattr(_t, 'sleep', f)\n    monkeypatch.setattr('time.time', f)\n"
        "    monkeypatch.setattr(subject.time, 'monotonic', f)\n"
        "    monkeypatch.setattr('kiro_crew.acp.client.time.monotonic', f)\n"
        "    monkeypatch.setattr('kiro_crew.acp.client.time', fake)\n"
        "    with patch('time.sleep'), patch.object(time, 'monotonic', f):\n        pass\n"
        "    with mock.patch.object(_t, 'time', f), unittest.mock.patch('time.sleep'):\n"
        "        pass\n"
        "    with mock.patch('kiro_crew.cron.time.time'), patch.object(subject.time, 'sleep'):\n"
        "        pass\n",
    ),
    "K5-sys-modules-eviction": K5_CASES,
    "K6-raw-environ-write": (
        ("import os\ndef test_x():\n    os.environ['A'] = '1'\n",),
        "import os\ndef test_x(monkeypatch):\n    monkeypatch.setenv('A', '1')\n    x = os.environ['A']\n",
    ),
    "K8-duration-upper-bound": K8_CASES,
    "K9-short-literal-wait": (
        (
            "def test_x():\n    thread.join(0.5)\n",
            "async def test_x():\n    await asyncio.wait_for(f, 1)\n",
        ),
        "import pytest\ndef test_x():\n    thread.join(30)\n    with pytest.raises(TimeoutError):\n"
        "        fut.result(timeout=0.01)\n    assert not stopped.wait(0.1)\n",
    ),
    "K11-literal-listener-port": (
        (
            "def test_x():\n    web.TCPSite(runner, '127.0.0.1', 8765)\n",
            "def test_x():\n    s.bind(('127.0.0.1', 9000))\n",
            "def test_x():\n    HTTPServer(('127.0.0.1', 8080), Handler)\n",
        ),
        "def test_x():\n    web.TCPSite(runner, '127.0.0.1', 0)\n    s.bind(('127.0.0.1', 0))\n"
        "    record = AppProcess(port=9137)\n",
    ),
    "K13-fixed-flush-ceiling": (
        ("def test_x():\n    assert emit.flush(timeout=5.0)\n",),
        "def test_x():\n    assert emit.flush()\n",
    ),
    "K14-unpaused-crew-log-rmtree": (
        (
            "import shutil\ndef test_x():\n    shutil.rmtree(crew_log_path('session', sid).parent)\n",
        ),
        "import shutil\ndef test_x():\n    with eager.paused():\n"
        "        shutil.rmtree(crew_log_path('session', sid).parent)\n",
    ),
    "K15-parked-pool-wait": (
        (
            "import asyncio\nasync def test_x():\n    assert await asyncio.to_thread(ev.wait, 5)\n",
            "import asyncio\nasync def test_x():\n    await asyncio.to_thread(ev.wait, timeout=2.0)\n",
            "import asyncio\nasync def test_x():\n    await asyncio.to_thread(self.ev.wait)\n",
            "import asyncio\nasync def test_x():\n"
            "    await asyncio.to_thread(ev.wait, default_timeout())\n",
            "from asyncio import to_thread\nasync def test_x():\n    await to_thread(ev.wait, 5)\n",
            "from asyncio import to_thread as tt\nasync def test_x():\n    await tt(ev.wait, 5)\n",
            "import asyncio\nasync def test_x():\n    real = asyncio\n"
            "    await real.to_thread(ev.wait, 5)\n",
            "import asyncio\nasync def test_x():\n"
            "    await asyncio.get_running_loop().run_in_executor(None, started.wait, 5)\n",
            "async def test_x(loop):\n    await loop.run_in_executor(pool, release.wait)\n",
        ),
        # Another callable, a non-blocking read, polling from the loop, a held-side
        # wait on the code's own thread, and the shape named only in a docstring.
        "import asyncio\nasync def test_x(loop):\n    'asyncio.to_thread(ev.wait, 5)'\n"
        "    await asyncio.to_thread(work, 5)\n    await asyncio.to_thread(ev.is_set)\n"
        "    await loop.run_in_executor(None, work, 5)\n"
        "    await async_wait_until(ev.is_set)\ndef held():\n    assert ev.wait(5)\n",
    ),
    "K16-module-async-state": (
        (
            # 1. Plain assignment: create_task on imported kiro_crew module attr
            "import asyncio\nfrom kiro_crew.apps.builtins.aws_control import hooks\n"
            "async def test_x():\n    hooks._task = asyncio.create_task(f())\n",
            # 2. call_later via get_running_loop()
            "import asyncio\nfrom kiro_crew.dashboard import crewmate_feed\n"
            "async def test_y():\n"
            "    crewmate_feed._timer = asyncio.get_running_loop().call_later(0.4, lambda: None)\n",
            # 3. Container add: mod._attr.add(create_task(...))
            "import asyncio\nfrom kiro_crew.apps.builtins.aws_control import hooks\n"
            "async def test_add():\n    hooks._pending.add(asyncio.create_task(f()))\n",
            # 4. Plain Import alias: import kiro_crew.x.hooks as hooks
            "import asyncio\nimport kiro_crew.apps.builtins.aws_control.hooks as hooks\n"
            "async def test_import():\n    hooks._task = asyncio.create_task(f())\n",
            # 5. Indirect assignment: t = create_task(); mod._attr = t
            "import asyncio\nfrom kiro_crew.apps.builtins.aws_control import hooks\n"
            "async def test_indirect():\n"
            "    t = asyncio.create_task(f())\n    hooks._task = t\n",
            # 6. Annotated assignment
            "import asyncio\nfrom kiro_crew.apps.builtins.aws_control import hooks\n"
            "async def test_ann():\n"
            "    hooks._task: asyncio.Task = asyncio.create_task(f())\n",
            # 7. Non-autouse yield fixture resets _keep; test NOT requesting it writes -> K16
            "import asyncio\nimport pytest\nfrom kiro_crew.dashboard import crewmate_feed\n"
            "@pytest.fixture\n"
            "def _clean_feed():\n    crewmate_feed._keep.clear()\n    yield\n"
            "    crewmate_feed._keep.clear()\n"
            "async def test_no_fixture():\n"
            "    crewmate_feed._keep.add(asyncio.create_task(f()))\n",
        ),
        # Near misses — all count 0:
        # autouse resets (hooks, _task) -> test_x write exempt;
        # non-autouse yield fixture requested -> exempt;
        # non-kiro_crew base -> not counted; None value -> not a task;
        # self-cleanup (same-fn None reset) -> exempt;
        # monkeypatch.setattr -> not detected.
        "import asyncio\nimport pytest\n"
        "from kiro_crew.apps.builtins.aws_control import hooks\n"
        "@pytest.fixture(autouse=True)\n"
        "def _isolated():\n    hooks._task = None\n    yield\n    hooks._task = None\n"
        "@pytest.fixture\n"
        "def _opt():\n    hooks._task = None\n    yield\n    hooks._task = None\n"
        "async def test_x():\n"
        "    hooks._task = asyncio.create_task(g())  # autouse resets -> exempt\n"
        "    client._task = asyncio.create_task(g())  # not a kc module -> exempt\n"
        "    hooks._timer = None\n"  # None is not a task
        "async def test_cleanup():\n"
        "    hooks._task = asyncio.create_task(g())\n"
        "    hooks._task = None\n"  # explicit self-cleanup -> exempt
        "async def test_uses_opt(_opt):\n"
        "    hooks._task = asyncio.create_task(g())  # requests _opt -> exempt\n"
        "async def test_setattr(monkeypatch):\n"
        "    monkeypatch.setattr(hooks, '_task', asyncio.create_task(g()))\n",  # not detected
    ),
    "K18-xfail-strict-false": (
        (
            "import pytest\n@pytest.mark.xfail(strict=False, reason='issue pending')\n"
            "def test_x():\n    pass\n",
            "import pytest\n@pytest.mark.xfail(\n    strict=False,\n    reason='known'\n)\n"
            "def test_x():\n    pass\n",
        ),
        # No strict= omission is fine (global xfail_strict=true covers it);
        # explicit strict=True is fine; strict=False on a non-xfail call is not counted.
        "import pytest\n@pytest.mark.xfail(reason='known')\ndef test_x():\n    pass\n"
        "@pytest.mark.xfail(strict=True, reason='known')\ndef test_y():\n    pass\n"
        "def test_z(strict=False):\n    pass\n"
        "def test_w():\n    obj.configure(strict=False)\n",
    ),
    "K19-short-literal-duration-arg": (
        (
            "def test_x():\n    run(timeout=1.5)\n",
            "_T = 30\ndef test_x():\n    run(timeout=_T)\n",
            "def test_x(mp):\n    mp.setattr(m, '_UPDATE_DRAIN_TIMEOUT_SECS', 1)\n",
            "def test_x():\n    run(_UPDATE_DRAIN_TIMEOUT_SECS=1)\n",
            "def test_x():\n    run(timeout=some_other_call())\n",
            "def test_x():\n    t = 30\n    run(timeout=t)\n",
            "def test_x():\n    run(read_timeout=5)\n",
            "def test_x():\n    Cfg(log_budget_secs=20)\n",
            "def test_x():\n    x(ttl_secs=30)\n",
            "def test_x():\n    call(deadline=5)\n",
            "def test_x():\n    run(on_timeout=5)\n",
        ),
        "import kiro_crew.testing.wait as kc_wait\n"
        "from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS, default_timeout\n"
        "from kiro_crew.testing import wait\n"
        "def cb(): pass\n"
        "def test_x(monkeypatch, tmo):\n"
        "    run(timeout=0)\n    run(timeout=None)\n"
        "    run(timeout=FALLBACK_TIMEOUT_SECS)\n"
        "    run(timeout=wait.FALLBACK_TIMEOUT_SECS)\n    run(timeout=kc_wait.FALLBACK_TIMEOUT_SECS)\n"
        "    run(timeout=default_timeout())\n    run(timeout=wait.default_timeout())\n"
        "    run(timeout=tmo)\n    pool.submit(task).result(timeout=60)\n"
        "    monkeypatch.setattr(m, 'timeout_secs', 0)\n    monkeypatch.setattr(m, 'timeout_secs', FALLBACK_TIMEOUT_SECS)\n"
        "    asyncio.wait_for(coro, timeout=30)\n    t.join(timeout=5)\n"
        "    every_secs=60\n    idle_secs=60\n    elapsed_ms=1.0\n    age_secs=5\n    duration_ms=10\n"
        "    run(on_timeout=cb)\n    run(on_timeout=lambda: None)\n",
    ),
    "K20-on-loop-session-write": (
        (
            "async def test_x(log):\n    log.update_metadata(k, {})\n",
            "class T:\n    async def seed(self):\n        with lock:\n"
            "            self.log.update_metadata_if(k, {}, ok)\n",
            "def seed(log):\n    log.update_metadata(k, {})\nasync def test_x(log):\n    seed(log)\n",
            "class T:\n    def _write(self):\n        self.log.update_metadata(k, {})\n"
            "    def _seed(self):\n        self._write()\n"
            "    async def test_x(self):\n        self._seed()\n",
        ),
        # Off the loop: a sync test, the method or helper handed to a worker, a nested def
        # or lambda; and another object's method of the same name.
        "def test_x(log):\n    log.update_metadata(k, {})\n"
        "async def test_y(log):\n    await asyncio.to_thread(log.update_metadata, k, {})\n"
        "    await asyncio.to_thread(lambda: log.update_metadata(k, {}))\n"
        "    def seed():\n        log.update_metadata(k, {})\n"
        "    await asyncio.to_thread(seed)\n    await asyncio.to_thread(lambda: seed())\n"
        "    other.seed()\n",
    ),
    "K23-read-after-exists-wait": K23_CASES,
    "K24-silent-park-expiry": K24_CASES,
    "K25-unscoped-log-capture": K25_CASES,
    "K21-shared-total-pin": K21_CASES,
    "K22-registry-pin": K22_CASES,
    "K26-tickless-elapsed-floor": K26_CASES,
}


def test_k21_reads_only_a_module_that_walks_the_product_tree() -> None:
    assert count_python(K21_FIXTURE_WALK)[0]["K21-shared-total-pin"] == 0
    tree = K21_FIXTURE_WALK.replace("parent / 'fixtures'", "parents[1] / 'src'")
    assert count_python(tree)[0]["K21-shared-total-pin"] == 2


#: Sources the pinned semgrep reads no line of, each holding one ``time`` patch.
_UNREAD = (
    "def test_x(monkeypatch):\n    g(lambda a, *, b: 1)\n    with (\n        open(p) as f,\n"
    "        open(q) as h,\n    ):\n        monkeypatch.setattr(time, 'time', f)\n",
    "def test_x(monkeypatch):\n    with (open(p) as f):\n        g(lambda *, k=1: k)\n"
    "    monkeypatch.setattr(subject.time, 'monotonic', f)\n",
    # A non-ASCII last item: the columns the check slices by are bytes.
    "async def test_x():\n    async with (a() as b, c('é')):\n        g(lambda a, *, b: 1)\n"
    "    with patch('kiro_crew.cron.time.time'):\n        pass\n",
    "def test_x(monkeypatch):\n    monkeypatch.setattr(time, 'sleep', f)\n"
    + "#" * SEMGREP_MAX_TARGET_BYTES
    + "\n",
)

#: The same ``time`` patch in sources semgrep does read: a lambda with ``*rest``, or a
#: bare ``*`` beside a ``with`` that binds outside its parentheses, binds nothing, or
#: has no parentheses; each shape of the pair alone; a file at the size limit.
_READ = (
    "def test_x(monkeypatch):\n    g(lambda a, *rest, b: 1)\n    with (open(p) as f):\n"
    "        monkeypatch.setattr(time, 'time', f)\n",
    "def test_x(monkeypatch):\n    g(lambda a, *, b: 1)\n    with (open(p)) as f, (open(q)):\n"
    "        pass\n    with (open(p), open(q)):\n        pass\n"
    "    with open(p) as f, open(q) as h:\n        monkeypatch.setattr(time, 'time', f)\n",
    "def test_x(monkeypatch):\n    g(lambda a, *, b: 1)\n    monkeypatch.setattr(time, 'time', f)\n",
    "def test_x(monkeypatch):\n    with (open(p) as f):\n        monkeypatch.setattr(time, 'time', f)\n",
)


def _at_the_size_limit() -> str:
    head = "def test_x(monkeypatch):\n    monkeypatch.setattr(time, 'sleep', f)\n"
    return head + "#" * (SEMGREP_MAX_TARGET_BYTES - len(head) - 1) + "\n"


def test_semgrep_cannot_read_models_the_pinned_engine() -> None:
    """``semgrep_cannot_read`` models 1.78's parsers and size limit. A bump of the SAST
    job's pin fails here, so whoever bumps it re-measures what the new engine skips."""
    workflow = (repo_root() / ".github" / "workflows" / "code-review.yml").read_text(
        encoding="utf-8"
    )
    pins = set(re.findall(r"semgrep==([\w.]+)", workflow))
    assert pins == {"1.78.0"}, (
        f"the SAST job pins semgrep {sorted(pins)}: re-measure which files it reads no "
        "line of and update semgrep_cannot_read and SEMGREP_MAX_TARGET_BYTES to match"
    )


def test_k3_counts_the_time_rule_shapes_only_where_semgrep_reads_nothing() -> None:
    """The time rule refuses these patches only in a file semgrep reads; where it
    reads nothing, K3 counts them, so the ratchet covers what the scan cannot."""
    for source in _UNREAD:
        assert semgrep_cannot_read(_Module(ast.parse(source)), source), source[:120]
        assert count_python(source)[0]["K3-stdlib-clock-patch"] == 1, source[:120]
    limit = _at_the_size_limit()
    assert len(limit.encode("utf-8")) == SEMGREP_MAX_TARGET_BYTES
    for source in (*_READ, limit):
        assert not semgrep_cannot_read(_Module(ast.parse(source)), source), source[:120]
        assert count_python(source)[0]["K3-stdlib-clock-patch"] == 0, source[:120]


JS_CASES: dict[str, tuple[str, tuple[str, ...], str]] = {
    "J1-electron-promise-sleep": (
        "website/electron/test/a.test.js",
        (
            "await new Promise((r) => setTimeout(r, 50));\n",
            "await new Promise((r) => { setTimeout(r, 150); });\n",
        ),
        "await new Promise((r) => setTimeout(r, 0));\n",
    ),
    "J3-unpinned-date": (
        "website/src/a.test.tsx",
        ("const now = Date.now();\n",),
        "vi.setSystemTime(new Date('2026-01-01'));\nconst now = Date.now();\n",
    ),
    "J4-playwright-visible-branch": (
        "website/playwright/a.spec.ts",
        ("if (await page.getByRole('dialog').isVisible()) {\n",),
        "await expect(page.getByRole('dialog')).toBeVisible();\n",
    ),
    "J5-duration-upper-bound": (
        "website/src/a.test.ts",
        ("expect(performance.now() - start).toBeLessThan(50);\n",),
        "expect(performance.now() - start).toBeLessThan(BUDGET_MS);\n",
    ),
    "J6-unrestored-fake-timers": (
        "website/src/a.test.ts",
        ("it('x', () => {\n  vi.useFakeTimers();\n});\n",),
        "it('x', () => {\n  vi.useFakeTimers();\n  try {\n    vi.advanceTimersByTime(5);\n"
        "  } finally {\n    vi.useRealTimers();\n  }\n});\n",
    ),
    "J7-registry-pin": J7_CASES,
}


@pytest.mark.parametrize("klass", sorted(PY_CASES))
def test_each_python_detector_counts_its_shape_and_not_the_near_miss(klass: str) -> None:
    positives, negative = PY_CASES[klass]
    for positive in positives:
        assert count_python(positive)[0][klass] == 1, f"{klass} missed its own shape"
        assert any(w in positive for w in PY_TRIGGERS[klass]), f"{klass}'s trigger skips it"
    assert any(w in negative for w in PY_TRIGGERS[klass]), f"{klass}'s near miss is never read"
    assert count_python(negative)[0][klass] == 0, f"{klass} counted a near miss"


@pytest.mark.parametrize("klass", sorted(JS_CASES))
def test_each_js_detector_counts_its_shape_and_not_the_near_miss(klass: str) -> None:
    rel, positives, negative = JS_CASES[klass]
    for positive in positives:
        assert count_js(rel, positive)[0][klass] == 1, f"{klass} missed its own shape"
    assert count_js(rel, negative)[0][klass] == 0, f"{klass} counted a near miss"


def test_every_detector_has_cases() -> None:
    assert set(PY_CASES) == set(PY_DETECTORS) == set(PY_TRIGGERS)
    assert set(JS_CASES) == set(JS_DETECTORS)


@pytest.mark.parametrize("klass", sorted(PY_CASES))
def test_a_detector_that_finds_nothing_fails_its_positive_case(klass, monkeypatch) -> None:
    """Mutation proof: the positive case is what catches a detector gone blind."""
    monkeypatch.setitem(PY_DETECTORS, klass, lambda *_args: ())
    with pytest.raises(AssertionError, match="missed its own shape"):
        test_each_python_detector_counts_its_shape_and_not_the_near_miss(klass)


@pytest.mark.parametrize("klass", sorted(JS_CASES))
def test_a_js_detector_that_finds_nothing_fails_its_positive_case(klass, monkeypatch) -> None:
    monkeypatch.setitem(JS_DETECTORS, klass, lambda *_args: [])
    with pytest.raises(AssertionError, match="missed its own shape"):
        test_each_js_detector_counts_its_shape_and_not_the_near_miss(klass)


def test_a_flake_ok_line_is_excused_only_with_a_reason() -> None:
    shape = "import os\ndef test_x():\n    os.environ['A'] = '1'{}\n"
    counts, excused = count_python(shape.format("  # flake-ok: the variable is the subject"))
    assert counts["K6-raw-environ-write"] == 0 and excused == 1
    for unreasoned in (
        "  # flake-ok: short",
        "  # flake-ok: ..........",
        "  # flake-ok: 1234567890",
    ):
        counts, excused = count_python(shape.format(unreasoned))
        assert counts["K6-raw-environ-write"] == 1 and excused == 0, unreasoned
    js = "const stamp = Date.now(); // flake-ok: only logged, never compared\n"
    assert count_js("website/src/a.test.ts", js) == (Counter(), 1)


#: class -> the semgrep rule (semgrep/test-determinism.yaml) whose shape family it shares.
_RULE_OF = {
    "K3-stdlib-clock-patch": "kirocrew.test-stdlib-clock-rebound",
    "K5-sys-modules-eviction": "kirocrew.test-in-process-reload",
}
_SEMGREP_MARK = re.compile(r"^\s*# (ruleid|ok): (\S+)\s*$")


def test_a_class_counts_only_what_its_semgrep_rule_misses() -> None:
    """The rule's own fixture, which the SAST job's ``semgrep --test`` checks both ways,
    shows the split: no ``ruleid:`` line is counted (so no site needs both markers), and
    every line the class counts there is an ``ok:`` line the rule is proven to miss."""
    text = (repo_root() / "semgrep-tests" / "test-determinism.py").read_text(encoding="utf-8")
    lines = text.splitlines()
    marks: dict[str, dict[int, str]] = {}
    for index, line in enumerate(lines[:-1]):
        match = _SEMGREP_MARK.match(line)
        if match:
            marks.setdefault(match.group(2), {})[index + 2] = match.group(1)
    module = _Module(ast.parse(text))
    for klass, rule in _RULE_OF.items():
        detector = PY_DETECTORS[klass]
        found = detector(module, text) if klass in _READS_SOURCE else detector(module)
        counted = {node.lineno for node in found}
        refused = {n for n, kind in marks.get(rule, {}).items() if kind == "ruleid"}
        missed = {n for n, kind in marks.get(rule, {}).items() if kind == "ok"}
        assert refused, f"{rule} has no refused case in its fixture"
        assert counted and counted <= missed, (klass, sorted(counted), sorted(missed))


def test_the_electron_promise_sleep_is_the_only_one_counted() -> None:
    sleep = "await new Promise((r) => setTimeout(r, 50));\n"
    assert count_js("website/electron/test/a.test.js", sleep)[0]["J1-electron-promise-sleep"] == 1
    for rel in (
        "website/src/a.test.tsx",
        "website/integration/a.test.ts",
        "website/playwright/a.spec.ts",
    ):
        assert count_js(rel, sleep)[0]["J1-electron-promise-sleep"] == 0, rel


def test_the_scan_covers_the_test_trees_and_nothing_else() -> None:
    assert _is_python_test_file("test/test_a.py")
    assert _is_python_test_file("src/kiro_crew/apps/builtins/x/tests/test_a.py")
    assert _is_python_test_file(
        "src/kiro_crew/apps/builtins/x/crew/runtime/container_tests/test_a.py"
    )
    assert _is_python_test_file("src/kiro_crew/crew_image/runtime/container_tests/test_a.py")
    assert _is_python_test_file("conftest.py")
    assert not _is_python_test_file("src/kiro_crew/session.py")
    assert _is_js_test_file("website/src/pages/a.test.tsx")
    assert _is_js_test_file("website/playwright/a.spec.ts")
    assert _is_js_test_file("website/electron/test/a.test.js")
    assert not _is_js_test_file("website/src/pages/a.tsx")
    assert not _is_js_test_file("website/node_modules/x/test/a.test.js")


# ── the base a change is measured against, and what a move forgives ──


_SITE = "def test_{name}():\n    os.environ['A'] = '1'\n    assert done()\n"


def _sites(*names: str) -> str:
    return "import os\n" + "".join(_SITE.format(name=name) for name in names)


@pytest.fixture
def git_repo(tmp_path, monkeypatch):
    """A repo whose ``main`` holds a file with one K6 site, checked out on a branch."""
    _drop_ambient_git(monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GITHUB_BASE_REF", "GITHUB_EVENT_NAME", BASE_ENV):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "repo"
    (root / "test").mkdir(parents=True)
    (root / "test" / "test_a.py").write_text(_sites("a"), encoding="utf-8")
    (root / "test" / "test_b.py").write_text("def test_b():\n    assert True\n", encoding="utf-8")
    _run_git(root, "init", "-q")
    _run_git(root, "checkout", "-q", "-b", "main")
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-q", "-m", "base")
    _run_git(root, "checkout", "-q", "-b", "change")
    return root


def test_the_git_fixture_ignores_ambient_git_state(request, monkeypatch, tmp_path) -> None:
    assert_fixture_ignores_ambient_git(request, monkeypatch, tmp_path, "git_repo")


def test_the_merge_base_is_found_against_the_local_base_branch(git_repo) -> None:
    base, how = merge_base(git_repo)
    assert base == _run_git(git_repo, "rev-parse", "main") and "main" in how


def test_a_pull_request_merge_commit_is_measured_against_its_first_parent(
    git_repo, monkeypatch
) -> None:
    (git_repo / "test" / "test_b.py").write_text(_sites("b"), encoding="utf-8")
    _run_git(git_repo, "commit", "-q", "-am", "change")
    before = _run_git(git_repo, "rev-parse", "main")
    _run_git(git_repo, "checkout", "-q", "main")
    _run_git(git_repo, "merge", "-q", "--no-ff", "-m", "merge", "change")
    monkeypatch.setenv("GITHUB_BASE_REF", "main")
    base, how = merge_base(git_repo)
    assert base == before and "first parent" in how
    assert change_risen(git_repo, base) == {("K6-raw-environ-write", "test/test_b.py"): (1, 0)}


def _ci_shaped_checkout(source: Path, dest: Path, depth: int) -> Path:
    """Fetch ``source``'s ``main`` at ``depth`` into a fresh repo, detached, the way
    ``actions/checkout`` fetches the merge ref: no ``origin/main`` and no ``main``."""
    _run_git(dest.parent, "init", "-q", dest.name)
    _run_git(dest, "fetch", "-q", f"--depth={depth}", source.as_uri(), "main")
    _run_git(dest, "checkout", "-q", "--detach", "FETCH_HEAD")
    return dest


@pytest.mark.parametrize("depth", [1, 2])
def test_a_ci_checkout_needs_depth_two_to_compare(git_repo, monkeypatch, depth) -> None:
    # The base gains a commit after the branch point, so depth 2 is not the whole history.
    (git_repo / "test" / "test_b.py").write_text(_sites("b"), encoding="utf-8")
    _run_git(git_repo, "commit", "-q", "-am", "change")
    _run_git(git_repo, "checkout", "-q", "main")
    (git_repo / "test" / "test_c.py").write_text("def test_c():\n    assert 1\n", encoding="utf-8")
    _run_git(git_repo, "add", "-A")
    _run_git(git_repo, "commit", "-q", "-m", "main moved")
    before = _run_git(git_repo, "rev-parse", "main")
    _run_git(git_repo, "merge", "-q", "--no-ff", "-m", "merge", "change")
    checkout = _ci_shaped_checkout(git_repo, git_repo.parent / f"ci-{depth}", depth)
    monkeypatch.setenv("GITHUB_BASE_REF", "main")
    base, how = merge_base(checkout)
    if depth == 1:
        assert base is None, how
        return
    assert base == before and "first parent" in how
    assert change_risen(checkout, base) == {("K6-raw-environ-write", "test/test_b.py"): (1, 0)}


def test_the_backend_tests_checkout_keeps_the_merge_parent() -> None:
    # Without the merge parent the ratchet compares nothing on CI and gates nothing.
    workflow = yaml.safe_load((repo_root() / ".github/workflows/ci.yml").read_text("utf-8"))
    steps = workflow["jobs"]["backend-test"]["steps"]
    checkout = next(step for step in steps if "actions/checkout" in str(step.get("uses", "")))
    assert (checkout.get("with") or {}).get("fetch-depth") == 2


def test_a_site_already_on_the_base_does_not_red_a_change_to_another_file(git_repo) -> None:
    (git_repo / "test" / "test_b.py").write_text("def test_b():\n    assert 1\n", encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {}


def test_a_new_site_in_a_changed_file_is_named(git_repo, monkeypatch) -> None:
    import test_flake_pattern_ratchet as module

    (git_repo / "test" / "test_b.py").write_text(_sites("b"), encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {
        ("K6-raw-environ-write", "test/test_b.py"): (1, 0)
    }
    monkeypatch.setattr(module, "repo_root", lambda: git_repo)
    with pytest.raises(AssertionError, match=r"test/test_b\.py: K6-raw-environ-write 1 > 0"):
        module.test_no_changed_file_gains_a_flaky_shape()


def test_a_renamed_or_deleted_file_keeps_the_change_green(git_repo) -> None:
    _run_git(git_repo, "mv", "test/test_a.py", "test/test_c.py")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {}
    _run_git(git_repo, "rm", "-q", "-f", "test/test_c.py")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {}


def test_sites_moved_into_a_new_file_stay_green_up_to_what_left(git_repo) -> None:
    (git_repo / "test" / "test_a.py").write_text("def test_a():\n    assert 1\n", encoding="utf-8")
    (git_repo / "test" / "test_part.py").write_text(_sites("a"), encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {}
    (git_repo / "test" / "test_part.py").write_text(_sites("a", "extra"), encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {
        ("K6-raw-environ-write", "test/test_part.py"): (2, 1)
    }


def test_an_unreadable_merge_base_warns_and_compares_nothing(tmp_path, monkeypatch) -> None:
    import test_flake_pattern_ratchet as module

    _drop_ambient_git(monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    for name in (BASE_ENV, "GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
    assert merge_base(tmp_path)[0] is None
    with pytest.warns(UserWarning, match="compared nothing"):
        module.test_no_changed_file_gains_a_flaky_shape()


def test_the_ci_warning_goes_to_an_isolated_job_summary(tmp_path, monkeypatch) -> None:
    import test_flake_pattern_ratchet as module

    _drop_ambient_git(monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.delenv(BASE_ENV, raising=False)
    monkeypatch.setattr(module, "repo_root", lambda: tmp_path)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    with pytest.warns(UserWarning, match="compared nothing"):
        module.test_no_changed_file_gains_a_flaky_shape()
    assert "compared nothing" in summary.read_text(encoding="utf-8")


def test_a_forks_stale_origin_loses_to_a_newer_upstream(git_repo) -> None:
    old_main = _run_git(git_repo, "rev-parse", "main")
    _run_git(git_repo, "checkout", "-q", "main")
    (git_repo / "test" / "test_merged.py").write_text(_sites("merged"), encoding="utf-8")
    _run_git(git_repo, "add", "-A")
    _run_git(git_repo, "commit", "-q", "-m", "merged upstream")
    new_main = _run_git(git_repo, "rev-parse", "main")
    _run_git(git_repo, "update-ref", "refs/remotes/origin/main", old_main)
    _run_git(git_repo, "update-ref", "refs/remotes/upstream/main", new_main)
    _run_git(git_repo, "checkout", "-q", "-b", "fork-change")
    base, how = merge_base(git_repo)
    assert base == new_main and "upstream/main" in how
    assert change_risen(git_repo, base) == {}  # the merged site is on the base, not the change


def test_an_explicit_base_wins_over_everything(git_repo, monkeypatch) -> None:
    base = _run_git(git_repo, "rev-parse", "main")
    (git_repo / "test" / "test_b.py").write_text(_sites("b"), encoding="utf-8")
    _run_git(git_repo, "commit", "-q", "-am", "change")
    monkeypatch.setenv(BASE_ENV, "change")
    assert merge_base(git_repo) == (
        _run_git(git_repo, "rev-parse", "change"),
        f"the merge-base with change ({BASE_ENV})",
    )
    monkeypatch.setenv(BASE_ENV, base)
    assert merge_base(git_repo)[0] == base
    monkeypatch.setenv(BASE_ENV, "no-such-ref")
    assert merge_base(git_repo)[0] is None


def test_a_push_is_measured_against_its_first_parent(git_repo, monkeypatch) -> None:
    before = _run_git(git_repo, "rev-parse", "HEAD")
    (git_repo / "test" / "test_b.py").write_text(_sites("b"), encoding="utf-8")
    _run_git(git_repo, "commit", "-q", "-am", "pushed")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    base, how = merge_base(git_repo)
    assert base == before and "push" in how


def test_a_fixed_site_does_not_forgive_a_different_new_one(git_repo) -> None:
    (git_repo / "test" / "test_a.py").write_text("def test_a():\n    assert 1\n", encoding="utf-8")
    (git_repo / "test" / "test_new.py").write_text(_sites("new"), encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {
        ("K6-raw-environ-write", "test/test_new.py"): (1, 0)
    }


def test_an_edited_function_lends_its_old_text_to_no_new_file(git_repo) -> None:
    # test_a keeps its one site but its text changes; a new file carries the OLD text.
    edited = _sites("a").replace("assert done()", "assert done(1)")
    (git_repo / "test" / "test_a.py").write_text(edited, encoding="utf-8")
    (git_repo / "test" / "test_copy.py").write_text(_sites("a"), encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {
        ("K6-raw-environ-write", "test/test_copy.py"): (1, 0)
    }


def test_a_move_beside_an_edit_in_the_same_file_stays_green(git_repo) -> None:
    # test_a.py: test_a is edited in place, test_b moves verbatim to test_y.py.
    (git_repo / "test" / "test_a.py").write_text(_sites("a", "b"), encoding="utf-8")
    _run_git(git_repo, "commit", "-q", "-am", "two sites")
    _run_git(git_repo, "branch", "-f", "main", "HEAD")
    edited = _sites("a").replace("assert done()", "assert done(1)")
    (git_repo / "test" / "test_a.py").write_text(edited, encoding="utf-8")
    (git_repo / "test" / "test_y.py").write_text(_sites("b"), encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {}


def test_a_file_whose_count_dropped_lends_nothing_to_a_copy_of_its_new_text(git_repo) -> None:
    (git_repo / "test" / "test_a.py").write_text(_sites("a", "b"), encoding="utf-8")
    _run_git(git_repo, "commit", "-q", "-am", "two sites")
    _run_git(git_repo, "branch", "-f", "main", "HEAD")
    edited = _sites("a").replace("assert done()", "assert done(1)")
    (git_repo / "test" / "test_a.py").write_text(edited, encoding="utf-8")
    for name in ("test_w.py", "test_y.py", "test_z.py"):
        (git_repo / "test" / name).write_text(edited, encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {
        ("K6-raw-environ-write", f"test/{name}"): (1, 0)
        for name in ("test_w.py", "test_y.py", "test_z.py")
    }


def test_a_chain_of_moves_stays_green(git_repo) -> None:
    # test_a's site moves into test_b while test_b's own site moves on to test_c.
    (git_repo / "test" / "test_b.py").write_text(_sites("b"), encoding="utf-8")
    _run_git(git_repo, "commit", "-q", "-am", "a site in each")
    _run_git(git_repo, "branch", "-f", "main", "HEAD")
    (git_repo / "test" / "test_a.py").write_text("def test_a():\n    assert 1\n", encoding="utf-8")
    (git_repo / "test" / "test_b.py").write_text(_sites("a"), encoding="utf-8")
    (git_repo / "test" / "test_c.py").write_text(_sites("b"), encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {}


@pytest.mark.parametrize("donor", ["test_0.py", "test_d.py"])
def test_the_verdict_does_not_depend_on_which_file_sorts_first(git_repo, donor) -> None:
    # test_a holds a and b; the donor holds another a. a is edited inside test_a, the
    # donor's a moves to test_b and test_a's b moves to test_c: every rise is a move.
    (git_repo / "test" / "test_a.py").write_text(_sites("a", "b"), encoding="utf-8")
    (git_repo / "test" / donor).write_text(_sites("a"), encoding="utf-8")
    _run_git(git_repo, "add", "-A")
    _run_git(git_repo, "commit", "-q", "-m", "two files")
    _run_git(git_repo, "branch", "-f", "main", "HEAD")
    edited = _sites("a").replace("assert done()", "assert done(1)")
    (git_repo / "test" / "test_a.py").write_text(edited, encoding="utf-8")
    (git_repo / "test" / donor).write_text("def test_x():\n    assert 1\n", encoding="utf-8")
    (git_repo / "test" / "test_b.py").write_text(_sites("a"), encoding="utf-8")
    (git_repo / "test" / "test_c.py").write_text(_sites("b"), encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {}


def test_a_site_a_flake_ok_now_excuses_has_not_left(git_repo) -> None:
    marked = _sites("a").replace("= '1'\n", "= '1'  # flake-ok: deliberate raw write here\n")
    (git_repo / "test" / "test_a.py").write_text(marked, encoding="utf-8")
    (git_repo / "test" / "test_copy.py").write_text(_sites("a"), encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {
        ("K6-raw-environ-write", "test/test_copy.py"): (1, 0)
    }


def test_a_site_moved_between_existing_files_stays_green(git_repo) -> None:
    (git_repo / "test" / "test_a.py").write_text(
        "def test_other():\n    assert 1\n", encoding="utf-8"
    )
    moved = "def test_b():\n    assert True\n" + _sites("a").replace("import os\n", "")
    (git_repo / "test" / "test_b.py").write_text("import os\n" + moved, encoding="utf-8")
    assert change_risen(git_repo, merge_base(git_repo)[0]) == {}
