"""The stdlib-shadow guard and the ``-P`` launch contract.

Background
----------
``python -m kiro_crew`` puts the working directory at ``sys.path[0]``, ahead
of the standard library. A ``~/concurrent/`` directory in a user's home (an
unpacked Python 2 ``futures`` backport) was therefore imported INSTEAD of the
stdlib package by ``kirocrew doctor`` and ``kirocrew gateway`` run from the
home directory, and the only symptom was ``TypeError:
ThreadPoolExecutor.__init__() got an unexpected keyword argument
'thread_name_prefix'`` from deep inside ``kiro_crew.executors`` -- three rounds
of misdiagnosis (PYTHONPATH, a Python 2 site-packages, ``.pth`` files) before
``concurrent.__file__`` was printed.

Two things are pinned here:

* The bundled launchers pass ``-P`` (``PYTHONSAFEPATH``), so the launch
  directory never reaches ``sys.path`` and the whole class of stdlib-named
  stray directories is inert.
* The process entries (``python -m kiro_crew``, the console script) refuse to
  start with a named cause when a probed stdlib module still resolves from a
  launch directory, ``PYTHONPATH`` or site-packages -- the paths ``-P`` does
  not cover, and every install that is not the bundle.

The stray package in these tests is a VERBATIM copy of the interpreter's own
``concurrent`` package: it works, so nothing downstream fails, and the only
way a test can go red is the guard noticing where the module came from. That
is the shape that matters -- the shadow that imports cleanly is the one that
breaks at an arbitrary later call.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kiro_crew import __version__, stdlib_shadow, version_line

_SRC = Path(__file__).resolve().parent.parent / "src"
_REPO_ROOT = _SRC.parent
_BUILD_DESKTOP = _REPO_ROOT / "packaging" / "build-desktop.sh"
_RELOCATE_POSIX = _REPO_ROOT / "packaging" / "relocate_posix_scripts.py"
_RELOCATE_WINDOWS = _REPO_ROOT / "packaging" / "relocate_windows_scripts.py"
_GATEWAY_SUPERVISOR = _REPO_ROOT / "website" / "electron" / "gateway-supervisor.js"
_GATEWAY_RECOVERY = _REPO_ROOT / "website" / "electron" / "gateway-recovery.js"
_LINUX_DESKTOP = _REPO_ROOT / "website" / "electron" / "linux-desktop-integration.js"
_BUILD_YML = _REPO_ROOT / ".github" / "workflows" / "build.yml"
_WIN_INSTALLER_TEST = _REPO_ROOT / ".github" / "scripts" / "test-windows-installer.ps1"
_WIN_SMOKE = _REPO_ROOT / "scripts" / "smoke-windows-install.ps1"
_CLI_SERVER = _SRC / "kiro_crew" / "cli_server_restart.py"
SHIM_IN_BUILD_YML = "'\"%~dp0..\\python.exe\" -B -s -P -m kiro_crew %*'"


def _import_roots(path: str) -> set[str]:
    """Top-level names a module's static imports reach."""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


_INTERPRETER_NAMES = frozenset(
    {
        "python",
        "py",
        "python3",
        "python_exe",
        "interpreter",
        "executable",
        "exe",
        "venv_py",
        "venv_python",
        "target_py",
        "python_bin",
        "spawn_bin",
        "probe_bin",
    }
)

_SPAWN_CALL_NAMES = frozenset(
    {
        "create_subprocess_limited",
        "create_subprocess_exec",
        "create_subprocess_shell",
        "popen_limited",
        "spawn_limited",
        "Popen",
        "run",
        "call",
        "check_call",
        "check_output",
        "run_limited",
        "_step",
        "_run",
        "popen",
        "spawn_process_group",
    }
)


