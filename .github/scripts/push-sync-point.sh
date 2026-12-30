#!/usr/bin/env bash
# Fork (.fork-sync.yml changelog-gate-follows-upstream-on-sync-push and
# bare-rename-scan-owned-by-fast-gate): the upstream sync point a push to the
# default branch merged in, or nothing.
#
#   UPSTREAM="$(bash .github/scripts/push-sync-point.sh "$BEFORE" "$AFTER")"
#
# On a pull request the gates already learn the sync point from
# code-review-history.sh. A push that lands a merged upstream sync carries the
# same upstream history, but the gates were handed only `github.event.before` and
# so charged upstream's own text to the fork. This asks the same probe, with the
# push's two ends as its inputs: the sync point is named only when the pushed
# commit's upstream merge-base descends from the previous tip's, which the probe
# reads from the commit graph against the real upstream, never from a title,
# branch name or label.
#
# Prints the sync point (40 hex) when the push moved it forward and its tree was
# fetched. Prints nothing for an ordinary push, a branch-creation push, or when
# the probe could not tell or could not fetch: the caller then keeps the base it
# had before, so a gate never ends up comparing nothing. Diagnostics go to stderr.
set -euo pipefail

BEFORE="${1:-}"
AFTER="${2:-}"
ZERO_SHA=0000000000000000000000000000000000000000

if [ -z "$BEFORE" ] || [ "$BEFORE" = "$ZERO_SHA" ] || [ -z "$AFTER" ]; then
  exit 0
fi

out="$(mktemp)"
trap 'rm -f "$out"' EXIT
if ! BASE_TIP="$BEFORE" HEAD_SHA="$AFTER" GITHUB_OUTPUT="$out" \
    bash "$(dirname "$0")/code-review-history.sh" >&2; then
  echo "::warning::upstream sync probe failed for this push; the gate keeps its base $BEFORE" >&2
  exit 0
fi
moved="$(sed -n 's/^upstream_moved=//p' "$out" | tail -1)"
sha="$(sed -n 's/^upstream_sha=//p' "$out" | tail -1)"
case "$moved" in
  true)
    if printf '%s' "$sha" | grep -qE '^[0-9a-f]{40}$'; then
      echo "::notice::this push merges upstream up to $sha; the gate excuses only text that commit carries" >&2
      printf '%s\n' "$sha"
    else
      echo "::warning::this push moves the upstream sync point but its tree could not be fetched; the gate keeps its base $BEFORE" >&2
    fi
    ;;
  false) ;;
  *)
    echo "::warning::the upstream probe could not tell whether this push is a sync; the gate keeps its base $BEFORE" >&2
    ;;
esac
