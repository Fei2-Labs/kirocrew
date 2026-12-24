---
title: A front-desk Bot hands each task to a specialist Bot its owner listed
status: draft
author: clarezoe
created: 2026-12-17
last-audited: 2026-12-17
audited-at: 27acec46d6
doc-pr: 176
implementation-prs: []
tracking-issues: [175]
supersedes: []
superseded-by: []
---

# RFC: A front-desk Bot hands each task to a specialist Bot its owner listed

**Status:** draft, a fork-only feature of Fei2-Labs/kirocrew (tracking issue
[#175](https://github.com/Fei2-Labs/kirocrew/issues/175)). Every claim about
today's behaviour was checked at `origin/main` `27acec46d6`; citations name a file
and a symbol. Upstream tracks the same need as parked requests
([kirodotdev/KiroCrew#35035](https://github.com/kirodotdev/KiroCrew/issues/35035),
[#26424](https://github.com/kirodotdev/KiroCrew/issues/26424),
[#37202](https://github.com/kirodotdev/KiroCrew/issues/37202)).

## 1. Summary

A Bot gets one owner-set list, `agents.<name>.delegates_to`, naming other Bots.
While the list is empty nothing changes. While it is not, the Bot is a **front
desk**: its own thread talks with the person and dispatches, and every task it
hands off opens a worker session of one **specialist** Bot from the list. That
session runs as the specialist, on its memory, workspace, harness pin, worker
model and effort, approval posture and `Workers at once` limit, and the
dispatching call cannot override any of those. The session is listed on the
specialist Bot and reports back to the front desk's thread.

Which specialist gets a task is answered by a new decision point, `bot.route`:
a Jev `Choice` over the listed Bots by their owner-written descriptions, with a
`Noul` asking whether any of them fits. Code dispatches on the answer. With
decisions off, or with no confident answer, the front desk names the specialist
itself from the same list, or asks the person.

## 2. Motivation

The owner wants a team with a division of labour: one Bot the person talks to,
and specialist Bots for design, bug hunting, releases and requirement intake,
each on the agent harness and model its owner chose for that kind of work.
Today that team cannot be built:

| Today | Where |
|---|---|
| A Bot's thread can open only its OWN worker. Naming another Bot falls through to the ordinary member resolution and is refused (`agent_workspace_mismatch`, or `memory_delegation_denied` when the two share a workspace). | `dashboard/session_control_parts/session_create.py`, `_hands_off_to_own_worker`; pinned by `test_mate_worker_dispatch.py::test_the_conductor_naming_another_crewmate_stays_refused` |
| A Bot's thread has no sub-agent tools. | `subagent_parts/agent_policy.conductor_spawn_refusal`; decision `2026-10-17-crewmate-chat-hands-off-to-worker-sessions.md` |
| `spawn_run(crew=<Bot>)` from an ordinary chat runs a sub-agent that shows only as a card in the parent chat, not on the Bot. | `dashboard/messaging_api/spawn.py`, `api_spawn`; upstream #46868 |
| The dispatching call's `model` and `backend` outrank the target Bot's pin. | `members_parts/member_sessions.select_provider_backend` (`backend_override` before the Bot pin); `session_create` (an explicit `model` wins over `worker_model`) |
| A worker's model, effort and harness defaults are read from the DISPATCHING Bot's record. | `config/sections_agent_fields.worker_session_defaults`; `crewmate_harness.crew_for_member_id` on the caller's member id in `create_session` |

So the owner can set what each Bot runs on, but no Bot can hand work to another
one, and the one path that reaches another Bot (`spawn_run(crew=)`) lets the
calling model override the owner's choice and hides the work.

## 3. Goals

- A Bot can hand a task to another Bot only when its owner listed that Bot.
- A handed-off task runs exactly as the specialist Bot's own worker would: its
  identity, memory store, workspace, harness pin, `worker_model`,
  `worker_reasoning_effort`, Profile approval posture, deny rules and
  `Workers at once` limit. The dispatching call cannot change any of them.
- The work is visible where the specialist is: listed in the specialist Bot's
  Sessions tab, openable and takeable by the person, and reported back to the
  front desk's thread.
- The routing step is one seam answered by a decision model when the owner has
  decisions on, as `rfc-mate-owned-agent-config.md` §4 anticipated ("the
  dispatch step is one seam, so that model can take it over later").
- A front desk talks and dispatches; it does not do the work itself.
- A Bot with an empty list, every other chat, and `spawn_run` behave exactly as
  today.

## 4. Non-goals

- Chains. A specialist's worker opened by a front desk does not hand work to
  further Bots, and a specialist's own list does not apply to work it received
  (depth 1).
- Sub-agents. Delegated work never runs as a `spawn_run` sub-agent; the front
  desk keeps no sub-agent tool.
- Per-task model or harness choice by the front desk. The owner's choice is the
  specialist's configuration; to run a kind of work elsewhere, the owner adds or
  edits a specialist.
- Shared crews and remote crews. A list may name only Bots of the same gateway.
- Upstream's conductor-mode worker guidance (`rfc-conductor-worker-profiles.md`)
  is unrelated: guidance is text for the stock worker; a specialist here is a
  whole Bot with its own configuration and memory.

## 5. Design

### 5.1 The list

`delegates_to: list[str]` on `KiroCrewAgentConfig`
(`config/sections_session.py`), default empty, read at the point of use (each
dispatch), following the `worker_conducts` recipe in
`rfc-bot-workers-conduct.md` §5.1:

- Owner-only, written by `dashboard/agent_admin/crew_update.py`,
  `api_kirocrew_agent_update`; not in `members_parts/self_edit.py`
  `SELF_EDITABLE_FIELDS`, so a Bot cannot widen its own list.
- Cleaned by *drop, never refuse* (`bot_delegates.clean_delegates`), the
  conversation-starters rule: the load keeps the shape only (a non-empty name,
  not the Bot itself, not `default`, not a repeat, at most 16), and the owner's
  save also leaves out a name that is not a Bot, naming each value left out in
  `warnings`. An entry that stops resolving (renamed, removed) is refused at
  dispatch (`delegate_not_found`) and shown as stale on the Profile row.
- Withheld from `GET /api/agents`, as the other Profile-only fields are.

### 5.2 Dispatch into the specialist's worker

The front desk dispatches with the tools its thread already has
(`session_create`), naming a listed Bot or `auto` (section 5.4). The hand-off is
recognised on the create route (`dashboard/bot_delegation.py`), before the
ready-worker take, and never inside `create_session`, which is at the file line
cap:

- A `session_create` from a Bot's own thread whose name-first `agent` (no
  `agent_kind`) is on that Bot's `delegates_to` is a **delegated worker
  request**. Anything else keeps today's resolution, so a name not in the list
  keeps today's refusal.
- The route calls `create_session` with the **specialist's thread** as the
  caller and no agent. That is the specialist's own-worker path
  (`_hands_off_to_own_worker`), so the child is `MATE_WORKER_AGENT` on the
  specialist's memory store, member id, workspace, worker pins
  (`worker_session_defaults`), harness (`crewmate_worker_backend`), approval
  posture and `Workers at once`, exactly as the specialist's own dispatch opens
  one. Nothing the create path derives from its caller has to learn a second
  caller.
- The specialist's thread must be loadable: a closed one is reopened from its
  transcript, as a goal check-in reopens one (`goal_reminder._load_thread`). A
  Bot whose thread was never opened is refused `delegate_no_thread`.
- The gateway then records the **front desk as the worker's manager**
  (`session_managers`, the record `session_handoff` writes, with the right to
  bind work-ledger items), before the answer returns. The desk reaches the worker
  for the verbs that run a session (`send`, `read`, `summary`, `stop`, `close`,
  and the other `HANDOFF_WIDENED_OPERATIONS`); `_created_by` stays the
  specialist's thread, so the worker is filed with the specialist, where the
  person can open and take it over, and the creator's verbs stay there.
- The task is recorded in the front desk's work ledger like any dispatch
  (decision `2026-11-06-every-task-a-bot-dispatches-goes-into-its-work-ledger.md`);
  the manager record carries the right to bind it. A hand-off that carries its first
  message is recorded and bound by the gateway, before the message is delivered.
- Reports go to the desk: `mate_thread_wakes.reporting_creator` names the
  managing thread when the record hands the worker to a Bot's thread other than
  its creator. A closed desk gets nothing, never the specialist, which did not
  ask for the work. A handoff to anything else keeps today's routing.
- The specialist may work in another workspace; every Bot gets one of its own
  by default. The desk reaches the worker there only through the manager record:
  `caller_access._delegated_reach` waives the workspace wall for a Bot's thread
  on a session it manages and did not create, for the
  `HANDOFF_WIDENED_OPERATIONS` alone. No session manages a Bot's thread, so
  `session_handoff` never makes such a record, and it refuses a target in
  another workspace; only this hand-off does.
- The desk is charged for each worker it manages, as a handoff's receiver is
  (`creator_slot_count`); past its cap the request is refused
  `creator_slot_cap_reached`.

### 5.3 The lock

A delegated worker request that carries `model`, `reasoning_effort`, `backend`
or a folder it names (a folder inherited from the desk's own is not a pick) is
refused before anything is allocated, with `delegate_pin_locked` (400) naming the
fields. The check is on the route, not in `select_provider_backend`, which never
raises (harness-parity H3, H13). A later `session_set_model` from the front desk
is refused `not_creator`, because model switches follow the creator; the person
can still change them on the session.

### 5.4 Routing: `bot.route`

A dispatch that names `auto` (or no Bot) asks a new decision point,
`bot.route`, added to `decisions/gate.py` `DECISION_POINT_NAMES` with its own
module `decisions/points/bot_route.py`, modelled on
`decisions/points/skills_select.py`:

- **State:** the task's brief and title as the front desk wrote them, and the
  roster: each listed Bot's name and owner-written description. Nothing else
  is sent, so the point needs no extra-data scope.
- **Questions:** `pick`, a `Choice` over the listed Bots' names; `fits`, a
  `Noul` "Does any Bot in `roster` fit this task?".
- **Reading:** `fits` below 0.3, or a top `pick` probability below 0.5, is no
  route. A route dispatches to the picked Bot through section 5.2. No route
  returns to the front desk `route_unsure` with the best guess and the whole list
  (a `Choice` answer carries only its winner, so there is no second-most-likely
  Bot to name), and the front desk names one or asks the person.
- **Records:** a CALL row by the gate and an OUTCOME row by the point (picked
  Bot, both probabilities), published to the front desk's message as a decision
  strip (`decisions_hooks._decisions_strip_meta`), like `skills.select`.
- **Off, denied or failed:** consent off, the governance row
  (`capabilities.decisions`, `points:bot.route`) denying, or any gate refusal
  returns `None`; the dispatch then needs a named Bot, and `auto` is refused
  with `route_unavailable`, so the front desk names one from the list.

### 5.5 The front desk does not do the work

While its list is not empty, the front desk's conductor projection drops
`execute_bash` and the file writers through a per-Bot `excludedTools` added at
projection time; the shared `kirocrew-mate-conductor` spec is unchanged for
every other Bot. KAS and claude honour it (`ACP_BACKENDS_BOT_DESK_TOOL_LIMITS`);
kiro-cli, codex and pi cannot take a tool away per session, so on them the
owner's list is refused when saved (`delegates_harness_unsupported`) rather than
leave a desk that can still do the work, and a list that outlived a harness
switch hands nothing on. Its prompt states that it hands every task to a listed
specialist. Reading files and the person's attachments stays.

### 5.6 What the person sees

- Profile tab of the front desk: **Hands work to**, a multi-select of this
  gateway's Bots, owner-only.
- Profile tab of a specialist: the description field is labelled as what the
  router reads.
- The specialist's Sessions tab lists the delegated sessions with **From
  <front desk>**, and the front desk's own Sessions tab lists them with **To
  <specialist>** and the desk's ledger progress line, where a click opens the
  session.
- The front desk's message shows the `bot.route` decision strip when a decision
  model routed the task.

## 6. Migration

| Phase | Builds | Exit |
|---|---|---|
| 1 | `delegates_to` (field, owner route, loader read), the delegated worker request in `create_session` with the specialist's defaults, harness, posture and cap, the lock, the "From" mark | A front desk dispatching to a listed Bot opens that Bot's worker on its own harness and model; a `model`/`backend` is refused; an unlisted Bot stays refused; tests beside `test_mate_worker_dispatch.py` |
| 2 | `bot.route`, the fallback codes, the log rows and the strip | `auto` routes with decisions on and is refused with `route_unavailable` with them off; `test_decisions_gate.py` pins the new tuple |
| 3 | The front desk's tool narrowing, the Profile rows, i18n | A front desk has no shell or file writer; the Profile edits the list |
| 4 | `docs/system-specs/modules/decisions.md` (§1, §3, §5, a `bot.route` section), the Bots spec, `src/kiro_crew/docs/configuration.md`, a `.fork-sync.yml` divergence entry | docs-lint clean |

## 7. Backward compatibility

An empty `delegates_to`, the default, changes nothing: the refusal of a named
Bot, the conductor spec, `spawn_run`, and every other chat behave as today.
Nothing is removed or migrated.

## 8. Security

- The list is owner-only; a Bot cannot add itself a delegate.
- A delegated worker runs under the specialist's own approval posture, deny
  rules, harness and sandbox; no sandbox fence widens, and the front desk gains
  no tool.
- The desk's reach over the worker is the manager record `session_handoff`
  already writes, written by the gateway into a file no sandboxed process reads
  or writes, and scoped to the verbs that run a session. For a specialist in
  another workspace the same record crosses the workspace wall for those verbs
  only; the desk reads none of the specialist's memory, and the creator's verbs
  stay behind the wall.
- The audit log records each hand-off as a `session_delegate` row for the desk,
  naming the specialist and its thread.
- `bot.route` sends only the brief and the owner's Bot descriptions, under the
  existing consent, governance and credential-scrub gate of the decision seam.

## 9. Decisions this changes

For a Bot whose `delegates_to` is not empty only:

| Entry | Change |
|---|---|
| `2026-10-17-crewmate-chat-hands-off-to-worker-sessions.md` | The thread still starts no sub-agents; it may also hand work to a listed Bot's worker. |
| `2026-11-09-only-a-bots-own-thread-hands-work-to-its-worker.md` | Unchanged for its own worker; adds listed Bots' workers. |
| `rfc-bot-workers-conduct.md` §5.4 ("naming another Bot keeps that Bot's refusing resolution") | A listed Bot is accepted. |
| `rfc-mate-owned-agent-config.md` §5.0, 2026-10-23 amendment (the conductor keeps shell and file writers) | A front desk drops them. |

The owner records this as a fork decision entry when accepting this RFC.

## 10. Alternatives

- **Sub-agents** (`spawn_run(crew=)` from the front desk, plus a list and a
  lock): smaller, but the work stays a card in the front desk's chat, cannot be
  opened or taken over, and is not on the specialist. The owner chose worker
  sessions.
- **The front desk's model picks the specialist alone:** kept as the fallback;
  as the only path it is unaudited and weighs routing in the prompt.
- **Per-task model and harness on the dispatch:** rejected; it moves the choice
  back to the dispatching model.

## 11. Open questions

1. A paused specialist: refuse the dispatch (`delegate_paused`) or queue it?
   Proposed: refuse, so the front desk tells the person.
2. Should a front desk send a follow-up into a worker it handed on instead of
   opening a new one? Resolved by 5.2: the desk manages each worker it handed
   on, so `session_send` reaches it.
3. Thresholds for `bot.route` (0.3 / 0.5) start as constants; an owner setting
   can follow if they need tuning.
