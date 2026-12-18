#!/usr/bin/env bash
# Annlex fork safety check: exit non-zero if any pattern removed by the fork's
# safety patches is back anywhere in scripts/. Run after every upstream merge.
# Matching is case-insensitive (upstream writes ZenRows, ScrapFly) and covers
# comments and docstrings too.
set -u

cd "$(dirname "$0")" || exit 2

patterns=(
  'verify=False'
  'disable_warnings'
  'r2_sync'
  'zenrows'
  'scrapfly'
  'api.exa.ai'
  'curl_cffi'
  'Mozilla/5.0'
  'Vaquill ingestion bot'
)

args=()
for p in "${patterns[@]}"; do
  args+=(-e "$p")
done

grep -rnIiF --exclude="$(basename "$0")" "${args[@]}" .
status=$?
if [ "$status" -eq 0 ]; then
  echo "annlex_safety_check: FAILED, the matches above must be removed" >&2
  exit 1
elif [ "$status" -ne 1 ]; then
  echo "annlex_safety_check: grep error (status $status)" >&2
  exit 2
fi
echo "annlex_safety_check: OK"
