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
#   1. The commit history of BASE_TIP and HEAD_SHA, with their trees but no
#      blobs (`--filter=blob:none`). `git merge-base` and `git rev-list` read
#      commits only, so they see the same graph a full clone has. The filter
#      is not `tree:0`: on git 2.56, deepening a shallow clone with `tree:0`
#      aborts in index-pack ("BUG: builtin/pack-objects.c: should_include_obj
#      should only be called on existing objects").
#   2. The tree and blobs of the merge-base. The diffs below read them, and
#      git fetches each missing object on demand while they run.
#
# In the ordinary mode every network read happens in this script, which fails
# the step when a fetch fails or any object of the four commits is still missing
# at the end. The later steps read the commit graph and those four commits'
# files only, so they never fetch. A fetch there that failed would read as an
# empty diff, and a rule grep would pass.
#
# Inputs, environment variables: BASE_TIP, HEAD_SHA and GITHUB_OUTPUT, which
# receives `sha=<merge-base>` and `upstream_sha=<upstream sync point or empty>`.
# UPSTREAM_PROBE_ONLY=1 is the deliberate exception: it skips the merge-base
# object preload and emits only `upstream_sha`. Security Scope Review already
# checks out the base with full history, and preloading the ordinary merge-base
# diff there would download the very upstream-sized diff the probe exists to
# avoid; that lane's own diff step materializes the objects it reads before any
# credential exists.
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
    origin "$BASE_TIP" "$HEAD_SHA"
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
probe_upstream_sync_point() {
  upstream_sha=""
  # Merge-base answers in a shallow checkout can be truncated before the probe
  # starts, so the probe declines there rather than risk naming the wrong sync
  # point. Ordinary mode has already completed and checked the input histories;
  # probe-only mode's contract is the full-history base checkout Security Scope
  # Review uses.
  if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
    echo "::notice::The checkout is shallow, so the upstream sync point was not probed; scanning against the standard base."
    echo "upstream_sha=" >> "$GITHUB_OUTPUT"
    return 0
  fi
  # The override exists so the script's own test harness can point the probe at a
  # local remote; nothing else should set it.
  upstream_url="${CODE_REVIEW_UPSTREAM_URL:-https://github.com/kirodotdev/KiroCrew.git}"
  if git fetch --no-tags --no-recurse-submodules --quiet --filter=blob:none \
      "$upstream_url" refs/heads/main; then
    upstream_tip="$(git rev-parse FETCH_HEAD)"
    base_sync_point="$(git merge-base "$upstream_tip" "$BASE_TIP" 2>/dev/null || true)"
    head_sync_point="$(git merge-base "$upstream_tip" "$HEAD_SHA" 2>/dev/null || true)"
    # Difference alone is not forward movement: a pull request whose head was
    # branched before the base's latest sync has the OLDER upstream merge-base,
    # and using it would change an ordinary behind-main pull request. Only a
    # head sync point that descends from the base's sync point moved the fork's
    # upstream reference forward.
    if [ -n "$head_sync_point" ] && [ "$head_sync_point" != "$base_sync_point" ] && \
        git merge-base --is-ancestor "$base_sync_point" "$head_sync_point"; then
      if [ "${UPSTREAM_PROBE_ONLY:-}" = "1" ]; then
        # Probe-only mode's consumer is another job in Security Scope Review,
        # so blobs fetched into this disposable checkout would be discarded.
        # The blobless upstream fetch above already proved the sync-point
        # commit and the input histories are locally readable; that job's own
        # pre-credential diff step materializes whatever bytes it reads.
        upstream_sha="$head_sync_point"
      # The blobless fetch above is enough for merge-base. In ordinary mode the
      # consumer is THIS checkout, so complete the one sync-point tree without
      # pulling the rest of upstream's blobs. A depth-1 fetch writes a shallow
      # boundary; immediately unshallow against the fork's origin. The sync
      # point is by construction an ancestor of HEAD, so that restores the
      # caller's complete commit graph while keeping the tree blobs the
      # depth-1 fetch just brought in. A failed restore is not a probe miss:
      # continuing would let rev-list reads see a truncated graph, so fail.
      elif git fetch --no-tags --no-recurse-submodules --quiet --depth 1 \
          "$upstream_url" "$head_sync_point"; then
        if [ "$(git rev-parse --is-shallow-repository)" = true ] && \
            ! git fetch --no-tags --no-recurse-submodules --quiet --unshallow --filter=blob:none \
              origin "$BASE_TIP" "$HEAD_SHA"; then
          echo "::error::The upstream sync point fetch left the checkout shallow; refusing to continue with a truncated graph."
          exit 1
        fi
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
}

if [ "${UPSTREAM_PROBE_ONLY:-}" = "1" ]; then
  # Probe-only callers start from a full-history base checkout, so the input
  # histories need no unshallow and the merge-base diff needs no object preload.
  # The head can still be absent from that checkout. Fetch just the two input
  # tips, blobless; a failure leaves the probe unable to name a sync point and
  # therefore produces the standard-base answer rather than failing the review.
  for sha in "$BASE_TIP" "$HEAD_SHA"; do
    if ! git cat-file -e "$sha^{commit}" 2>/dev/null; then
      git fetch --no-tags --no-recurse-submodules --quiet --filter=blob:none \
        origin "$sha" || true
    fi
  done
  probe_upstream_sync_point
  exit 0
fi

if ! retry fetch_history; then
  echo "::error::Could not fetch the history of $BASE_TIP and $HEAD_SHA. The history is" \
    "fetched without credentials, so the repository must be public or readable without them."
  exit 1
fi
# A history still shallow here would give a wrong merge-base and commit count.
if [ "$(git rev-parse --is-shallow-repository)" != false ]; then
  echo "::error::The history of $BASE_TIP and $HEAD_SHA is still shallow after the fetch"
  exit 1
fi

# base.sha is the base branch tip when the PR event fired, not the branch-off
# point, so diffing it directly pulls in sibling commits.
if ! merge_base="$(git merge-base "$BASE_TIP" "$HEAD_SHA")"; then
  echo "::error::Could not resolve the merge-base of $BASE_TIP and $HEAD_SHA"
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