def _python_module_name(rel_path: str) -> str:
    """Dotted module name for a path relative to ``src`` (``kiro_crew/...``)."""
    parts = list(Path(rel_path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _direct_python_argv_problems(sources: dict[str, str]) -> list[str]:
    """Find direct Python argv that lacks ``-B``.

    Each source is a path relative to ``src`` whose module-level string and
    tuple constants are resolved, including constants imported from another
    module in *sources*. It checks literal lists/tuples, positional spawn-call
    arguments (including ``*interpreter_prefix()``), and ``command``/``args``
    dict pairs, and treats ``-I``, ``-S`` or ``-m kiro_crew*``/``kirocrew_*``
    as requiring ``-B``. A call to ``isolated_python_argv`` already carries it.
    """
    trees: dict[str, ast.Module] = {}
    modules: dict[str, str] = {}
    constants: dict[str, dict[str, ast.AST]] = {}
    imports: dict[str, dict[str, tuple[str, str]]] = {}
    for rel, text in sorted(sources.items()):
        module = _python_module_name(rel)
        modules[rel] = module
        tree = ast.parse(text, filename=rel)
        trees[rel] = tree
        own: dict[str, ast.AST] = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        own[target.id] = node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                if isinstance(node.target, ast.Name):
                    own[node.target.id] = node.value
        constants[module] = own
        imported: dict[str, tuple[str, str]] = {}
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("kiro_crew"):
                    for alias in node.names:
                        imported[alias.asname or alias.name] = (node.module, alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("kiro_crew"):
                        imported[alias.asname or alias.name.split(".")[0]] = (alias.name, "")
        imports[module] = imported
    by_module = {module: rel for rel, module in modules.items()}

    def resolve_constant(
        module: str, name: str, active: frozenset[tuple[str, str]] = frozenset()
    ) -> ast.AST | None:
        key = (module, name)
        if key in active:
            return None
        active = active | {key}
        value = constants.get(module, {}).get(name)
        if value is not None:
            if isinstance(value, ast.Name):
                return resolve_constant(module, value.id, active)
            return value
        imported = imports.get(module, {}).get(name)
        if imported and imported[1]:
            target_module, target_name = imported
            target_rel = by_module.get(target_module)
            if target_rel is not None:
                return resolve_constant(target_module, target_name, active)
        return None

    def is_interpreter(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute):
            if (
                isinstance(node.value, ast.Name)
                and node.value.id == "sys"
                and node.attr == "executable"
            ):
                return True
            attr = node.attr.lower()
            return attr in _INTERPRETER_NAMES or "python" in attr
        if isinstance(node, ast.Name):
            name = node.id.lower()
            return name in _INTERPRETER_NAMES or "python" in name
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                callee = func.id
            elif isinstance(func, ast.Attribute):
                callee = func.attr
            else:
                callee = ""
            if "interpreter" in callee.lower():
                return True
            if callee in ("str", "fspath") and len(node.args) == 1:
                return is_interpreter(node.args[0])
        return False

    def flatten(node: ast.AST, module: str, depth: int = 0) -> list[str]:
        if depth > 8:
            return ["UNKNOWN"]
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, (ast.List, ast.Tuple)):
            items: list[str] = []
            for element in node.elts:
                items.extend(flatten(element, module, depth + 1))
            return items
        if isinstance(node, ast.Starred):
            return flatten(node.value, module, depth + 1)
        if isinstance(node, ast.Name):
            if is_interpreter(node):
                return ["PY"]
            resolved = resolve_constant(module, node.id)
            if resolved is not None:
                return flatten(resolved, module, depth + 1)
            return ["UNKNOWN"]
        if isinstance(node, ast.Attribute):
            return ["PY"] if is_interpreter(node) else ["UNKNOWN"]
        if isinstance(node, ast.BoolOp):
            items = []
            for value in node.values:
                items.extend(flatten(value, module, depth + 1))
            return items
        if isinstance(node, ast.IfExp):
            return flatten(node.body, module, depth + 1) + flatten(node.orelse, module, depth + 1)
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                callee = func.id
            elif isinstance(func, ast.Attribute):
                callee = func.attr
            else:
                callee = ""
            if callee == "isolated_python_argv":
                return ["PY", "-B"]
            if is_interpreter(node):
                return ["PY"]
            if callee in ("str", "fspath") and len(node.args) == 1:
                return flatten(node.args[0], module, depth + 1)
            return ["UNKNOWN"]
        return ["UNKNOWN"]

    def lacks_b(items: list[str]) -> bool:
        if "PY" not in items or "-B" in items:
            return False
        if "-I" in items or "-S" in items:
            return True
        for index, token in enumerate(items[:-1]):
            if token != "-m":
                continue
            target = items[index + 1]
            if target == "kiro_crew" or target.startswith(("kiro_crew.", "kirocrew_")):
                return True
        return False

    def callee_name(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return ""

    problems: list[str] = []
    seen: set[str] = set()

    def note(label: str, items: list[str]) -> None:
        if lacks_b(items):
            message = f"{label}: direct Python argv lacks -B: {items}"
            if message not in seen:
                seen.add(message)
                problems.append(message)

    for rel, tree in trees.items():
        module = modules[rel]
        for node in ast.walk(tree):
            if isinstance(node, (ast.List, ast.Tuple)):
                note(f"{module}:{node.lineno} literal", flatten(node, module))
            elif isinstance(node, ast.Call) and callee_name(node.func) in _SPAWN_CALL_NAMES:
                if node.args and not isinstance(node.args[0], (ast.List, ast.Tuple)):
                    items = []
                    for argument in node.args:
                        items.extend(flatten(argument, module))
                    note(f"{module}:{node.lineno} call {callee_name(node.func)}", items)
            elif isinstance(node, ast.Dict):
                values = {
                    key.value: value
                    for key, value in zip(node.keys, node.values)
                    if isinstance(key, ast.Constant) and isinstance(key.value, str)
                }
                if "command" not in values:
                    continue
                command = flatten(values["command"], module)
                if "PY" not in command:
                    continue
                if "args" in values:
                    command = command + flatten(values["args"], module)
                note(f"{module}:{node.lineno} command/args", command)
    return problems


def _stdlib_concurrent_dir() -> Path:
    import concurrent

    return Path(concurrent.__file__).resolve().parent


@pytest.fixture
def shadowing_home(tmp_path: Path) -> Path:
    """A directory holding a verbatim copy of the stdlib ``concurrent`` package.

    Run an interpreter with this as its cwd under ``-m`` or ``-c`` and, without
    ``-P``, ``import concurrent`` resolves here.
    """
    home = tmp_path / "home"
    home.mkdir()
    shutil.copytree(
        _stdlib_concurrent_dir(),
        home / "concurrent",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    return home


def _child_env(tmp_path: Path) -> dict[str, str]:
    # PYTHONPATH names this checkout's src so the child runs the code under
    # test even when the installed package is another checkout; a PYTHONPATH
    # entry is also one of the roots the guard classifies, so it must NOT be
    # reported for holding kiro_crew.
    return {
        **os.environ,
        "PYTHONPATH": str(_SRC),
        "KIROCREW_HOME": str(tmp_path / "kc-home"),
        "PYTHONIOENCODING": "utf-8",
    }


def _run(argv: list[str], cwd: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        cwd=cwd,
        env=_child_env(tmp_path),
    )


_PROBE = (
    "from kiro_crew.stdlib_shadow import find_shadowed_stdlib; "
    "print(repr([(s.name, s.entry_kind) for s in find_shadowed_stdlib()]))"
)


class TestDetection:
    def test_stray_stdlib_copy_in_launch_dir_is_reported(
        self, shadowing_home: Path, tmp_path: Path
    ) -> None:
        res = _run(["-c", _PROBE], shadowing_home, tmp_path)
        assert res.returncode == 0, res.stderr
        assert ast.literal_eval(res.stdout.strip()) == [("concurrent", "launch directory")]

    def test_safe_path_launch_sees_no_shadow(self, shadowing_home: Path, tmp_path: Path) -> None:
        """``-P`` is the fix the launchers ship: the same directory is inert under it."""
        res = _run(["-P", "-c", _PROBE], shadowing_home, tmp_path)
        assert res.returncode == 0, res.stderr
        assert ast.literal_eval(res.stdout.strip()) == []

    def test_empty_pythonpath_component_is_the_cwd(
        self, shadowing_home: Path, tmp_path: Path
    ) -> None:
        """``PYTHONPATH=:`` inserts the absolute cwd even under ``-P``; the empty
        component must classify as PYTHONPATH or the shadow sits on sys.path
        unclassified and the check reports nothing."""
        env = _child_env(tmp_path)
        env["PYTHONPATH"] = os.pathsep + env["PYTHONPATH"]
        res = subprocess.run(
            [sys.executable, "-P", "-c", _PROBE],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            cwd=shadowing_home,
            env=env,
        )
        assert res.returncode == 0, res.stderr
        assert ast.literal_eval(res.stdout.strip()) == [("concurrent", "PYTHONPATH")]

    def test_wholly_empty_pythonpath_adds_nothing(
        self, shadowing_home: Path, tmp_path: Path
    ) -> None:
        """``PYTHONPATH=`` (set, empty) inserts no entry, so under ``-P`` the same
        directory stays inert and must not be reported as a PYTHONPATH root.
        The checkout's own src is put on sys.path via ``-c`` instead."""
        env = _child_env(tmp_path)
        src = env.pop("PYTHONPATH")
        env["PYTHONPATH"] = ""
        code = f"import sys; sys.path.insert(0, {src!r}); " + _PROBE
        res = subprocess.run(
            [sys.executable, "-P", "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            cwd=shadowing_home,
            env=env,
        )
        assert res.returncode == 0, res.stderr
        assert ast.literal_eval(res.stdout.strip()) == []

    def test_clean_launch_dir_reports_nothing(self, tmp_path: Path) -> None:
        clean = tmp_path / "clean"
        clean.mkdir()
        res = _run(["-c", _PROBE], clean, tmp_path)
        assert res.returncode == 0, res.stderr
        assert ast.literal_eval(res.stdout.strip()) == []

    def test_stdlib_directory_as_launch_dir_is_not_a_shadow(self, tmp_path: Path) -> None:
        """``cd lib/python3.X && python -c`` finds the REAL modules under the launch
        entry; that is the fail-closed edge the classifier must not misread."""
        res = _run(["-c", _PROBE], _stdlib_concurrent_dir().parent, tmp_path)
        assert res.returncode == 0, res.stderr
        assert ast.literal_eval(res.stdout.strip()) == []

    def test_stdlib_package_directory_as_launch_dir_is_not_a_shadow(self, tmp_path: Path) -> None:
        """``cd <stdlib>/concurrent && python -m kiro_crew``: the real
        ``concurrent/__init__.py`` lies INSIDE the launch entry but was not
        provided BY it -- the finder only loads ``<entry>/<name>/__init__.py``.
        A containment test attributed it to the launch directory and refused a
        healthy start; the provider match must be exact."""
        res = _run(["-c", _PROBE], _stdlib_concurrent_dir(), tmp_path)
        assert res.returncode == 0, res.stderr
        assert ast.literal_eval(res.stdout.strip()) == []
        started = _run(["-m", "kiro_crew", "--version"], _stdlib_concurrent_dir(), tmp_path)
        assert started.returncode == 0, started.stderr
        assert started.stdout == f"{version_line()}\n"

    def test_report_names_module_entry_and_fix(self) -> None:
        shadow = stdlib_shadow.ShadowedModule(
            name="concurrent",
            resolved="/home/u/concurrent/__init__.py",
            path_entry="/home/u",
            entry_kind="launch directory",
        )
        text = stdlib_shadow.format_shadow_report([shadow])
        assert "concurrent -> '/home/u/concurrent/__init__.py'" in text
        assert "'/home/u' (launch directory)" in text
        # The remedy names the detected package directory, not a hardcoded
        # example: a user shadowed by ~/json must not be told to move ~/concurrent.
        assert "mv '/home/u/concurrent' '/home/u/concurrent.bak'" in text
        module_shadow = stdlib_shadow.ShadowedModule(
            name="types",
            resolved="/proj/types.py",
            path_entry="/proj",
            entry_kind="launch directory",
        )
        assert "mv '/proj/types.py' '/proj/types.py.bak'" in stdlib_shadow.format_shadow_report(
            [module_shadow]
        )

    def test_remedy_is_shell_safe_or_absent(self, tmp_path: Path) -> None:
        """The path is attacker-named and the line is meant to be pasted. An
        apostrophe plus `$(...)` must stay inert inside the command (repr-style
        quoting would switch to double quotes and let the substitution run);
        control characters or non-ASCII yield NO command at all. The quoting is
        proven by handing the words to a real POSIX shell with substitution
        enabled, not by re-implementing the shell's grammar in the test."""
        marker = tmp_path / "pwned"
        hostile_dir = f"/tmp/it's $(touch {marker})"
        hostile = stdlib_shadow.ShadowedModule(
            "json", f"{hostile_dir}/json/__init__.py", hostile_dir, "PYTHONPATH"
        )
        cmd = stdlib_shadow.remedy_command(hostile)
        assert cmd is not None and cmd.startswith("mv ")
        sh = shutil.which("bash") or shutil.which("sh")
        if sh is None:
            pytest.skip("no POSIX shell on this host")
        res = subprocess.run(
            [sh, "-c", "set -- " + cmd[len("mv ") :] + '; printf "%s\\n" "$@"'],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            cwd=tmp_path,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.splitlines() == [f"{hostile_dir}/json", f"{hostile_dir}/json.bak"]
        assert not marker.exists(), "the substitution ran: the remedy is pasteable-unsafe"
        for bad in ("/tmp/\x1b[31m/json/__init__.py", "/home/\u7528\u6237/json/__init__.py"):
            shadow = stdlib_shadow.ShadowedModule("json", bad, "/x", "PYTHONPATH")
            assert stdlib_shadow.remedy_command(shadow) is None
            text = stdlib_shadow.format_shadow_report([shadow])
            assert "mv " not in text
            text.encode("ascii")
        # Printed before ensure_utf8_console() on the console-script path.
        text.encode("ascii")

    def test_report_escapes_hostile_and_non_ascii_paths(self) -> None:
        """A path is caller-chosen bytes and this prints before the console is
        UTF-8 on Windows: control characters and non-ASCII must both be escaped,
        or the refusal itself becomes a terminal write or a UnicodeEncodeError."""
        shadow = stdlib_shadow.ShadowedModule(
            name="json",
            resolved="/home/\u7528\u6237/json/__init__.py",
            path_entry="/home/\x1b[31mevil",
            entry_kind="PYTHONPATH",
        )
        text = stdlib_shadow.format_shadow_report([shadow])
        assert "\x1b" not in text
        assert "\\x1b" in text
        assert "\\u7528" in text
        text.encode("ascii")

    def test_module_imports_stdlib_only(self) -> None:
        """Same invariant ``_bootstrap`` pins on ``dep_sync``: this module runs from
        the entry points before the package's dependencies are known to exist."""
        roots = _import_roots(stdlib_shadow.__file__)
        third_party = roots - set(sys.stdlib_module_names)
        assert (
            not third_party
        ), f"stdlib_shadow must import stdlib only; found {sorted(third_party)}"

    def test_module_imports_nothing_the_entry_points_have_not_already_loaded(self) -> None:
        """The probe inspects the launch directory; a fresh stdlib import here would
        execute that name FROM that directory before the refusal. So the module may
        import only what a bare interpreter already holds in ``sys.modules`` plus
        ``importlib``, which both entry points import before it (``_bootstrap``
        directly, ``__main__`` through ``platform_compat``). ``__future__`` counts:
        ``from __future__ import ...`` imports that module at run time."""
        roots = _import_roots(stdlib_shadow.__file__)
        res = subprocess.run(
            [sys.executable, "-c", "import sys; print(repr(sorted(sys.modules)))"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        assert res.returncode == 0, res.stderr
        preloaded = set(ast.literal_eval(res.stdout.strip())) | {"importlib"}
        fresh = roots - preloaded
        assert (
            not fresh
        ), f"stdlib_shadow imports names the entry points have not loaded: {sorted(fresh)}"


class TestEntryRefusal:
    def test_module_entry_refuses_from_shadowing_directory(
        self, shadowing_home: Path, tmp_path: Path
    ) -> None:
        """``python -m kiro_crew`` run from the stray directory names the cause and
        exits 2 instead of printing a version string it would later contradict."""
        res = _run(["-m", "kiro_crew", "--version"], shadowing_home, tmp_path)
        assert res.returncode == stdlib_shadow.SHADOW_EXIT_STATUS, res.stdout + res.stderr
        assert "Refusing to start" in res.stderr
        assert "concurrent -> '" in res.stderr
        assert "launch directory" in res.stderr
        assert __version__ not in res.stdout

    def test_module_entry_under_safe_path_starts(
        self, shadowing_home: Path, tmp_path: Path
    ) -> None:
        """What the launchers' ``-P`` buys: the same directory, a normal start."""
        res = _run(["-P", "-m", "kiro_crew", "--version"], shadowing_home, tmp_path)
        assert res.returncode == 0, res.stderr
        assert res.stdout == f"{version_line()}\n"

    def test_bootstrap_refuses_before_importing_cli(
        self, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        from kiro_crew import _bootstrap

        shadow = stdlib_shadow.ShadowedModule("json", "/x/json/__init__.py", "/x", "PYTHONPATH")
        monkeypatch.setattr(stdlib_shadow, "find_shadowed_stdlib", lambda: [shadow])

        def _must_not_import() -> None:
            raise AssertionError("cli imported despite a shadowed stdlib")

        monkeypatch.setattr(_bootstrap, "_import_cli", _must_not_import)
        monkeypatch.setattr(_bootstrap, "reexec_in_utf8_mode", lambda: None)
        monkeypatch.setattr(sys, "argv", ["kirocrew", "doctor"])
        with pytest.raises(SystemExit) as exc:
            _bootstrap.main()
        assert exc.value.code == stdlib_shadow.SHADOW_EXIT_STATUS
        err = capsys.readouterr().err
        assert "json -> '/x/json/__init__.py'" in err
        assert "(PYTHONPATH)" in err


class TestDoctorRow:
    def test_shadow_is_an_issue(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        from kiro_crew import cli_doctor

        shadow = stdlib_shadow.ShadowedModule(
            "concurrent", "/home/u/concurrent/__init__.py", "/home/u", "launch directory"
        )
        monkeypatch.setattr(stdlib_shadow, "find_shadowed_stdlib", lambda: [shadow])
        issues: list[str] = []
        cli_doctor._doctor_import_path(issues)
        out = capsys.readouterr().out
        assert "❌ concurrent shadowed by '/home/u/concurrent/__init__.py'" in out
        assert "'/home/u' (launch directory)" in out
        assert issues == ["stdlib shadowed"]

    def test_clean_is_not_an_issue(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        from kiro_crew import cli_doctor

        monkeypatch.setattr(stdlib_shadow, "find_shadowed_stdlib", lambda: [])
        issues: list[str] = []
        cli_doctor._doctor_import_path(issues)
        out = capsys.readouterr().out
        assert "import path: ✅ stdlib intact" in out
        assert issues == []


class TestLaunchersPassSafePath:
    """A revert of one launcher's ``-P`` is a silent regression; pin each spelling."""

    def test_posix_launcher(self) -> None:
        text = _BUILD_DESKTOP.read_text(encoding="utf-8")
        m = re.search(r"cat > \"\$out/bin/kirocrew\" <<'LAUNCH'\n(.*?)\nLAUNCH\n", text, re.DOTALL)
        assert m, "POSIX launcher heredoc not found"
        assert re.search(
            r'^exec "\$DIR/python3\.12" -B -s -P -m kiro_crew "\$@"$', m.group(1), re.M
        ), m.group(1)

    def test_windows_cmd_shim(self) -> None:
        text = _BUILD_DESKTOP.read_text(encoding="utf-8")
        assert 'python.exe" -B -s -P -m kiro_crew %%*' in text

    def test_electron_windows_direct_spawn(self) -> None:
        recovery = _GATEWAY_RECOVERY.read_text(encoding="utf-8")
        assert 'args: ["-B", "-s", "-P", "-m", "kiro_crew", ...subArgs],' in recovery
        supervisor = _GATEWAY_SUPERVISOR.read_text(encoding="utf-8")
        assert re.search(
            r"\{ bin: spawnBin, args: spawnArgs \} = gatewayCliInvocation\(\s*bin,\s*\[\"gateway\"",
            supervisor,
        ), "the gateway spawn must take its argv from gatewayCliInvocation"

    def test_ci_windows_replicas_match_the_shipped_shape(self) -> None:
        """`build.yml` writes its own copy of the .cmd shim (declared byte-identical
        in shape to `build_backend_windows`'s) and the installer test spawns the
        gateway the way the Electron supervisor does; a flag present in production
        and absent in the replica means CI boots a launch shape production no
        longer writes."""
        build_yml = _BUILD_YML.read_text(encoding="utf-8")
        assert SHIM_IN_BUILD_YML in build_yml
        installer = _WIN_INSTALLER_TEST.read_text(encoding="utf-8")
        assert '"-B", "-s", "-P", "-m", "kiro_crew", "gateway"' in installer
        smoke = _WIN_SMOKE.read_text(encoding="utf-8")
        assert '"-B", "-s", "-P", "-m", "kiro_crew", "gateway"' in smoke

    def test_every_self_launch_enters_the_module_with_safe_path(self) -> None:
        """Every place Kiro Crew spawns or execs ITSELF through `-m kiro_crew...`
        passes `-P`: the launchers, the restart re-exec, the pod unit, the
        dev-fleet CLI, the jail re-exec, the setup respawn, the test harness, the
        container supervisor, the MCP gatewayd and the computer-use overlay. A
        new spelling without it is the same class as the field failure, so the
        ratchet is over the whole source tree, not a list -- reading argv across
        line breaks, and matching the dotted submodule spellings and the module
        constants (`_GATEWAYD_MODULE`, `OVERLAY_MODULE`, `_STUB_MODULE`) as well
        as the literal package."""
        pattern = re.compile(r'"-m",\s*(?:"kiro_crew|_GATEWAYD_MODULE|OVERLAY_MODULE|_STUB_MODULE)')
        offenders: list[str] = []
        for path in (_SRC / "kiro_crew").rglob("*.py"):
            posix = path.as_posix()
            if "/tests/" in posix or "/container_tests/" in posix or path.name.startswith("test_"):
                continue
            rel = path.relative_to(_SRC).as_posix()
            text = path.read_text(encoding="utf-8")
            for m in pattern.finditer(text):
                # Look back to the start of the same argv call (a launcher may
                # comment each flag on its own line), else a short window for
                # a bare tuple such as BACKEND_LAUNCHER.
                call = text.rfind("isolated_python_argv(", 0, m.start())
                window = text[call if call != -1 else max(0, m.start() - 120) : m.start()]
                if '"-P",' in window:
                    continue
                if "expected_args" in text[max(0, m.start() - 200) : m.start()]:
                    continue  # mcp_discovery's matcher READS an argv, it spawns nothing
                lineno = text.count("\n", 0, m.start()) + 1
                offenders.append(f"{rel}:{lineno}")
        assert not offenders, "\n".join(offenders)

    def test_home_cwd_respawn_keeps_home_off_sys_path(self) -> None:
        """`_spawn_detached_gateway` is the one in-process `-m kiro_crew` fallback
        that hardcodes `cwd=Path.home()` -- the exact launch shape of the field
        failure -- so it passes `-P` like the launchers do."""
        text = _CLI_SERVER.read_text(encoding="utf-8")
        assert 'isolated_python_argv("-P", "-m", "kiro_crew", "gateway")' in text

    def test_self_containment_probes_use_the_shipped_argv(self) -> None:
        """The build's self-containment check runs the exact launcher argv, so a
        flag the launcher passes that the probe omits is a contract nobody
        verified at build time."""
        text = _BUILD_DESKTOP.read_text(encoding="utf-8")
        assert '"$out/bin/python3.12" -B -s -P -m kiro_crew --version' in text
        assert '"$out/python.exe" -B -s -P -m kiro_crew --version' in text

    def test_installed_python_launches_pass_no_bytecode(self) -> None:
        """Every Python child launched from the installed package passes ``-B``.

        Bytecode written inside a code-signed macOS ``.app`` invalidates its
        signature. The launchers, relocated console scripts, Electron spawns
        and direct isolated backend children are pinned here as launch shapes
        rather than a file list, so a new spelling without ``-B`` fails with
        the exact file and line.
        """
        problems: list[str] = []

        def require_b(label: str, flags: str) -> None:
            if "-B" not in flags.split():
                problems.append(f"{label}: Python launch lacks -B: {flags.strip()!r}")

        build = _BUILD_DESKTOP.read_text(encoding="utf-8")
        launcher = re.search(
            r"cat > \"\$out/bin/kirocrew\" <<'LAUNCH'\n(.*?)\nLAUNCH\n", build, re.DOTALL
        )
        assert launcher, "POSIX launcher heredoc not found"
        for line in launcher.group(1).splitlines():
            if line.startswith("exec ") and "-m kiro_crew" in line:
                require_b(
                    "packaging/build-desktop.sh POSIX launcher", line.split("-m kiro_crew")[0]
                )
        for lineno, line in enumerate(build.splitlines(), 1):
            if ("python3.12" in line or "python.exe" in line) and "-m kiro_crew" in line:
                require_b(f"packaging/build-desktop.sh:{lineno}", line.split("-m kiro_crew")[0])

        posix = _RELOCATE_POSIX.read_text(encoding="utf-8")
        header = re.search(
            r"""f'exec "\$\(dirname -- "\$0"\)/\{interpreter_name\}" (?P<flags>[^\n]*?)"\$0" "\$@"\\n'""",
            posix,
        )
        assert header, "relocate_posix_scripts.py header not found"
        require_b("packaging/relocate_posix_scripts.py", header.group("flags"))

        windows = _RELOCATE_WINDOWS.read_text(encoding="utf-8")
        bootstrap = re.search(
            r"subprocess\.call\(\[sys\.executable,(?P<flags>[^\]]*?)script\]", windows
        )
        assert bootstrap, "relocate_windows_scripts.py bootstrap not found"
        if '"-B"' not in bootstrap.group("flags"):
            problems.append("packaging/relocate_windows_scripts.py: bootstrap lacks -B")
        if not re.search(r"_SHEBANG = b\'#!.* -B\\n\'", windows):
            problems.append("packaging/relocate_windows_scripts.py: launcher shebang lost -B")

        recovery = _GATEWAY_RECOVERY.read_text(encoding="utf-8")
        invocation = re.search(r"function gatewayCliInvocation\(.*?\n}", recovery, re.DOTALL)
        assert invocation, "gatewayCliInvocation not found"
        args = re.search(r"args: \[(.*?)\]", invocation.group(0))
        if not (args and '"-B"' in args.group(1)):
            problems.append("gatewayCliInvocation: unwrapped python args lost -B")

        linux = _LINUX_DESKTOP.read_text(encoding="utf-8")
        helper = re.search(r"function runMetadataHelper\(.*?\n}", linux, re.DOTALL)
        assert helper, "runMetadataHelper not found"
        spawn = re.search(r"spawnSync\(\s*python, \[(.*?)\]", helper.group(0), re.DOTALL)
        if not (spawn and '"-B"' in spawn.group(1)):
            problems.append("runMetadataHelper: python args lost -B")

        build_yml = _BUILD_YML.read_text(encoding="utf-8")
        for lineno, line in enumerate(build_yml.splitlines(), 1):
            if "python.exe" in line and "-m kiro_crew" in line:
                require_b(f".github/workflows/build.yml:{lineno}", line.split("-m kiro_crew")[0])
        for path, label in (
            (_WIN_INSTALLER_TEST, "installer test"),
            (_WIN_SMOKE, "Windows smoke"),
        ):
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), 1):
                if '"-m", "kiro_crew"' in line and '"-B"' not in line:
                    problems.append(f"{label}:{lineno}: bundled Python launch lacks -B")
        # CI replicas must keep the launchers' shape, including the one flag
        # they copy verbatim.
        for path in (_WIN_INSTALLER_TEST, _WIN_SMOKE):
            if '"-B", "-s", "-P", "-m", "kiro_crew"' not in path.read_text(encoding="utf-8"):
                problems.append(f"{path.name}: CI bundled Python shape lost -B")

        sources: dict[str, str] = {}
        for path in sorted((_SRC / "kiro_crew").rglob("*.py")):
            posix_name = path.as_posix()
            if (
                "/tests/" in posix_name
                or "/container_tests/" in posix_name
                or path.name.startswith("test_")
            ):
                continue
            text = path.read_text(encoding="utf-8")
            if not any(
                token in text
                for token in (
                    "sys.executable",
                    '"-I"',
                    "'-I'",
                    '"-S"',
                    "'-S'",
                    '"-m"',
                    "'-m'",
                    "interpreter",
                )
            ) and not re.search(
                r'^[A-Za-z_]\w*\s*(?::[^=\n]+)?=\s*["\'](?:kiro_crew\.|kirocrew_)',
                text,
                re.MULTILINE,
            ):
                continue
            sources[path.relative_to(_SRC).as_posix()] = text
        problems.extend(_direct_python_argv_problems(sources))

        assert not problems, "bundled Python launch writes bytecode:\n" + "\n".join(problems)

    def test_direct_python_argv_scan_catches_all_launch_shapes(self) -> None:
        """The AST ratchet itself catches direct argv built outside a literal.

        Positional spawn arguments, ``*interpreter_prefix()``, an expanded
        constant tuple, ``-m kiro_crew.*`` submodules (literal or imported) and
        ``command``/``args`` dict pairs must all be seen, or a future spawn
        could bypass the no-bytecode rule silently.
        """

        def scan(text: str, extra: dict[str, str] | None = None) -> list[str]:
            sources = {"kiro_crew/sample.py": text}
            if extra:
                sources.update(extra)
            return _direct_python_argv_problems(sources)

        assert scan("""
import sys
async def start(sandbox, supervised_tree):
    await sandbox.create_subprocess_limited(
        *supervised_tree.supervisor_interpreter_prefix(), "-I", "-S", "-c", "pass"
    )
""")
        assert scan("""
import sys
async def start(sandbox):
    await sandbox.create_subprocess_limited(sys.executable, "-I", "-c", "pass")
""")
        assert scan("""
import sys
_ISOLATED = ("-I",)
def argv():
    return [sys.executable, *_ISOLATED, "-m", "pip", "install"]
""")
        assert not scan("""
import sys
_ISOLATED = ("-I", "-B")
def argv():
    return [sys.executable, *_ISOLATED, "-m", "pip", "install"]
""")
        assert scan("""
import sys
def facade():
    return {"command": sys.executable, "args": [
        "-P", "-m", "kiro_crew.channel_host", "connect"
    ]}
""")
        assert not scan("""
import sys
def facade():
    return {"command": sys.executable, "args": [
        "-B", "-P", "-m", "kiro_crew.channel_host", "connect"
    ]}
""")
        stub_module = {
            "kiro_crew/mcp_gateway/__init__.py": 'STUB_MODULE = "kiro_crew.mcp_gateway.stub"\n'
        }
        assert scan(
            """
import sys
from kiro_crew.mcp_gateway import STUB_MODULE
def probe():
    return [sys.executable, "-m", STUB_MODULE]
""",
            stub_module,
        )
        assert not scan(
            """
import sys
from kiro_crew.mcp_gateway import STUB_MODULE
def probe():
    return [sys.executable, "-B", "-m", STUB_MODULE]
""",
            stub_module,
        )
        assert not scan("""
from kiro_crew import platform_compat
def argv():
    return [*platform_compat.isolated_python_argv("-P", "-m", "kiro_crew.channel_host")]
""")
