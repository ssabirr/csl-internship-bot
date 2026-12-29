#!/usr/bin/env bash
# If the bot hasn't had a successful posting job for MAX_QUIET_HOURS, or its
# hourly timer failed, start a run and open an issue assigned to the owner
# (GitHub emails them). Close the issue once it recovers.
set -euo pipefail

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

# Look at individual jobs, not whole runs: a run stays "in progress" for an
# hour while its timer waits.
last="" timer=""
# Assigned first: inside "for", a failed call would look like "no runs".
ids=$(retry gh run list --workflow check.yml --branch "$BRANCH" --limit 30 --json databaseId --jq '.[].databaseId')
for id in $ids; do
  jobs=$(retry gh api "repos/$GH_REPO/actions/runs/$id/jobs" \
    --jq '.jobs[] | select(.conclusion == "success" or .conclusion == "failure") | [.name, .conclusion, .completed_at] | join(" ")')
  while read -r name result at; do
    if [ "$name $result" = "check success" ] && [ -z "$last" ]; then last=$at; fi
    if [ "$name" = "start-next-run" ] && [ -z "$timer" ]; then timer=$result; fi
  done <<< "$jobs"
  if [ -n "$last" ] && [ -n "$timer" ]; then break; fi
done

hours=$(( ($(date +%s) - $(date -d "${last:-1970-01-01T00:00:00Z}" +%s)) / 3600 ))
problem=""
if [ "$timer" = "failure" ]; then problem="Its hourly timer failed, so runs will be hours apart."; fi
if [ "$hours" -ge "$MAX_QUIET_HOURS" ]; then
  problem="It has not finished a run successfully in the last $MAX_QUIET_HOURS hours (last success: ${last:-none in the last 30 runs})."
fi

# Restart first, so a problem with issues can't get in the way of recovery.
restarted="A new run has been started."
if [ -n "$problem" ]; then
  echo "Problem: $problem"
  retry gh workflow run check.yml --ref "$BRANCH" || restarted="Starting a new run failed too."
fi

# Only our own issue counts: anyone can open one with the same title.
issue=$(retry gh issue list --state open --author "github-actions[bot]" --limit 100 --json number,title \
  --jq "[.[] | select(.title == \"$TITLE\") | .number][0] // empty")
if [ -z "$problem" ]; then
  echo "Healthy: last success was ${hours}h ago ($last)."
  if [ -n "$issue" ]; then gh issue close "$issue" --comment "The bot is working again (last success: $last)."; fi
elif [ -z "$issue" ]; then
  retry gh issue create --title "$TITLE" --assignee "$OWNER" --body "$problem

$restarted This closes by itself once the bot recovers. If it stays open, check the latest runs: https://github.com/$GH_REPO/actions/workflows/check.yml"
fi
