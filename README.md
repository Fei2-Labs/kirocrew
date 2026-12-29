<p align="center">
  <img src="assets/banner.svg" alt="Kiro Crew. Keep work moving. Runs on your hardware, remembers across sessions, keeps working unattended.">
</p>

<h1 align="center">Kiro Crew — Fei2 Labs Fork</h1>

This repository is a maintained fork of
[kirodotdev/KiroCrew](https://github.com/kirodotdev/KiroCrew). It runs the same
product with a small set of additions that need changes in the harness, security
and dashboard layers, which upstream does not offer as plugin points. Apps, skills,
MCP servers, agents and everything not listed below work exactly as upstream
documents them.

For what Kiro Crew is, how to use it, and its full documentation, read the
[upstream README](https://github.com/kirodotdev/KiroCrew#readme) and the
[docs index](docs/README.md). This page covers only what is different here.

## What this fork adds

Each item below is checked against the code at every upstream sync. Where upstream
later ships the same thing, the fork switches to upstream's version and drops its
own; the record of every divergence, and of the ones already retired, is
[`.fork-sync.yml`](.fork-sync.yml).

| Feature | What it does |
|---|---|
| **Devin CLI harness** | `agent.acp_backend: "devin"` runs sessions through Devin CLI's own ACP server. A read-only launch config makes every edit, read, command and MCP call ask Kiro Crew first. |
| **Front-desk Bots** | On a Bot's Profile, **Hands tasks to** lists the Bots it may give work to (`agents.<name>.delegates_to`). A `session_create` naming one opens that Bot's own worker; with `agent: "auto"` the `bot.route` decision point picks one. While the list is set, the desk's own chat runs without its shell and file writers. Each hand-off is tracked as an item on the desk's work ledger. ([RFC](docs/request-for-change/rfc-bot-delegates-to-specialist-bots.md)) |
| **Webhooks into a Bot** | A webhook source can run its turns as a Bot, and a source set to intake files each request as an open item on that Bot's work ledger before the turn runs. |
| **Work-ledger reads on the Crew API** | `GET /v1/crew/boards` and its board, item and item-list reads, on the contract upstream has specified but does not serve yet (scope `work:read`). |
| **Workflow policy opt-ins** | Settings > Security holds three owner-only switches stored in the keystone `workflow_policy.json`, outside `config.json`: hand git publication controls to the remote's own branch rules, forward the SSH agent into the sandbox, and allow external agents to start sessions here. All three are off by default. |
| **External agent hand-off** | With that opt-in on, an agent running outside Kiro Crew (Claude Code, OpenClaw, any MCP client) starts a tracked session here through the `session_handoff` tool of `kirocrew mcp-core`, `kirocrew handoff`, or `POST /api/chat/handoff`. |
| **Local delete confirmation** | A recursive delete under the home folder outside the agent's work area, a Docker prune and `docker compose down -v` wait for a person on the high-risk card, and are refused where nobody can be asked. An owner setting makes them ask under YOLO too. ([decision](docs/decisions/2026-12-25-local-irreversible-deletes-ask-a-person-and-refuse-with-nobody-to-ask.md)) |
| **Multi-repo Git panel** | A workspace that holds several repositories shows each one's status, branch and changes in the Git panel, grouped by repository. |
| **Plan quota in the composer** | The context popover shows the account's rate-limit state when the harness reports it. |
| **Spec adapter admission** | A shell-withholding agent is refused before it starts on a harness that cannot enforce the agent's tool list. |
| **Fork identity and updates** | Versions carry a `+fork.g<sha>` local segment. The desktop app never installs an upstream release over the fork, the tray offers gateway Start, Stop and Restart, and **Settings > About** updates a source checkout from this repository. |

## Install this fork

Do not use upstream's download links, installer script or `kirocrew update`: each
of them installs upstream and replaces the fork. (Upstream's installer documents
pinning; its minimum pinnable release is `0.1.2`, and every pin installs upstream.)

From source:

```bash
git clone https://github.com/Fei2-Labs/kirocrew.git
cd kirocrew
make build
source .venv/bin/activate
kirocrew setup && kirocrew doctor && kirocrew gateway
```

[Install and build](docs/guides/install.md) covers prerequisites, Windows and the
desktop app.

### App downloads

Every push to `main` publishes a
[release](https://github.com/Fei2-Labs/kirocrew/releases) with the wheel and an
Apple Silicon desktop build. The desktop build is ad-hoc signed, so macOS asks
before its first start.

### Release channels

The fork has one channel: the newest `main`. Its builds are numbered
`<upstream version>.<n>+fork.g<sha>`. Upstream's Stable, Insider and Nightly
channels are described in its [release runbook](docs/build/release.md#the-three-channels);
none of them ship the fork.

### Upgrading

```bash
git pull origin main
bash scripts/stamp-distribution.sh source
pip install -e .
```

Then restart the gateway. A wheel from a release installs with
`pip install --force-reinstall --no-deps kirocrew-<version>-py3-none-any.whl`.

## How the fork stays in sync

Upstream is merged into this fork, never rebased onto it, so every fork commit
keeps its history. A sync merges one fixed upstream commit, resolves each conflict
against the divergence record in [`.fork-sync.yml`](.fork-sync.yml), runs the pinned
tests of every divergence, and lands through a pull request.
[`scripts/sync-upstream.sh`](scripts/sync-upstream.sh) does the fetch, trial merge
and classification; resolving conflicts stays a person's or an agent's job.

Bugs that also affect upstream belong in
[upstream's issue tracker](https://github.com/kirodotdev/KiroCrew/issues). Bugs in
the features above belong in
[this repository's issues](https://github.com/Fei2-Labs/kirocrew/issues).

## Credit

Kiro Crew is built by the upstream project and its contributors. This fork adds the
features above on top of their work.

Kiro Crew's contributors are credited in the
[upstream README](https://github.com/kirodotdev/KiroCrew#contributors). This fork
keeps no list of its own.

## License

Kiro Crew is licensed under the [Apache License 2.0](LICENSE). See
[NOTICE](NOTICE) for attribution information.
