# Copilot CLI frame corpus

Five live files and one synthesized from a live capture. Read `../README.md` first for what a fixture is and what the
corpus does and does not prove.

| File | Frame classes it carries |
|---|---|
| `handshake-live.jsonl` | `initialize` response with `agentInfo.version`, the `session/new` response with its `mode`, `agent` and `allow_all` selects and `modes` block, `session/set_config_option` answers (including the two `-32602` refusals), `current_mode_update`, `config_option_update` on every config write, and an `/allow-all on` prompt the harness answers itself |
| `turn-live.jsonl` | `session/new` response, `usage_update`, `agent_message_chunk` with `messageId`, `tool_search_tool` and other `tool_call` frames, `session/request_permission`, `tool_call_update` (`completed` and `failed`), and `session/prompt` results carrying `stopReason` and `usage` |
| `mcp-stdio-mount-live.jsonl` | a stdio MCP server supplied at launch completing a ROUND TRIP: a `tool_search_tool` lookup, then `tool_call` / `session/request_permission` / `tool_call_update` for the probe server's `marker` tool, then an `apply_patch` edit-tool call that also asks |
| `session-load-live.jsonl` | a SECOND process's `session/load`: the conversation replayed as `user_message_chunk` / `tool_call` / `tool_call_update` before the answer, which carries `configOptions` and `modes`, then a prompt answered from the restored history |
| `compact-live.jsonl` | three ordinary turns with their `usage_update`, a `/compact` turn (the `Compacted conversation history` chunk, its `usage_update`, `end_turn`), and one ordinary turn after it |
| `model-effort.jsonl` | **synthesized** from a live Copilot CLI 1.0.129 capture, on an account whose plan offers model choice: the `initialize` response, the `session/new` response with its `models` block and `model`, `reasoning_effort` and `contextTier` selects, the `-32603` refusal of an effort write on the starting model, the `model` write's answer and `config_option_update`, an effort write that reads back, and a prompt ending `end_turn` |

**Every file but `model-effort.jsonl` is live.** Captured off Copilot CLI 1.0.129
(`@github/copilot`, `copilot --acp --stdio --no-auto-update --disable-builtin-mcps
--disallow-temp-dir`) driven directly over stdio with a fresh Copilot home, signed in
through the host's GitHub CLI login, which Copilot CLI reads as its lowest-priority
credential source. Session, message and tool-call ids are replaced with fixed
synthetic values and the recording host's scratch directory with `/work/copilot-probe`;
`available_commands_update`, `session_info_update` and `agent_thought_chunk` frames
are dropped (the host's command and skill inventory, the prompt's own title, and the
model's private reasoning), as are the host skill-budget warning chunk and the
host-listed agents in the `agent` select. Each file's `_meta.note` says the same.

## What the permission capture establishes

`session/request_permission` fires PER TOOL CALL while `allow_all` is `off`, for a
builtin shell command and edit (`turn-live.jsonl`, `mcp-stdio-mount-live.jsonl`) and
for an MCP tool, so the host gate covers Crew's own tools and not only the harness's.
A `reject_once` answer fails the call with `code: rejected`. A file VIEW inside the
session's own directory runs without asking, the same residual Codex has. On 1.0.129
every config write answers with a `config_option_update` notification as well as its
result, and `allow_all` also offers `auto`.

What turns the asking off is the `allow_all` session config option. It is advertised
on every `session/new` and `session/load`, so Crew writes `off` before the first
prompt (`Routing.SESSION_CONFIG`). A restored session comes back as it was left, and
a prompt beginning `/allow-all`, `/yolo` or `/permissions allow-all` turns it on with
the `config_option_update` saying so arriving only on the next config write -- which
is why Crew refuses every slash command outside a short allowlist before the prompt
reaches the wire (`ACP_BACKEND_PROMPT_COMMAND_ALLOWLIST`), and stops the harness if a
session reports `allow_all` on or the `autopilot` mode mid-session
(`ACP_BACKEND_FORBIDDEN_MODES`).

## What the MCP capture establishes

Copilot CLI accepts only `http` and `sse` elements in the `session/new`
`mcpServers` array; a stdio element there is dropped with a line in its own log and
nothing on the wire. A stdio server named in `--additional-mcp-config` at launch is
started and served, which is how Crew mounts its stdio servers for this harness
(`acp/harness/copilot.py`).

## What the compact capture establishes

```
ordinary turns   used 26273 -> 30192 -> 36027
/compact turn    used 28040, "Compacted conversation history ...", stopReason end_turn
next turn        used 29019
```

The turn after `/compact` reads below the pre-compact peak, and nothing arrives after
the `/compact` turn's `end_turn`. Those two facts are the memberships in
`ACP_BACKENDS_COMPACT` and `ACP_BACKENDS_INLINE_COMPACTION`.

## What the model and effort capture establishes

`model-effort.jsonl` is marked synthesized, not live: the 1.0.129 capture was edited
after recording to cut the model catalog to the starting and switched-to models and
remove each entry's `_meta` (usage multiplier, enablement, price category), so it is
not wire evidence in this corpus's sense. Its header carries the capture's own note. It is the
evidence for `ACP_BACKENDS_MODEL_VIA_CONFIG_OPTION` and
`ACP_BACKENDS_EFFORT_VIA_CONFIG_OPTION` membership: on a plan with model choice,
`session/new` advertises a `model` select and a per-model `reasoning_effort` select, a
model without the setting answers an effort write with `-32603` "This model does not
support reasoning_effort configuration" (`effort_refused_by_model`), and after a model
switch a write of `high` reads back and the switched model advertises a
`contextTier` select. The live 1.0.129 files beside it, taken with a fresh Copilot
home, advertise neither select.

## What a 1.0.129 capture needs

The live files were re-taken with the same flags Crew launches (`--no-auto-update
--disable-builtin-mcps --disallow-temp-dir`) and a fresh Copilot home holding only
the host's GitHub CLI login; that home advertises neither a `model` nor a
`reasoning_effort` select nor a `models` block. On 1.0.129 `session/new` also carries
an `agent` select listing the host's installed agents, `agent_message_chunk` frames
carry a `messageId`, prompt results carry `usage`, and the model may emit a
`tool_search_tool` call before an MCP tool. The MCP drive is a small stdio server
named in `--additional-mcp-config` exposing `marker`, which returns
`PROBE-MARKER-7731`.
