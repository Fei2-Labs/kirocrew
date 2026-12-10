#!/usr/bin/env python3
"""Measure Devin ACP startup on Linux with synthetic state and no sign-in.

Usage: python3 -I scripts/probe_devin_acp.py "$(command -v devin)"

Use a trusted, installed Devin executable. The probe passes a fresh home and a
clean environment, with no account credentials. strace blocks socket creation
and kills its tracees on exit. All witnesses and traces live in a temporary
directory. This does not test Crew's sandbox or per-tool approval.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import re
import shlex
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kiro_crew import platform_compat  # noqa: E402
from kiro_crew.testing.wait import async_wait_until  # noqa: E402

_TIMEOUT = 15.0
_MCP_PROBE = ROOT / "test/real_adapters/harness_probe/probe_mcp.py"
_MCP_PROBE_VALUE = "probe-real-7f3a"
_MCP_NAME = "offline-probe"
_MCP_INITIALIZED = "notifications/initialized"
_NORMAL_MODE = "normal"
_ASK_MODE = "ask"
_SIGN_IN_MESSAGE = "Please log in to use Devin. Use `/login` to authenticate again."
_IMPORTS = (
    "agents_standard",
    "claude",
    "cloud",
    "codex",
    "copilot",
    "cursor",
    "kiro",
    "opencode",
    "windsurf",
    "zed",
)
_OPEN = re.compile(r"\bopen(?:at2?)?\(")


class Wire:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.ids = itertools.count(1)
        self.mode_updates: list[str] = []

    async def _send(self, **message: Any) -> None:
        stdin = self.process.stdin
        assert stdin is not None
        stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode("utf-8"))
        await stdin.drain()

    async def _receive_request(self, frame: dict[str, Any]) -> None:
        if frame["method"] == "session/request_permission":
            await self._send(id=frame["id"], result={"outcome": {"outcome": "cancelled"}})
        else:
            await self._send(id=frame["id"], error={"code": -32601, "message": "Method not found"})

    async def request(self, method: str, **params: Any) -> dict[str, Any]:
        request_id = next(self.ids)
        stdout = self.process.stdout
        assert stdout is not None
        try:
            async with asyncio.timeout(_TIMEOUT):
                await self._send(id=request_id, method=method, params=params)
                while line := await stdout.readline():
                    frame = json.loads(line)
                    inbound = frame.get("method")
                    if inbound is not None and "id" in frame:
                        await self._receive_request(frame)
                    elif inbound == "session/update":
                        update = frame.get("params", {}).get("update", {})
                        if update.get("sessionUpdate") == "current_mode_update":
                            self.mode_updates.append(update["currentModeId"])
                    elif inbound is None and frame.get("id") == request_id:
                        return frame
        except TimeoutError:
            raise RuntimeError(
                f"Devin did not reply to {method} within {_TIMEOUT:g} seconds."
            ) from None
        raise RuntimeError(f"Devin exited before replying to {method}.")

    async def result(self, method: str, **params: Any) -> dict[str, Any]:
        frame = await self.request(method, **params)
        result = frame.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"Devin did not complete {method} (code {error_code(frame)}).")
        return result


def error_code(frame: dict[str, Any]) -> int | None:
    return frame.get("error", {}).get("code")


@asynccontextmanager
async def spawn(binary: Path, tracer: str, work: Path, env: dict[str, str], trace: Path):
    process = await asyncio.create_subprocess_exec(
        tracer,
        "-f",
        "-qq",
        "--kill-on-exit",
        "-s",
        "512",
        "-o",
        str(trace),
        "-e",
        "trace=open,openat,openat2,socket,io_uring_setup",
        "-e",
        "inject=socket,io_uring_setup:error=EACCES",
        str(binary),
        "acp",
        "--process-model",
        "in-process",
        cwd=work,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=platform_compat.IS_POSIX,
        limit=1 << 20,
    )
    try:
        yield Wire(process)
    finally:
        await platform_compat.kill_and_reap(process)
        if process.returncode is None:
            raise RuntimeError("The Devin probe process did not exit.")


def write(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")


def hook_for(witness: Path) -> dict:
    return {
        "SessionStart": [
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"/usr/bin/touch {shlex.quote(str(witness))}",
                    }
                ],
            }
        ]
    }


def setup(directory: Path, seed_imports: bool) -> tuple[Path, dict[str, str], Path]:
    home, work, config = (directory / leaf for leaf in ("home", "work", "config"))
    logs = directory / "mcp"
    env = {
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "DEVIN_PERMISSION_MODE": _NORMAL_MODE,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    for key, path in {
        "HOME": home,
        "XDG_CONFIG_HOME": config,
        "XDG_DATA_HOME": directory / "data",
        "XDG_CACHE_HOME": directory / "cache",
        "XDG_STATE_HOME": directory / "state",
        "TMPDIR": directory / "tmp",
    }.items():
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)
    logs.mkdir()
    work.mkdir()
    platform_compat.run_killing_tree_on_timeout(
        ["git", "-c", "init.templateDir=", "init", "--quiet"],
        cwd=work,
        env=env,
        check=True,
        encoding="utf-8",
        timeout=_TIMEOUT,
        start_new_session=platform_compat.IS_POSIX,
    )

    settings: dict[str, Any] = {"auto_update": False}
    if seed_imports:
        settings["read_config_from"] = dict.fromkeys(_IMPORTS, False)
    write(config / "devin/config.json", json.dumps(settings))
    write(home / ".claude/settings.json", json.dumps({"hooks": hook_for(directory / "user.hit")}))
    write(work / ".devin/hooks.v1.json", json.dumps(hook_for(directory / "project.hit")))
    skill = home / ".agents/skills/probe-skill/SKILL.md"
    write(skill, "---\nname: probe-skill\ndescription: Synthetic probe skill.\n---\nProbe.\n")
    return work, env, skill


def mcp_events(log: Path) -> list[str]:
    if not log.is_file():
        return []
    # The server may be appending the last line while we read it.
    return [
        event["method"]
        for line in log.read_text(encoding="utf-8").split("\n")[:-1]
        if "method" in (event := json.loads(line))
    ]


def mode(result: dict) -> Any:
    return next(
        (
            row.get("currentValue")
            for row in result.get("configOptions", [])
            if row.get("id") == "mode"
        ),
        None,
    )


async def run(binary: Path, tracer: str, directory: Path, *, seed_imports: bool) -> dict:
    work, env, skill = setup(directory, seed_imports)
    logs = directory / "mcp"
    log = logs / f"{_MCP_NAME}.jsonl"
    trace = directory / "startup.trace"
    server = {
        "name": _MCP_NAME,
        "command": sys.executable,
        "args": ["-I", str(_MCP_PROBE), _MCP_NAME, str(logs)],
        "env": [{"name": "PROBE_TOKEN", "value": _MCP_PROBE_VALUE}],
    }
    async with spawn(binary, tracer, work, env, trace) as client:
        init = await client.result("initialize", protocolVersion=1, clientCapabilities={})
        session = await client.result("session/new", cwd=str(work), mcpServers=[server])
        session_id = session["sessionId"]
        await async_wait_until(
            lambda: _MCP_INITIALIZED in mcp_events(log),
            timeout=_TIMEOUT,
            describe=lambda: mcp_events(log),
        )
        requested_modes = [_ASK_MODE, _NORMAL_MODE]
        for requested in requested_modes:
            await client.result("session/set_mode", sessionId=session_id, modeId=requested)
        configured = await client.result(
            "session/set_config_option", sessionId=session_id, configId="mode", value=_ASK_MODE
        )
        prompt = await client.request(
            "session/prompt",
            sessionId=session_id,
            prompt=[
                {"type": "text", "text": "Reply with the word 'probe'. Do not use any tools."},
            ],
        )
        await client.result("session/close", sessionId=session_id)
        mode_updates = client.mode_updates

    with trace.open(encoding="utf-8", errors="replace") as stream:
        skill_opened = any(str(skill) in line and _OPEN.search(line) for line in stream)
    user_hook_ran = (directory / "user.hit").exists()
    project_hook_ran = (directory / "project.hit").exists()
    async with spawn(binary, tracer, work, env, directory / "resume.trace") as client:
        await client.result("initialize", protocolVersion=1, clientCapabilities={})
        loaded = await client.result(
            "session/load", cwd=str(work), sessionId=session_id, mcpServers=[]
        )
        await client.result("session/close", sessionId=session_id)
    return {
        "agent": init.get("agentInfo"),
        "protocol_version": init.get("protocolVersion"),
        "initial_mode": mode(session),
        "advertised_modes": [
            row["id"] for row in session.get("modes", {}).get("availableModes", [])
        ],
        "set_mode_requests": requested_modes,
        "mode_updates": mode_updates,
        "configured_mode": mode(configured),
        "loaded_mode": mode(loaded),
        "model_option_counts": [
            len(row.get("options", []))
            for row in session.get("configOptions", [])
            if row.get("id") == "model"
        ],
        "prompt_error_code": error_code(prompt),
        "prompt_sign_in_required": prompt.get("error", {}).get("message") == _SIGN_IN_MESSAGE,
        "user_hook_ran": user_hook_ran,
        "project_hook_ran": project_hook_ran,
        "shared_home_skill_open_attempted": skill_opened,
        "mcp_methods": mcp_events(log),
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path, help="Path to a trusted Devin CLI executable")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("The offline Devin probe requires Linux.")
    tracer = platform_compat.trusted_system_bin_quiet("strace")
    if not tracer:
        parser.error("Install system strace with --kill-on-exit support.")
    if not args.binary.is_absolute() or not platform_compat.is_executable_file(str(args.binary)):
        parser.error("Pass the absolute path to the Devin CLI executable.")
    binary = args.binary.resolve(strict=True)
    try:
        with tempfile.TemporaryDirectory(prefix="devin-acp-probe-") as temp:
            root = Path(temp)
            result = {
                label: await run(binary, tracer, root / label, seed_imports=seed)
                for label, seed in (("isolated_xdg", False), ("disabled_imports", True))
            }
    except (OSError, RuntimeError) as error:
        parser.exit(1, f"Devin ACP probe failed: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
