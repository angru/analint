#!/bin/sh
# Repository checks for an agent task run. Default mode exits 0 and reports the result as JSON, so a
# failure goes back to the implementer through the review loop instead of ending the run.
# Prints {"passed": bool, "tail": "<last lines of output>"}.
# The linters match the CI lint job, which formats Python files only. They run first because they are fast.
run_checks() {
  uv run --frozen ruff check . &&
    uv run --frozen ruff format --check --exclude '*.md' . &&
    uv run --frozen ty check &&
    uv run --frozen pytest -q
}
# The reviewed pipeline needs a failing process when a check fails.
if [ "${1:-}" = --strict ]; then
  run_checks
  exit $?
fi
OUT=$(mktemp)
# Use the default marker selection from pyproject.toml, as in local development.
if run_checks >"$OUT" 2>&1; then
  printf '{"passed": true, "tail": ""}\n'
else
  # JSON-escape the last 30 lines with shell tools only (no Python in the sandbox).
  TAIL=$(tail -n 30 "$OUT" | cut -c1-240 | sed 's/\\/\\\\/g; s/"/\\"/g' | tr '\t' ' ' | awk 'BEGIN{ORS="\\n"} {print}')
  printf '{"passed": false, "tail": "%s"}\n' "$TAIL"
fi
rm -f "$OUT"
exit 0
