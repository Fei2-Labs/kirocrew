"""Claude-backend paths and the tool-gate routing probe.

The claude-agent-acp adapter decides per tool call whether to ask the client for
permission, and it takes that from ``permissions.defaultMode`` in a per-session
``<work_dir>/.claude/settings.local.json``. ``default`` routes every decision
back over ACP as ``session/request_permission``, which is the only path that
reaches Kiro Crew's PreToolUse gate. ``auto`` is the SDK's auto-accept mode: the
adapter approves on its own and the gate is never consulted.

This module writes nothing. The served Claude client owns that file: it writes
the per-session seed, records it in :mod:`kiro_crew.acp.seed_provenance` and
removes it on reset. With no mode requested the seed names no ``defaultMode``,
so the session starts in the user's own mode; with
``KIROCREW_CC_PIN_INHERITED_MODE`` on, the client moves an approving start to
``default`` before the first prompt. The routing probe reads
the file back and reports that pin when the file names no mode. The adapter is
not selectable through the enforced routing set.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from kiro_crew.acp.codex import Verdict
from kiro_crew.acp.settings_io import read_text as read_settings_text
from kiro_crew.acp.types import CC_PERMISSION_MODE_AUTO, CC_PERMISSION_MODE_DEFAULT
from kiro_crew.agent_sdk.backends import CC_PIN_INHERITED_MODE_ENV, resolve_cc_pin_inherited_mode

logger = logging.getLogger(__name__)

# Modes under which the adapter approves tool calls itself, so no
# session/request_permission is emitted and the gate never runs.
PERMISSION_BYPASS_MODES = frozenset({CC_PERMISSION_MODE_AUTO, "bypassPermissions"})

# The one mode that routes every decision back to Kiro Crew.
PERMISSION_ROUTED_MODES = frozenset({CC_PERMISSION_MODE_DEFAULT})


def local_settings_path(work_dir: Path | str) -> Path:
    """The per-session settings file the adapter reads its mode from."""
    return Path(work_dir) / ".claude" / "settings.local.json"


def configured_permission_mode(work_dir: Path | str) -> str:
    """Return ``permissions.defaultMode`` as written, or ``""``.

    ``""`` covers a missing file, unreadable file, malformed JSON, and a mode of a
    non-string type — every case where the value cannot be established, which the
    caller must not conflate with a safe default.
    """
    path = local_settings_path(work_dir)
    try:
        raw = read_settings_text(path)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        logger.warning("Could not read %s: %s", path, exc)
        return ""
    try:
        data = json.loads(raw)
    except ValueError as exc:
        logger.warning("Could not parse %s: %s", path, exc)
        return ""
    if not isinstance(data, dict):
        return ""
    permissions = data.get("permissions")
    if not isinstance(permissions, dict):
        return ""
    mode = permissions.get("defaultMode")
    return mode if isinstance(mode, str) and mode else ""


def routing_verdict(work_dir: Path | str) -> tuple[Verdict, str]:
    """Decide whether claude tool calls will reach the PreToolUse gate.

    Reads the file back rather than trusting that a write happened: the seed is
    best-effort and companion-attached, its failure is only logged, and a mode
    assumed-but-not-present is precisely the case that silently disables the gate.
    """
    path = local_settings_path(work_dir)
    mode = configured_permission_mode(work_dir)

    if not mode and resolve_cc_pin_inherited_mode():
        return (
            Verdict.ROUTED,
            f"no permissions.defaultMode in {path}; {CC_PIN_INHERITED_MODE_ENV} moves an "
            "approving starting mode to default before the first prompt",
        )
    if not mode:
        return (
            Verdict.INDETERMINATE,
            f"no permissions.defaultMode in {path}, so the adapter uses its own "
            "default mode, which Kiro Crew does not set",
        )
    if mode in PERMISSION_BYPASS_MODES:
        return (
            Verdict.BYPASSED,
            f"permissions.defaultMode={mode} lets the adapter approve tool calls " "without asking",
        )
    if mode in PERMISSION_ROUTED_MODES:
        return (Verdict.ROUTED, f"permissions.defaultMode={mode}")
    # An unrecognized mode is not assumed safe: the adapter may add one that
    # auto-approves, and defaulting to ROUTED would silently adopt it.
    return (
        Verdict.INDETERMINATE,
        f"unrecognized permissions.defaultMode={mode} in {path}",
    )


def remediation_hint(work_dir: Path | str) -> str:
    """What an operator must do to make the gate reachable."""
    del work_dir  # the per-session seed is the client's; there is no file to edit
    return (
        f"Set {CC_PIN_INHERITED_MODE_ENV}=1 so a session that "
        "inherits an approving mode is moved to default before the first prompt."
    )


def signin_hint() -> str:
    return (
        "Sign in with the Claude CLI on this host; Kiro Crew stores no credential "
        "for this backend and reads none."
    )


__all__ = [
    "PERMISSION_BYPASS_MODES",
    "PERMISSION_ROUTED_MODES",
    "configured_permission_mode",
    "local_settings_path",
    "remediation_hint",
    "routing_verdict",
    "signin_hint",
]
