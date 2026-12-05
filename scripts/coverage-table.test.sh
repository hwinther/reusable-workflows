#!/usr/bin/env bash
# Tests for .github/actions/dotnet-build/scripts/coverage-table.sh.
# Run: bash scripts/coverage-table.test.sh (non-zero exit if a case fails).
set -uo pipefail
export LC_ALL=C.UTF-8

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT="$REPO_ROOT/.github/actions/dotnet-build/scripts/coverage-table.sh"
WORK="$REPO_ROOT/.test-work/coverage-table"
rm -rf "$WORK"
mkdir -p "$WORK"

PASS=0
FAIL=0

# expect <case> <json> <grep -F pattern that must be in the output, or "EMPTY"> [VAR=value ...]
expect() {
  local name="$1" json="$2" want="$3"
  shift 3
  printf '%s' "$json" > "$WORK/$name.json"
  rm -f "$WORK/$name.md"
  env SUMMARY_JSON="$WORK/$name.json" OUT_MD="$WORK/$name.md" "$@" bash "$SCRIPT" > "$WORK/$name.log" 2>&1
  local rc=$?
  if [ "$want" = "EMPTY" ]; then
    if [ $rc -eq 0 ] && [ ! -s "$WORK/$name.md" ]; then PASS=$((PASS+1)); return; fi
  # Byte match (LC_ALL=C): the emoji in the patterns trip some UTF-8 greps.
  elif [ $rc -eq 0 ] && LC_ALL=C grep -qF -- "$want" "$WORK/$name.md"; then
    PASS=$((PASS+1)); return
  fi
  FAIL=$((FAIL+1))
  echo "❌ $name (exit $rc)"
  echo "    want: $want"
  sed 's/^/    got:  /' "$WORK/$name.md" 2>/dev/null
  sed 's/^/    log:  /' "$WORK/$name.log"
}

summary() { # summary <cl> <tl> <cb> <tb> <assemblies json>
  printf '{"summary":{"coveredlines":%s,"coverablelines":%s,"coveredbranches":%s,"totalbranches":%s},"coverage":{"assemblies":%s}}' "$@"
}

TWO="$(summary 1322 1390 230 290 '[
  {"name":"Domain","coveredlines":297,"coverablelines":319,"coveredbranches":77,"totalbranches":96},
  {"name":"Api","coveredlines":300,"coverablelines":400,"coveredbranches":10,"totalbranches":40},
  {"name":"Contracts","coveredlines":60,"coverablelines":60,"coveredbranches":0,"totalbranches":0}]')"

expect total-from-counts "$TWO" "| **Total** | **95.1 %** (1322 / 1390) | **79.3 %** (230 / 290) | 🟢 |"
expect sorted-first-row "$TWO" "| Api | 75.0 % (300 / 400) | 25.0 % (10 / 40) | 🟡 |"
expect no-branches-dash "$TWO" "| Contracts | 100.0 % (60 / 60) | – | 🟢 |"
expect red-below-threshold "$TWO" "| Api | 75.0 % (300 / 400) | 25.0 % (10 / 40) | 🔴 |" COVERAGE_THRESHOLDS="80 90"
expect bad-thresholds-default "$TWO" "🔴 below 40 %, 🟡 below 80 %" COVERAGE_THRESHOLDS="x y"
# shellcheck disable=SC2016 # the backticks are literal markdown
expect filters-named "$TWO" 'file filters `-*/obj/*`' FILE_FILTERS="-*/obj/*"
expect no-assemblies "$(summary 0 0 0 0 '[]')" EMPTY
expect not-json "not json" EMPTY

# Missing file: writes nothing, exits 0.
rm -f "$WORK/missing.md"
if env SUMMARY_JSON="$WORK/does-not-exist.json" OUT_MD="$WORK/missing.md" bash "$SCRIPT" && [ ! -e "$WORK/missing.md" ]; then
  PASS=$((PASS+1))
else
  FAIL=$((FAIL+1)); echo "❌ missing-file"
fi

echo "coverage-table: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
