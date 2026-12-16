#!/usr/bin/env bash
# Resolve the commit the i18n diff-scoped gates measure against, and make it
# available locally. Prints the resolved value on stdout (empty when there is
# genuinely nothing to diff); diagnostics go to stderr.
#
#   I18N_BASE_REF="$(.github/scripts/resolve-i18n-base.sh "$I18N_BASE_REF")" || exit 1
#
# ## Why `.github/scripts/` and not the repo-root `scripts/`
#
# Root `scripts/` holds product and dev tooling that a contributor runs by hand
# (`clean.sh`, `check_npm_audit.py`). This one is workflow-only glue:
# it reads `github.event.*` values that exist nowhere else and is invoked through
# `$GITHUB_WORKSPACE` by three ci.yml steps. It lives next to the workflows that are
# its only caller. Note the repo has no shellcheck step, so a `.sh` is unlinted under
# either path — the placement costs nothing in enforcement.
#
# ## Why a script and not three copies of the same `if`
#
# Three steps in ci.yml need this (`frontend-ratchets`, `frontend-tests`, and the render
# gate in `e2e`). It used to be an inline three-liner in each, which was tolerable
# while the only case was "a PR passes origin/<base>, a push passes nothing". It is
# not tolerable now that a push passes a bare SHA, because the ref-vs-SHA handling
# and the zero-SHA guard would be triplicated shell that only one of the three would
# get fixed in.
#
# `brand-lint` is a fourth caller and is not an i18n gate. Nothing here is
# i18n-specific — it resolves "the commit this diff is measured against" for any
# diff-scoped gate — so the name is historical, not a scope.
#
# ## Two callers, two shapes
#
#   - **pull_request** — `origin/<base branch>`. A ref name, so it also needs a local
#     `refs/remotes/...` entry for the gates that resolve it by name.
#   - **push to main** — `github.event.before`, the commit this push replaced. A bare
#     SHA, which resolves on its own once fetched; creating `refs/remotes/<sha>` for
#     it would be a nonsense ref.
#
# Giving a push a base is the point of the change that introduced this file: it is
# what lets every i18n gate enforce a DIFF and report totals, instead of failing on
# a stored total that no single diff can be held responsible for. It is a sampled
# backstop rather than a per-commit one — ci.yml's concurrency group evicts a pending
# main run when a newer one queues, so some commits reach main without their own run,
# and their delta then falls between two `before` boundaries. The PR gate remains the
# primary check; this catches the interaction between two branches that passed
# separately, which is the class no PR-scoped diff can see.
set -euo pipefail

REF="${1:-}"
LABEL="${2:-the diff-scoped i18n gates}"
ZERO_SHA=0000000000000000000000000000000000000000

if [ -z "$REF" ]; then
  echo "::notice::no base commit supplied; $LABEL will report without enforcing" >&2
  exit 0
fi

# A branch-creation push reports an all-zeros predecessor. There is no earlier commit
# to compare with, so this is "nothing to diff", not a broken configuration.
if [ "$REF" = "$ZERO_SHA" ]; then
  echo "::notice::this push has no predecessor commit; $LABEL will report without enforcing" >&2
  exit 0
fi

# A pull_request run checks out GitHub's test merge commit (the PR head merged into
# the base branch), but the base it is handed is `pull_request.base.sha`, which a
# re-run keeps from the original event while the merge commit moves to the current
# base. A depth-1 checkout has no merge-base to correct that, so the gates would diff
# every base-branch change in between and charge it to the PR. The merge commit's
# first parent IS the base it was built on, so measure from that. It applies
# only when HEAD's second parent is the PR head: a checkout of the PR head itself,
# even one whose tip merged the base in, keeps the base it was given.
if [ "${GITHUB_EVENT_NAME:-}" = pull_request ] && [ -n "${GITHUB_EVENT_PATH:-}" ]; then
  PR_HEAD="$(python3 -c 'import json, sys; print(((json.load(open(sys.argv[1], encoding="utf-8")).get("pull_request") or {}).get("head") or {}).get("sha") or "")' "$GITHUB_EVENT_PATH" 2>/dev/null || true)"
  # `cat-file` reads the commit object itself, so it sees both parents even where a
  # shallow checkout grafts them away from `HEAD^1`.
  PARENTS=($(git cat-file -p HEAD | sed -n 's/^parent //p'))
  if [ -n "$PR_HEAD" ] && [ "${#PARENTS[@]}" -eq 2 ] && [ "${PARENTS[1]}" = "$PR_HEAD" ] \
    && [ "${PARENTS[0]}" != "$(git rev-parse --verify --quiet "${REF}^{commit}" 2>/dev/null || true)" ]; then
    echo "::notice::measuring $LABEL from the merge commit's first parent ${PARENTS[0]} instead of $REF" >&2
    REF="${PARENTS[0]}"
  fi
fi

# The job may already have run the probe once and exported the answer: the
# fast-gate source-gates job does exactly that, because probing nine times
# (once per gate) would fetch upstream nine times. A job-exported answer is
# validated the same way as a freshly probed one before it is trusted.
if [ -n "${I18N_UPSTREAM_SYNC_BASE:-}" ] \
  && printf '%s' "$I18N_UPSTREAM_SYNC_BASE" | grep -qE '^[0-9a-f]{40}$'; then
  DEPTH=()
  if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
    DEPTH=(--depth=1)
  fi
  if git fetch ${DEPTH[@]+"${DEPTH[@]}"} origin "$I18N_UPSTREAM_SYNC_BASE" >&2 \
    && git cat-file -e "$I18N_UPSTREAM_SYNC_BASE^{commit}" 2>/dev/null; then
    echo "::notice::upstream sync point $I18N_UPSTREAM_SYNC_BASE narrows $LABEL to the fork delta" >&2
    printf '%s\n' "$I18N_UPSTREAM_SYNC_BASE"
    exit 0
  fi
  echo "::warning::job-exported upstream sync point could not be fetched; $LABEL measures the standard base" >&2
