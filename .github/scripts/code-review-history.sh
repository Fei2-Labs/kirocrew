#!/usr/bin/env bash
# Fetch the git objects Code Review's jobs read, and resolve their diff base.
#
# Run by the "Resolve diff base (merge-base)" step of every job in
# code-review.yml and pr-hygiene.yml, right after `actions/checkout` with
# `fetch-depth: 2`: the merge commit and its two parents (the base tip and the
# PR head), each with its whole tree. A full-history checkout instead downloads
# every branch with every blob ever committed, about 3 GB, and on a slow runner
# that fetch alone outlasts the job's timeout.
#
# This script adds the two things the jobs read beyond those three commits:
#
#   1. The commit history of BASE_TIP, HEAD_SHA and the merge commit's first
#      parent, with their trees but no blobs (`--filter=blob:none`).
#      `git merge-base` and `git rev-list` read commits only, so they see the
#      same graph a full clone has. The filter is not `tree:0`: on git 2.56,
#      deepening a shallow clone with `tree:0` aborts in index-pack ("BUG:
#      builtin/pack-objects.c: should_include_obj should only be called on
#      existing objects").
#   2. The tree and blobs of the merge-base. The diffs below read them, and
#      git fetches each missing object on demand while they run.
#
# In ordinary mode every network read happens in this script, which fails the
# step when a fetch fails or any object of the four commits is still missing at
# the end. The later steps read the commit graph, the trees of that history
# (the wheel-copy drift guard compares two of them) and those four commits'
# files only, so they never fetch. A fetch there that failed would read as an
# empty diff, and a rule grep would pass.
#
# Inputs, environment variables: BASE_TIP, HEAD_SHA and GITHUB_OUTPUT, which
# receives `sha=<merge-base>`, `upstream_sha=<upstream sync point or empty>` and
# (ordinary mode only) `upstream_moved=<true|false|unknown>`: whether the pull request moves the sync
# point forward (`unknown` when the probe could not tell), so a consumer that must
# not fall back silently can tell "not a sync" from "a sync whose tree is missing".
# UPSTREAM_PROBE_ONLY=1 is the deliberate exception: it skips the merge-base
# object preload and emits only `upstream_sha`. Security Scope Review already
# checks out the base with full history, and preloading the ordinary merge-base
# diff there would download the very upstream-sized diff the probe exists to
# avoid. UPSTREAM_PROBE_MATERIALIZE=1 modifies that probe-only mode for the
# lane's Stage-0 diff job: once a sync point is proven, its tree is fetched and
# the shallow boundary is unwound so the same job can diff against it.
set -euo pipefail

: "${BASE_TIP:?BASE_TIP is required}" "${HEAD_SHA:?HEAD_SHA is required}"
: "${GITHUB_OUTPUT:?GITHUB_OUTPUT is required}"

# The repository is public, so every fetch here is anonymous. Some lanes run this
# file from the pull request's own commit; Security Scope Review stages the base
# commit's blob instead. Either way the job hands it no token. A private
# repository refuses the fetch, and the step fails with an error that says the
# repository must be public or readable without credentials. The empty
# credential.helper turns off any helper the runner configures. The empty
# http.https://github.com/.extraheader drops the header actions/checkout writes
# when it keeps its credential. With prompts off, a remote that asks for a
# credential fails the fetch at once. The on-demand fetches during the diffs
# inherit all three settings.
export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=2 \
  GIT_CONFIG_KEY_0=credential.helper GIT_CONFIG_VALUE_0='' \
  GIT_CONFIG_KEY_1=http.https://github.com/.extraheader GIT_CONFIG_VALUE_1=''

# Three attempts, as actions/checkout gives its own fetch.
retry() {
  local attempt
  for attempt in 1 2 3; do
    "$@" && return 0
    [ "$attempt" -lt 3 ] && sleep $((attempt * 5))
  done
  return 1
}

# An attempt can complete the history and still fail, and git refuses
# --unshallow on a complete history, so each attempt asks for it only while the
# history is still shallow.
fetch_history() {
  if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
    set -- --unshallow
  else
    set --
  fi
  git fetch --no-tags --no-recurse-submodules --quiet --filter=blob:none "$@" \
    origin "$BASE_TIP" "$HEAD_SHA" "$base_now"
}

# ── Upstream-aware scan base (fork sync pull requests) ─────────────────────
# A fork sync PR merges upstream main wholesale, so its merge-base diff holds
# every upstream commit since the last sync - here thousands of files that
# upstream's own lanes already scanned when upstream merged them. Scanning
# them again in one aggregate neither finishes nor adds coverage: the only
# unreviewed content is the fork's delta on top of upstream. When the PR moves
# the upstream sync point forward, this outputs ``upstream_sha`` naming the
# upstream merge-base of the head. Ordinary pull requests never move the sync
# point, so the output stays empty and every consumer keeps the standard base.
# On upstream itself the two sync points are always the same commit, so this
# is inert there too.
#
# The probe fetches are single-shot on purpose: the probe removes redundant
# coverage, so its failure only costs the pre-existing behavior, and retried
# sleeps would be billed to a lane that then scans the whole diff anyway.
#
# Best-effort: a failed upstream fetch leaves the output empty and the scan
# falls back to the standard, pre-existing behavior rather than failing a lane
# that would have run before this block existed.

