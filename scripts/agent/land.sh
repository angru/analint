#!/bin/sh
# Land an owner-approved, reviewed head through a GitHub pull request (squash merge).
# The owner's local checkout is never touched; only remote-tracking refs are refreshed.
#   land.sh <head-sha> <task title>
set -eu
SHA="$1"; TITLE="${2:-Agent task}"
[ "$(git rev-parse HEAD)" = "$SHA" ] || { echo "checkout moved after review" >&2; exit 1; }
# The default suite passed before review. Finish the complement on the approved
# checkout before publishing; keep stdout reserved for the runner's JSON result.
uv run --frozen pytest -q -m benchmark >&2
# GitHub sometimes fails a request transiently. Every step below is safe to repeat.
retry() { n=0; until "$@"; do n=$((n+1)); [ "$n" -lt 4 ] || return 1; echo "retrying: $1" >&2; sleep $((n*15)); done; }
BRANCH="agent/$(printf '%s' "$SHA" | cut -c1-12)"
retry git push -q origin "$SHA:refs/heads/$BRANCH"
BODY=$(printf '%s\n\n%s\n' "Plan task from the assistant app: implemented, checked and independently reviewed by agents in a Worker Board task-run, then approved by the owner." "Opened by Worker Board \`task-run\`.")
pr_url() { gh pr view "$BRANCH" --json url --jq .url 2>/dev/null || gh pr create --base main --head "$BRANCH" --title "$TITLE" --body "$BODY"; }
URL=$(retry pr_url)
merge_pr() { gh pr merge "$URL" --match-head-commit "$SHA" --squash --delete-branch >&2 || [ "$(gh pr view "$URL" --json state --jq .state)" = MERGED ]; }
retry merge_pr
retry git fetch -q origin main
printf '{"merged": "%s"}\n' "$URL"
