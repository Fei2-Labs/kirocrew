# Local irreversible deletes ask a person, are refused with nobody to ask, and an owner setting makes them ask under YOLO too

Decided by: the owner of the Fei2-Labs/kirocrew fork, relayed by the fork's coordinating agent on issue #167
Date: 2026-12-25
Supersedes: 2026-12-12-irreversible-cloud-commands-ask-once-under-normal-and-trust-not-yolo.md (for the local rows only: a run with nobody to ask refuses them instead of running them, and the owner's setting can make YOLO ask for them)
Supersedes: 2026-12-09-built-in-denied-command-rules-ship-off-and-owners-turn-them-on.md (for the local rows only: they ship on and ask, as the cloud soft-confirm rows do; every deny rule still ships off)

## Decision
A recursive delete (`rm -r`, `find -delete`, `find -exec rm`) of a directory under the home folder outside the agent's own working area (scratch and temp trees, a path below the top of a git work tree, a linked git worktree, build output), `docker system/volume/image/container/builder/buildx/network prune` and `docker compose down -v` are soft-confirm rows that ship on: in Normal and Trust they wait on the high-risk card like the cloud rows; under YOLO, the declared `agent.dangerously_skip_permissions` included, they run with no card unless the owner turns on Settings > Security > Irreversible cloud commands > "Ask for local deletes under YOLO too" (`soft_confirm_local_hold_under_yolo` in the keystone `denied_commands.json`, off by default), which makes them ask a person under YOLO too; a run with nobody to ask (cron, the task runner, a headless or webhook run, a workflow step, an app's unattended worker) refuses them and says a person must run or confirm the command, while a background turn or sub-agent of a chat YOLO reaches runs them only while that setting is off; with the setting on their card offers no Always allow, so the owner turns a row off only in Settings.

## Why
- Issue #167: a Bot deleted a home directory after a timed-out copy and then pruned Docker volumes, with no confirmation, while the operator had asked for a move.
- The owner chose, for the YOLO question, a separate owner-only setting that is off by default, so YOLO keeps the meaning the 2026-12-12 entry gives it unless the owner opts in; and, for runs with nobody to ask, refusing the call rather than running it.
- The install that raised the issue declares `agent.dangerously_skip_permissions`, so only the setting covers it there.

## Evidence
- https://github.com/Fei2-Labs/kirocrew/issues/167 -- the issue.