# Fetch the one sync-point tree, then remove the shallow boundary that the
# depth-1 fetch writes. --refetch is essential: the sync commit itself is often
# already local through the head history, and ordinary negotiation would then
# send no objects at all, wrongly treating the promisor checkout's missing
# blobs as present. --no-filter is just as deliberate: the earlier blobless
# upstream probe records its filter for this URL, and without the override the
# depth fetch would inherit that filter and omit the very blobs it exists to
# materialize. The pre-depth shallow state is restored before any failure
# leaves this function: the state before the probe was complete (or, in
# probe-only mode, the full-history base checkout plus the head history needed
# for the merge-base), so restoring it cannot paper over a truncation the probe
# introduced. A failed unshallow is still fatal to the caller, since the sync
# tree must never be consumed across a truncated graph; Security Scope's stage
# catches that failure and falls back to the wide base.
fetch_sync_point_tree() {
  local sync_point="$1" shallow_path backup had_shallow
  shallow_path="$(git rev-parse --git-path shallow)"
  backup="$(mktemp)"
  had_shallow=0
  if [ -f "$shallow_path" ]; then
    had_shallow=1
    cp "$shallow_path" "$backup"
  fi
  restore_shallow_state() {
    if [ "$had_shallow" = 1 ]; then
      cp "$backup" "$shallow_path"
    else
      rm -f "$shallow_path"
    fi
    rm -f "$backup"
  }
  if ! git fetch --no-tags --no-recurse-submodules --quiet --depth 1 --refetch --no-filter \
      "$upstream_url" "$sync_point"; then
    restore_shallow_state
    return 1
  fi
  if [ "$(git rev-parse --is-shallow-repository)" = true ] && \
      ! git fetch --no-tags --no-recurse-submodules --quiet --unshallow --filter=blob:none \
        origin "$BASE_TIP" "$HEAD_SHA"; then
    restore_shallow_state
    echo "::error::The upstream sync point fetch left the checkout shallow; refusing to continue with a truncated graph."
    exit 1
  fi
  if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
    restore_shallow_state
    echo "::error::The upstream sync point fetch left the checkout shallow; refusing to continue with a truncated graph."
    exit 1
  fi
  rm -f "$backup"
  return 0
}

# Ordinary mode only: probe-only mode's contract is the one `upstream_sha` output.
emit_upstream_moved() {
  if [ "${UPSTREAM_PROBE_ONLY:-}" != "1" ]; then
    echo "upstream_moved=$upstream_moved" >> "$GITHUB_OUTPUT"
  fi
}

probe_upstream_sync_point() {
  upstream_sha=""
  upstream_moved=unknown
  # Merge-base answers in a shallow checkout can be truncated before the probe
  # starts, so the probe declines there rather than risk naming the wrong sync
  # point. Ordinary mode has already completed and checked the input histories;
  # probe-only mode's contract is the full-history base checkout Security Scope
  # Review uses.
  if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
    echo "::notice::The checkout is shallow, so the upstream sync point was not probed; scanning against the standard base."
    echo "upstream_sha=" >> "$GITHUB_OUTPUT"
    emit_upstream_moved
    return 0
  fi
  # The override exists so the script's own test harness can point the probe at a
  # local remote; nothing else should set it.
  upstream_url="${CODE_REVIEW_UPSTREAM_URL:-https://github.com/kirodotdev/KiroCrew.git}"
  if git fetch --no-tags --no-recurse-submodules --quiet --filter=blob:none \
      "$upstream_url" refs/heads/main; then
    upstream_tip="$(git rev-parse FETCH_HEAD)"
    base_sync_point="$(git merge-base "$upstream_tip" "$base_now" 2>/dev/null || true)"
    head_sync_point="$(git merge-base "$upstream_tip" "$HEAD_SHA" 2>/dev/null || true)"
    # Both sync points found and neither moved: not a sync. A missing one leaves
    # the answer unknown rather than guessing.
    if [ -n "$base_sync_point" ] && [ -n "$head_sync_point" ]; then
      upstream_moved=false
    fi
    # Difference alone is not forward movement: a pull request whose head was
    # branched before the base's latest sync has the OLDER upstream merge-base,
    # and using it would change an ordinary behind-main pull request. Only a
    # head sync point that descends from the base's sync point moved the fork's
    # upstream reference forward.
    if [ -n "$base_sync_point" ] && [ -n "$head_sync_point" ] && \
        [ "$head_sync_point" != "$base_sync_point" ] && \
        git merge-base --is-ancestor "$base_sync_point" "$head_sync_point"; then
      upstream_moved=true
      if [ "${UPSTREAM_PROBE_ONLY:-}" = "1" ] && \
          [ "${UPSTREAM_PROBE_MATERIALIZE:-}" != "1" ]; then
        # Probe-only mode's consumer may be another job, so blobs fetched into
        # this disposable checkout would be discarded. The blobless upstream
        # fetch already proved the sync-point commit and the input histories
        # are locally readable.
        upstream_sha="$head_sync_point"
      elif fetch_sync_point_tree "$head_sync_point"; then
        upstream_sha="$head_sync_point"
      else
        echo "::notice::Upstream sync point moved but its tree could not be fetched; scanning against the standard base."
      fi
      if [ -n "$upstream_sha" ]; then
        echo "::notice::This pull request moves the upstream sync point forward" \
          "($base_sync_point -> $head_sync_point); upstream_sha=$upstream_sha" \
          "is the scan base, so the scan covers only the fork's delta on upstream."
      fi
    fi
  else
    # Not an annotation: an ordinary pull request has no upstream merge to find,
    # so a failed probe is log detail, not a deviation a reader should act on.
    echo "Could not fetch upstream main; scanning against the standard base." >&2
  fi
  echo "upstream_sha=$upstream_sha" >> "$GITHUB_OUTPUT"
  emit_upstream_moved
}

