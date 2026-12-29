#!/usr/bin/env bash
# Start the next bot run. Called an hour after this run posted.
set -euo pipefail
MIN_WAIT_MINUTES=45

# One failed API call must not decide the outcome, so try each a few times.
retry() {
  local delay
  for delay in 5 20 60; do
    "$@" && return 0
    echo "Failed: $1 $2 $3; retrying in ${delay}s." >&2
    sleep "$delay"
  done
  "$@"
}

# If the environment's wait timer were removed, runs would start each other
# back to back forever. Refuse unless the wait really happened.
finished=$(retry gh api "repos/$GH_REPO/actions/runs/$GITHUB_RUN_ID/jobs" \
  --jq '[.jobs[] | select(.name == "check") | .completed_at][0] // empty')
[ -n "$finished" ] || { echo "Can't tell when the check job finished; not starting a run." >&2; exit 1; }
waited=$(( ($(date +%s) - $(date -d "$finished" +%s)) / 60 ))
if [ "$waited" -lt "$MIN_WAIT_MINUTES" ]; then
  echo "Only waited ${waited} min. Set a 60-minute wait timer on the hourly-timer environment." >&2
  exit 1
fi

# Only the newest run may start another. Otherwise every scheduled or manual
# run would add its own never-ending chain.
newest=$(retry gh run list --workflow check.yml --branch "$BRANCH" --limit 1 --json databaseId --jq '.[0].databaseId')
if [ "$newest" != "$GITHUB_RUN_ID" ]; then
  echo "Run $newest is newer and has its own timer; nothing to do."
  exit 0
fi
retry gh workflow run check.yml --ref "$BRANCH"
echo "Started the next run."
