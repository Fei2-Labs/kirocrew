"""The Devin CLI parts of an ``AcpClient`` session's tool-call and permission handling.

Devin's ``session/request_permission`` frame names the call by its ``toolCallId``
alone: no ``kind``, no ``title``, no ``rawInput``. Everything a gate judges comes
from the ``tool_call`` frame before it, which Devin stamps with the tool's own name
in ``_meta["cognition.ai/inferenceToolName"]`` and, on an MCP call, with
``mcp__<server>__<tool>`` in ``_meta["cognition.ai/toolName"]``. Three things here
carry that frame's facts to the permission event the shared parser builds: the MCP
identity, recovered against the servers Crew placed; the write plane, for a call
of one of Devin's file-writing tools; and the title, for the person approving it.
A fourth refuses a release other than the verified one at the handshake. Every
function is reached only on a Devin session (harness-parity H13).

Each function here whose first parameter is ``self`` is an ``AcpClient`` method: the
class binds it by name, so it reads and writes the session's own state on the instance,
and a patch of the method on the class or on an instance reaches every caller.

Instance fields written: ``_devin_call_titles``, ``_tool_call_diff_path``,
``_tool_call_mcp_ambiguous``, ``_tool_call_mcp_server``, ``_tool_call_tool_name``,
``_tool_call_unclassified``.

Instance fields read: ``_tool_call_harness_tool_name``, ``_tool_call_params``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from kiro_crew.acp._dispatch import DEVIN_TOOL_NAME_META
from kiro_crew.acp._dispatch_parts.tool_call_provenance import TOOL_CALL_CACHE_MAX_KEY_CHARS
from kiro_crew.acp.harness_tool_names import DEVIN_TOOL_IDS_BY_KIRO_TOOL, canonical_tool_params
from kiro_crew.acp.transport_errors import AcpToolGateUnroutable
from kiro_crew.acp.types import JsonRpcMessage
from kiro_crew.agent_sdk.backends import DEVIN_VERIFIED_VERSION, launch_for
from kiro_crew.platform.tool_paths import target_paths

if TYPE_CHECKING:
    from kiro_crew.acp.client import AcpClient

#: The ``_meta`` key naming an MCP call's server and tool, ``mcp__<server>__<tool>``.
DEVIN_MCP_TOOL_META = "cognition.ai/toolName"
_MCP_PREFIX = "mcp__"
_MCP_SEPARATOR = "__"

#: Devin's file-writing tools. A call of one is on the write plane: its target is
#: carried as the edit's target of record, so the write-protected-config tier and
#: the edit gates judge it as they judge any other harness's edit.
_WRITE_TOOLS = frozenset(DEVIN_TOOL_IDS_BY_KIRO_TOOL["fs_write"])

#: Bound on the titles kept per turn; past it no further title is kept, and the
#: approval card shows the tool's own name instead.
_MAX_TITLES = 256
_MAX_TITLE_CHARS = 512


def _refuse_unverified_devin_version(self: AcpClient) -> None:
    """Refuse a Devin session on any release but the verified one, at the handshake.

    The mode read-back and the completed-unasked tripwire refuse on their own when
    the wire changes shape; the lists do not -- a new tool that completes without
    asking, a new project file Devin acts on, a new variable it reads, a new slash
    command that switches its mode -- so on another release they would let a call
    run without Crew's approval, and the first sign would be a stopped session or
    none at all. The release read is the one the session RUNS (``agentInfo.version``
    off ``initialize``), and an initialize that names no version is refused too.
    Raised as ``AcpToolGateUnroutable``, user-worded and non-transient, so the start
    path ends the child without a respawn and every surface shows the install
    command. Devin only (harness-parity H13).
    """
    if not self._is_devin:
        return
    version = self.agent_version
    if version == DEVIN_VERIFIED_VERSION:
        return
    what = (
        f"Devin CLI {version} is not the version Kiro Crew verified "
        f"({DEVIN_VERIFIED_VERSION}), so this chat was refused."
        if version
        else "Devin CLI did not report its version, so Kiro Crew could not confirm it "
        f"is the verified one ({DEVIN_VERIFIED_VERSION}) and refused this chat."
    )
    install = launch_for(self.backend).install_command
    raise AcpToolGateUnroutable(
        f"{what} Install the verified release, then start a new chat: {install}",
        transient=False,
        user_worded=True,
    )


def _note_devin_tool_call(self: AcpClient, tool_call_id: str, update: dict[str, Any]) -> None:
    """Record what a Devin ``tool_call`` frame says that its permission frame will not.

    * **MCP identity.** Devin stamps an MCP call ``mcp__<server>__<tool>``. The stamp
      is matched against the names Crew itself placed on the session's array; a
      unique match is cached as the trusted identity the permission event inherits,
      exactly as a ``_meta`` channel would fill it. A stamp no placed name matches (a
      server Devin's own user config started) or two could have produced (``a``
      serving ``b__c`` and ``a__b`` serving ``c``) is recorded as unresolved, and its
      permission request is refused (``_refuse_identity_drift``).
    * **Write plane.** A call of a file-writing tool whose cached params name a
      target gets that target as its edit target of record, unless a diff block
      already named one, so the edit gates route it whatever ``kind`` the frame had.
    * **Title.** Devin's own prose title (``Ran touch``), redacted by the caller, so
      the approval card says what the call is.
    """
    if not tool_call_id or len(tool_call_id) > TOOL_CALL_CACHE_MAX_KEY_CHARS:
        return
    meta = update.get("_meta")
    meta = meta if isinstance(meta, dict) else {}
    stamp = meta.get(DEVIN_MCP_TOOL_META)
    if not isinstance(stamp, str) or not stamp.startswith(_MCP_PREFIX):
        stamp = meta.get(DEVIN_TOOL_NAME_META)
    if isinstance(stamp, str) and stamp.startswith(_MCP_PREFIX):
        rest = stamp[len(_MCP_PREFIX) :]
        matches = [
            name
            for name in self._placed_mcp_server_names()
            if name and rest.startswith(name + _MCP_SEPARATOR) and len(rest) > len(name) + 2
        ]
        if len(matches) == 1:
            server = matches[0]
            self._tool_call_mcp_server[tool_call_id] = server
            self._tool_call_tool_name[tool_call_id] = rest[len(server) + 2 :]
            self._tool_call_unclassified[tool_call_id] = False
            self._tool_call_mcp_ambiguous[tool_call_id] = False
        else:
            self._tool_call_mcp_ambiguous[tool_call_id] = True
    harness_name = self._tool_call_harness_tool_name.get(tool_call_id, "")
    if harness_name in _WRITE_TOOLS and not self._tool_call_diff_path.get(tool_call_id):
        params = canonical_tool_params(self.backend, self._tool_call_params.get(tool_call_id))
        targets = list(target_paths(params)) if isinstance(params, dict) else []
        if targets and isinstance(targets[0], str):
            self._tool_call_diff_path[tool_call_id] = targets[0]
    title = update.get("title")
    titles = self._devin_call_titles
    if isinstance(title, str) and title and (len(titles) < _MAX_TITLES or tool_call_id in titles):
        titles[tool_call_id] = title[:_MAX_TITLE_CHARS]


def _seed_devin_permission_frame(self: AcpClient, msg: JsonRpcMessage) -> JsonRpcMessage:
    """*msg* with its ``toolCall`` given the title its ``tool_call`` frame carried.

    Devin's permission frame carries no title, so the shared parser would show the
    call as ``unknown``. The title is the one Crew cached from the harness's own
    ``tool_call`` frame under the same id, falling back to the tool's own stamped
    name. Only a frame that states no title of its own is seeded, and nothing the
    gates judge -- params, shell classification, MCP identity -- is read from the
    seed: they come from the caches, as for every harness. Devin only.
    """
    params: dict[str, Any] = msg.params if isinstance(msg.params, dict) else {}
    tool_call = params.get("toolCall")
    if not isinstance(tool_call, dict) or isinstance(tool_call.get("title"), str):
        return msg
    tool_call_id = tool_call.get("toolCallId")
    if not isinstance(tool_call_id, str) or not tool_call_id:
        return msg
    title = self._devin_call_titles.get(tool_call_id) or self._tool_call_harness_tool_name.get(
        tool_call_id, ""
    )
    if not title:
        return msg
    seeded = JsonRpcMessage(
        id=msg.id,
        method=msg.method,
        result=msg.result,
        error=msg.error,
        params={**params, "toolCall": {**tool_call, "title": title}},
        fanout_no_owner=msg.fanout_no_owner,
    )
    return seeded


def _forget_devin_tool_call(self: AcpClient, tool_call_id: str) -> None:
    """Release a finished call's title; the shared caches keep their own lifecycle."""
    self._devin_call_titles.pop(tool_call_id, None)