if [ "${UPSTREAM_PROBE_ONLY:-}" = "1" ]; then
  # Probe-only callers start from a full-history base checkout, so the input
  # histories need no unshallow and the merge-base diff needs no object preload.
  # The head can still be absent from that checkout. Fetch just the two input
  # tips, blobless; a failure leaves the probe unable to name a sync point and
  # therefore produces the standard-base answer rather than failing the review.
  base_now="$BASE_TIP"
  for sha in "$BASE_TIP" "$HEAD_SHA"; do
    if ! git cat-file -e "$sha^{commit}" 2>/dev/null; then
      git fetch --no-tags --no-recurse-submodules --quiet --filter=blob:none \
        origin "$sha" || true
    fi
  done
  probe_upstream_sync_point
  exit 0
fi

# base.sha is the base branch tip when the pull request was opened or last
# retargeted, not when this event fired: GitHub does not refresh it on
# `synchronize`. Once the branch is rebased past it, the merge-base with it IS
# that stale tip, and the diff from there charges every base commit in between
# to the pull request. The checkout is GitHub's merge commit, whose first parent
# is the base tip it was built on, so the merge-base is taken against that
# parent, as resolve-i18n-base.sh does for the diff-scoped gates. Only when the
# second parent is this PR's head: a checkout of the head itself, or a merge ref
# GitHub has since re-minted for a newer head (a re-run of a superseded event),
# keeps base.sha. `cat-file` reads the commit object, so it sees both parents
# even where the shallow checkout grafted them away.
base_now="$BASE_TIP"
read -r -a parents <<<"$(git cat-file -p HEAD | sed -n 's/^parent //p' | tr '\n' ' ')"
if [ "${#parents[@]}" -eq 2 ] && [ "${parents[1]}" = "$HEAD_SHA" ] \
  && [ "${parents[0]}" != "$BASE_TIP" ]; then
  echo "::notice::Resolving the diff base from the merge commit's first parent ${parents[0]}, not base.sha $BASE_TIP"
  base_now="${parents[0]}"
fi
history="$BASE_TIP and $HEAD_SHA"
if [ "$base_now" != "$BASE_TIP" ]; then
  history="$BASE_TIP, $HEAD_SHA and $base_now"
fi

if ! retry fetch_history; then
  echo "::error::Could not fetch the history of $history. The history is" \
    "fetched without credentials, so the repository must be public or readable without them."
  exit 1
fi
# A history still shallow here would give a wrong merge-base and commit count.
if [ "$(git rev-parse --is-shallow-repository)" != false ]; then
  echo "::error::The history of $history is still shallow after the fetch"
  exit 1
fi

# The base tip is not the branch-off point, so diffing it directly pulls in
# sibling commits.
if ! merge_base="$(git merge-base "$base_now" "$HEAD_SHA")"; then
  echo "::error::Could not resolve the merge-base of $base_now and $HEAD_SHA"
  exit 1
fi

# HEAD is the checked-out merge commit: the working tree, and what Semgrep's
# baseline compares the merge-base with. A diff reads every file that differs
# between its two commits. So after these three, each file of the merge-base,
# the base tip and the head is local: it either matches the merge commit's
# copy or one of the diffs read it.
for tip in HEAD "$HEAD_SHA" "$BASE_TIP"; do
  if ! retry git diff --binary "$merge_base" "$tip" > /dev/null; then
    echo "::error::Could not fetch the files that differ between $merge_base and $tip"
    exit 1
  fi
done

# --missing=print reports an absent object instead of fetching it.
if ! objects="$(git rev-list --objects --no-walk --missing=print \
  "$merge_base" "$BASE_TIP" "$HEAD_SHA" HEAD)"; then
  echo "::error::Could not list the objects of $merge_base, $BASE_TIP, $HEAD_SHA and the merge commit"
  exit 1
fi
missing="$(grep -c '^?' <<<"$objects" || true)"
if [ "$missing" != 0 ]; then
  echo "::error::$missing objects of $merge_base, $BASE_TIP, $HEAD_SHA and the merge commit are not local"
  exit 1
fi

echo "Diff base: $merge_base"
echo "sha=$merge_base" >> "$GITHUB_OUTPUT"

probe_upstream_sync_point
