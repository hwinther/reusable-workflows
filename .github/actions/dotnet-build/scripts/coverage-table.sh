#!/usr/bin/env bash
# Writes the "Code coverage" section of the dotnet-build PR comment from ReportGenerator's
# JsonSummary: one row per assembly with line and branch coverage summed from the counts, a
# health mark coloured by COVERAGE_THRESHOLDS, and a total row.
#
# Inputs (env):
#   SUMMARY_JSON         ReportGenerator JsonSummary (Summary.json)
#   OUT_MD               where to write the markdown
#   COVERAGE_THRESHOLDS  "red green": below red is 🔴, below green 🟡, else 🟢 (default "40 80")
#   FILE_FILTERS         the ReportGenerator -filefilters value, named in the footnote when set
# Writes nothing (and exits 0) when SUMMARY_JSON is missing or has no assemblies.
set -euo pipefail

[ -f "${SUMMARY_JSON:-}" ] || exit 0
jq -e '(.coverage.assemblies // []) | length > 0' "$SUMMARY_JSON" > /dev/null 2>&1 || exit 0

read -r COV_RED COV_GREEN _ <<< "${COVERAGE_THRESHOLDS:-40 80}"
[[ "${COV_RED:-}" =~ ^[0-9.]+$ ]] || COV_RED=40
[[ "${COV_GREEN:-}" =~ ^[0-9.]+$ ]] || COV_GREEN=80

{
  echo "#### 📊 Code coverage"
  echo ""
  echo "| Assembly | Lines | Branches | Health |"
  echo "|---|---:|---:|:---:|"
  # Rates come from the counts, never from an average of rates; truncated to one decimal like
  # ReportGenerator, so the table matches its section below.
  jq -r --argjson red "$COV_RED" --argjson green "$COV_GREEN" '
    def pct(c; t): if t > 0 then ((c * 1000 / t | floor) / 10 | tostring | if test("[.]") then . else . + ".0" end) + " %" else "–" end;
    def cell(c; t): if t > 0 then "\(pct(c; t)) (\(c) / \(t))" else "–" end;
    def mark(c; t): if t == 0 then "–" else (c * 100 / t) as $p | if $p < $red then "🔴" elif $p < $green then "🟡" else "🟢" end end;
    def row(name; cl; tl; cb; tb; bold):
      if bold then "| **\(name)** | **\(pct(cl; tl))** (\(cl) / \(tl)) | \(if tb > 0 then "**\(pct(cb; tb))** (\(cb) / \(tb))" else "–" end) | \(mark(cl; tl)) |"
      else "| \(name) | \(cell(cl; tl)) | \(cell(cb; tb)) | \(mark(cl; tl)) |" end;
    (.coverage.assemblies | sort_by(.name)[]
      | row(.name; .coveredlines // 0; .coverablelines // 0; .coveredbranches // 0; .totalbranches // 0; false)),
    (.summary | row("Total"; .coveredlines // 0; .coverablelines // 0; .coveredbranches // 0; .totalbranches // 0; true))
  ' "$SUMMARY_JSON"
  echo ""
  if [ -n "${FILE_FILTERS:-}" ]; then
    echo "<sub>Merged over every test project by ReportGenerator. Generated code is left out (file filters \`${FILE_FILTERS}\`). Health is line coverage: 🔴 below ${COV_RED} %, 🟡 below ${COV_GREEN} %, 🟢 from ${COV_GREEN} %.</sub>"
  else
    echo "<sub>Merged over every test project by ReportGenerator. Health is line coverage: 🔴 below ${COV_RED} %, 🟡 below ${COV_GREEN} %, 🟢 from ${COV_GREEN} %.</sub>"
  fi
  echo ""
} > "$OUT_MD"
