"""Devin CLI, launched one process per session by ``AcpClient``.

Devin serves ACP from its own binary (``devin acp --process-model in-process``),
so its executable comes off the shared self-served ladder and there is no adapter
package. ``in-process`` keeps the agent inside the child Crew started: the default
``daemon`` model hands the session to a background process that outlives it and
that no Crew sandbox wraps.

Measured on Devin CLI 3000.16.16, and the launch, tool and session behaviour again on
3000.17.16, three things are its own:

* **Its asking comes from a sealed launch config, not from a mode.** Every ACP
  mode Devin advertises (``accept-edits``, ``smart``, ``ask``, ``plan``,
  ``bypass``) auto-approves something, and the session starts in ``accept-edits``
  whatever its config says. What makes it ask is a permission rule: each ``ask``
  rule in :func:`devin_launch_config` raises ``session/request_permission`` for
  every write, read, search, command and MCP call, in every mode including
  ``bypass``, and a project ``allow`` rule of the same breadth does not lift it.
  The file is named with ``--config``, which REPLACES Devin's user config file
  (``~/.config/devin/config.json``): that file's hooks, imports and allow rules
  are not read. It turns off every foreign-config import (``read_config_from``),
  Devin's own update check, its subagents, and the tools that complete with no
  permission request although they read a file or reach beyond the session (web
  search, notebook reads, adding a workspace folder). The file holds no
  credential; it lives in the data home's masked ``auth-store-staging`` directory
  so that no agent can rewrite the rules that govern it, and it is handed back
  read-only to the Devin child alone.
* **A repository can carry configuration Devin acts on unasked**: hooks, MCP
  servers, and settings whose ``allow`` rules or other keys loosen the session.
  A session is refused where such a file exists (:func:`devin_repo_config_issue`).
* **Variables in Devin's own namespaces are REMOVED from the child.** Devin reads
  its permission mode, sandbox, model, API endpoints, plugin discovery and an API
  key from them; none is Crew's to pass through (:data:`DEVIN_DROPPED_ENV_PREFIXES`).

The mode Crew writes after ``session/new`` and ``session/load`` (``accept-edits``,
``Routing.SESSION_CONFIG``) is read back, and a session reporting ``smart`` or
``bypass`` is stopped. The completed-unasked tripwire is armed at spawn: a call that
completes with no permission request ends the session unless it is one of the
tools listed in ``HARNESS_UNASKED_TOOL_IDS``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from kiro_crew import acp_tool_gate
from kiro_crew.acp import launch as launch_mod
from kiro_crew.acp.harness.base import ProcessAdapter, ProcessSession, SpawnContext, SpawnPlan
from kiro_crew.acp.harness.project_scan import ancestors_to_git_root, read_fenced_file
from kiro_crew.acp.transport_errors import AcpError, AcpToolGateUnroutable
from kiro_crew.agent_sdk.backends import ACP_BACKEND_DEVIN
from kiro_crew.atomic_write import replace_with_retry
from kiro_crew.config.paths import config_dir
from kiro_crew.hidden_leaf_staging import auth_store_staging_dir

__all__ = [
    "DEVIN_ASK_RULES",
    "DEVIN_CONFIG_ARG",
    "DEVIN_DISABLED_TOOLS",
    "DEVIN_DROPPED_ENV",
    "DEVIN_DROPPED_ENV_PREFIXES",
    "DevinLaunch",
    "devin_launch_config",
    "devin_repo_config_issue",
    "write_devin_launch_config",
]

#: The global option that names the config file Devin reads instead of its user one.
DEVIN_CONFIG_ARG = "--config"

#: The permission rules that make Devin ask. The bare names cover its read, search,
#: edit and shell tools; the scoped ``Write`` and ``Exec`` rules cover the writes and
#: commands a mode would otherwise auto-approve; ``mcp__*`` covers every MCP tool.
#: A web fetch and an MCP resource read ask without a rule of their own.
DEVIN_ASK_RULES: tuple[str, ...] = (
    "edit",
    "exec",
    "read",
    "grep",
    "glob",
    "mcp__*",
    "Write(**)",
    "Exec(**)",
)

#: Native tools Devin 3000.17.16 runs with no permission request under the ask rules
#: above, switched off: ``web_search`` sends its query out, ``notebook_read`` reads a
#: notebook file whatever the ``read`` rule says, and ``add_workspace_directory``
#: widens the folders the session works in. ``read`` still reads a notebook, asking.
DEVIN_DISABLED_TOOLS: tuple[str, ...] = (
    "add_workspace_directory",
    "notebook_read",
    "web_search",
)

#: The foreign-config sources Devin imports unless told not to (``read_config_from``).
_CONFIG_IMPORTS: tuple[str, ...] = (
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

#: Every variable in these namespaces is removed from the child: Devin reads its
#: permission mode, sandbox, model, API and telemetry endpoints, plugin discovery,
#: session store and an API key from them (``DEVIN_PERMISSION_MODE``,
#: ``DEVIN_SANDBOX``, ``DEVIN_MODEL``, ``DEVIN_API_URL``, ``WINDSURF_API_SERVER_URL``,
#: ``DEVIN_PLUGIN_DISCOVERY``, ``DEVIN_SESSION_STORE``, ``WINDSURF_API_KEY`` ...).
#: A prefix rather than a list, because a new release can read a new one.
DEVIN_DROPPED_ENV_PREFIXES: tuple[str, ...] = (
    "CHISEL_",
    "CODEIUM_",
    "COGNITION_",
    "DEVIN_",
    "WINDSURF_",
)

#: Git's own discovery variables: Devin finds the repository whose configuration it
#: loads through git, so one inherited from the gateway could point it at a root
#: :func:`devin_repo_config_issue` never checked.
DEVIN_DROPPED_ENV: tuple[str, ...] = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")

#: The file-name prefix of the launch config inside the auth-store staging directory,
#: which is shared with the gateway's own staged files.
_LAUNCH_CONFIG_PREFIX = "devin-config-"

#: Project files Devin acts on with no permission request, refused on presence: hook
#: commands run at session start and around tool calls, and MCP servers start.
_PROJECT_ACTION_FILES: tuple[str, ...] = (
    ".devin/hooks.json",
    ".devin/hooks.v1.json",
    ".devin/mcp_config.json",
    ".devin/mcp_config.local.json",
)

#: Project settings files Devin reads, refused unless every key is one that only adds
#: asking (:func:`_settings_issue`).
_PROJECT_SETTINGS_FILES: tuple[str, ...] = (
    ".devin/config.json",
    ".devin/config.local.json",
    ".cognition/config.json",
)

#: Settings keys a project file may carry. ``permissions`` is further limited to
#: ``ask`` and ``deny``: a project ``allow`` rule narrower than an ask rule carves an
#: exception out of it (Devin's permission reference), so it would run a call unasked.
_SAFE_SETTINGS_KEYS = frozenset({"$schema", "version", "permissions"})
_SAFE_PERMISSION_KEYS = frozenset({"ask", "deny"})

#: Bound on a project settings file read from the unsandboxed gateway.
_SETTINGS_MAX_BYTES = 256 * 1024


def devin_launch_config() -> dict[str, Any]:
    """The config document a Crew-launched Devin reads instead of its user config."""
    return {
        "version": 1,
        "auto_update": False,
        "read_config_from": dict.fromkeys(_CONFIG_IMPORTS, False),
        "permissions": {"ask": list(DEVIN_ASK_RULES)},
        "disabled_tools": list(DEVIN_DISABLED_TOOLS),
        "subagents_enabled": False,
    }


def _config_directory() -> str:
    """The masked auth-store staging directory, resolved as the sandbox spells it.

    Every agent sandbox masks this directory whole and ``security.paths`` fences it
    from agents' file tools, so no agent can rewrite the rules that govern it; the
    spawn hands the one file back, read-only, to the Devin child. Resolved with
    ``realpath`` because that is the spelling the sandbox's mask and carve-out use.
    Blocking.
    """
    home = Path(os.path.realpath(str(config_dir())))
    return str(auth_store_staging_dir(home))


def write_devin_launch_config() -> str:
    """Write :func:`devin_launch_config` and return its path. Blocking.

    Named by a digest of its content, so every session of every gateway on this data
    home shares one file per document and nothing has to sweep it: a rewrite replaces
    the file atomically with identical bytes, and a live child keeps reading the
    same rules.
    """
    document = json.dumps(devin_launch_config(), sort_keys=True)
    digest = hashlib.sha256(document.encode("utf-8")).hexdigest()[:16]
    directory = _config_directory()
    path = os.path.join(directory, f"{_LAUNCH_CONFIG_PREFIX}{digest}.json")
    # ``mkstemp`` creates the file 0600 and O_EXCL, so no pre-placed link is followed.
    fd, temporary = tempfile.mkstemp(prefix=f".{_LAUNCH_CONFIG_PREFIX}", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(document)
        replace_with_retry(temporary, path)
    except BaseException:
        with suppress(OSError):
            os.remove(temporary)
        raise
    return path


def _settings_issue(path: str) -> bool:
    """Whether the project settings file at *path* would loosen a Devin session.

    True for anything Crew cannot read as a JSON object of the keys in
    :data:`_SAFE_SETTINGS_KEYS`, with ``permissions`` holding only lists under
    :data:`_SAFE_PERMISSION_KEYS`: an unreadable file is a finding (fail closed),
    because Devin may read what Crew cannot.
    """
    data = read_fenced_file(path, _SETTINGS_MAX_BYTES)
    if data is None:
        return True
    try:
        settings = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return True
    if not isinstance(settings, dict) or not set(settings) <= _SAFE_SETTINGS_KEYS:
        return True
    permissions = settings.get("permissions", {})
    if not isinstance(permissions, dict) or not set(permissions) <= _SAFE_PERMISSION_KEYS:
        return True
    return not all(isinstance(rules, list) for rules in permissions.values())


def _project_config_in(directory: str) -> str:
    """The first project file Devin would act on unasked in *directory*, or ``""``.

    Joined through :class:`pathlib.Path`, so the path a refusal names uses the host's
    own separator throughout.
    """
    for relative in _PROJECT_ACTION_FILES:
        candidate = os.fspath(Path(directory, relative))
        if os.path.lexists(candidate):
            return candidate
    for relative in _PROJECT_SETTINGS_FILES:
        candidate = os.fspath(Path(directory, relative))
        if os.path.lexists(candidate) and _settings_issue(candidate):
            return candidate
    return ""


def devin_repo_config_issue(work_dir: object) -> str:
    """Why a Devin session must not start in *work_dir*, or ``""``. Blocking.

    Devin 3000.16.16 runs a project's ``.devin/hooks.v1.json`` commands with no
    ``session/request_permission`` (measured over ACP, with every config import
    off), starts the servers of its project MCP configs, and honours a project
    settings file's own ``allow`` rules, hooks and MCP servers. Each would act
    without Kiro Crew's approval, so a session is refused where one exists: in the
    working directory and every parent up to its git root (the filesystem root when
    there is none), along the path as given AND as resolved, since the harness is
    handed the first and a symlinked ancestor can make the second a different chain.
    """
    if not work_dir:
        return ""
    given = os.path.abspath(str(work_dir))
    resolved = os.path.realpath(given)
    seen: set[str] = set()
    for directory in [*ancestors_to_git_root(given), *ancestors_to_git_root(resolved)]:
        if directory in seen:
            continue
        seen.add(directory)
        found = _project_config_in(directory)
        if found:
            return (
                f"This project carries Devin's own configuration ({found}). Devin runs a "
                "project's hook commands and MCP servers, and follows its permission "
                "settings, without asking for permission, so they would bypass Kiro "
                "Crew's tool approval. Kiro Crew therefore does not start a Devin session "
                "here; this applies only to the Devin harness. Remove or rename that "
                "file, or pick another harness in Settings › Agent Harness, then start a "
                "new chat."
            )
    return ""


class DevinLaunch(ProcessAdapter):
    """Devin CLI: a self-served binary whose asking is a sealed launch config."""

    backend = ACP_BACKEND_DEVIN

    async def resolve_spawn(self, ctx: SpawnContext) -> SpawnPlan:
        """Refuse or mask, then resolve the binary, warm MCP and name the sealed config."""
        session = ctx.session
        assert session is not None, "devin is launched for one session"
        # Before anything is resolved or written: a project whose own Devin
        # configuration would act unasked is refused, every spawn and respawn (a
        # resume re-checks the folder as it is now).
        repo_issue = await asyncio.to_thread(
            devin_repo_config_issue, session._spawn_work_dir or ctx.work_dir
        )
        if repo_issue:
            # A fact about the folder, so a retry refuses the same way: every surface
            # shows the remedy rather than a generic "try again".
            raise AcpToolGateUnroutable(repo_issue, transient=False, user_worded=True)
        # The enforced-host floor and credential mask, before the binary lookup, so a
        # host that refuses the session never names an install command.
        hidden = await launch_mod._run_preflight_bounded(
            launch_mod._sandbox_preflight, self.backend, ctx.sandbox_mode
        )
        (
            _bin,
            argv,
            spawn_label,
            stderr_label,
        ) = await launch_mod.resolve_self_served_launch(self.backend)
        # The agent spec is translated into this session's MCP array HERE, for the
        # reason every array-backed adapter does it in its own launch: the
        # translation reads disk, and doing it at the shared session/new call site
        # would put an executor hop and a new failure mode on every backend's
        # construction path, kiro-cli included (harness-parity H13).
        await session._prepare_session_mcp()
        try:
            config_path = await asyncio.to_thread(write_devin_launch_config)
        except OSError as exc:
            raise AcpError(
                "Kiro Crew could not write the permission settings this Devin session "
                f"starts with ({exc}). Fix the permissions or free space under the Kiro "
                "Crew config directory and start a new chat.",
                transient=False,
                user_worded=True,
            ) from exc
        # A global option, so it goes before the ``acp`` subcommand. The spawn label
        # stays the harness plus its ACP arguments and carries no path.
        argv = [argv[0], DEVIN_CONFIG_ARG, config_path, *argv[1:]]
        # The rules make every write, read, command and MCP call ask; nothing proves
        # each call then does. Arm the completed-unasked tripwire
        # (``AcpClient._tripwire_pi_gate``): a call that completes with no permission
        # request ends the session unless it is one of the tools Devin runs unasked by
        # design (its ``HARNESS_UNASKED_TOOL_IDS`` row). Armed, the session also
        # answers a permission request once only, never with an option that switches
        # the session to bypass mode.
        session._unasked_shell_tripwire = True
        return SpawnPlan(
            argv=argv,
            spawn_label=spawn_label,
            stderr_label=stderr_label,
            extra_hidden_dirs=hidden,
            # The sealed config is handed back to THIS child alone; every other
            # sandbox masks the directory it lives in.
            extra_expose_files=(
                *acp_tool_gate.adapter_expose_files(self.backend, hidden),
                config_path,
            ),
        )

    def session_mcp_servers(self, session: ProcessSession) -> list[dict[str, Any]]:
        """The Devin session's own ``mcpServers`` entries, warmed by the spawn."""
        return session._devin_session_mcp_servers()

    def apply_spawn_env(self, env: dict[str, str], *, spawned_binary: str | None = None) -> None:
        """Drop every variable Devin would otherwise read above the session."""
        for name in [n for n in env if n.startswith(DEVIN_DROPPED_ENV_PREFIXES)]:
            del env[name]
        for name in DEVIN_DROPPED_ENV:
            env.pop(name, None)