fi

# A pull request that moves the upstream sync point forward measures the wrong
# diff from ANY base-branch ref: the base predates the merge by the whole
# upstream churn, so per-file gates scan thousands of upstream-carried files
# that upstream's own CI already validated. fast-gate.yml's flake ratchet
# solves the identical problem with a dedicated FLAKE_RATCHET_BASE export;
# every resolve-i18n-base.sh consumer gets the same narrowing here, in one
# place. An ordinary pull request has no upstream merge to find, the probe
# prints nothing, and the ref below is exactly what the caller passed.
if [ "${GITHUB_EVENT_NAME:-}" = pull_request ] && [ -n "${GITHUB_EVENT_PATH:-}" ]; then
  PR_HEAD_SHA="$(python3 -c 'import json, sys; print(((json.load(open(sys.argv[1], encoding="utf-8")).get("pull_request") or {}).get("head") or {}).get("sha") or "")' "$GITHUB_EVENT_PATH" 2>/dev/null || true)"
  if [ -n "$PR_HEAD_SHA" ]; then
    # The probe is a network fetch of upstream; consecutive consumers in one
    # job share one answer through this cache, keyed on the exact question.
    CACHE_KEY="$(printf '%s' "$REF-$PR_HEAD_SHA" | sha256sum | cut -c1-16)"
    CACHE_FILE="${RUNNER_TEMP:-/tmp}/i18n-upstream-probe-$CACHE_KEY"
    if [ ! -f "$CACHE_FILE" ]; then
      PROBE_OUT="${RUNNER_TEMP:-/tmp}/upstream-probe-$CACHE_KEY.out"
      rm -f "$PROBE_OUT"
      # Probe-only mode needs a full-history checkout and declines in a shallow
      # one. A depth-1 job runs the ordinary mode instead, which first deepens
      # the input histories without blobs (as fast-gate's source gates do), so
      # the probe can name the sync point there too.
      PROBE_ONLY=1
      if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
        PROBE_ONLY=
      fi
      if BASE_TIP="$REF" HEAD_SHA="$PR_HEAD_SHA" \
          UPSTREAM_PROBE_ONLY="$PROBE_ONLY" CODE_REVIEW_UPSTREAM_URL= \
          GITHUB_OUTPUT="$PROBE_OUT" bash "$(dirname "$0")/code-review-history.sh" >&2; then
        grep '^upstream_sha=' "$PROBE_OUT" 2>/dev/null | cut -d= -f2 > "$CACHE_FILE" || : > "$CACHE_FILE"
      else
        echo "::warning::upstream sync probe failed; $LABEL measures the standard base" >&2
        : > "$CACHE_FILE"
      fi
    fi
    UPSTREAM_SHA="$(cat "$CACHE_FILE" 2>/dev/null || true)"
    if [ -n "$UPSTREAM_SHA" ] && printf '%s' "$UPSTREAM_SHA" | grep -qE '^[0-9a-f]{40}$'; then
      # The gates read single blobs at the sync point (`git show <sha>:<path>`),
      # so one depth-1 fetch of that commit is all the object graph they need;
      # unwinding the whole shallow boundary (UPSTREAM_PROBE_MATERIALIZE) buys
      # them nothing and costs the sync's full history. `merge-base` in the
      # consumer then cannot prove ancestry in the truncated graph and falls
      # back to the sync point itself, which is the same answer. Depth only
      # into an already-shallow checkout, as below.
      DEPTH=()
      if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
        DEPTH=(--depth=1)
      fi
      if git fetch ${DEPTH[@]+"${DEPTH[@]}"} origin "$UPSTREAM_SHA" >&2 \
        && git cat-file -e "$UPSTREAM_SHA^{commit}" 2>/dev/null; then
        echo "::notice::upstream sync point $UPSTREAM_SHA narrows $LABEL to the fork delta" >&2
        printf '%s\n' "$UPSTREAM_SHA"
        exit 0
      fi
      echo "::warning::upstream sync point $UPSTREAM_SHA could not be fetched; $LABEL measures the standard base" >&2
    fi
  fi
fi

# A shallow checkout lacks the base commit. Fetching it is NOT optional and
# a failure here must fail the step: ci.yml records having watched a sibling gate skip
# itself green on an unreadable base ref and silently stop checking for a whole PR.
# Depth 1 only into a checkout that is already shallow: in a full clone (a local run,
# or a `fetch-depth: 0` job) it would make the clone and all its worktrees shallow.
DEPTH=()
if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
  DEPTH=(--depth=1)
fi
if ! git fetch ${DEPTH[@]+"${DEPTH[@]}"} origin "${REF#origin/}" >&2; then
  echo "::error::could not fetch base commit ${REF#origin/}; $LABEL cannot run" >&2
  exit 1
fi

case "$REF" in
  origin/*)
    if ! git update-ref "refs/remotes/$REF" FETCH_HEAD >&2; then
      echo "::error::could not update $REF; $LABEL cannot run" >&2
      exit 1
    fi
    ;;
esac

printf '%s\n' "$REF"
