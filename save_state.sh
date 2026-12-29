#!/usr/bin/env bash
# Commit posted.json and push it. If someone else pushed in the meantime,
# rebase onto their commit and try again: losing this push would make the next
# run post the same listings again.
set -u
git config user.name "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"
git add posted.json
git diff --staged --quiet || git commit -q -m "chore: update posted listings"

for attempt in 1 2 3 4 5; do
  git push -q && exit 0
  echo "Push attempt $attempt failed; rebasing and retrying."
  git pull -q --rebase || git rebase --abort 2>/dev/null
  sleep "$attempt"
done
echo "Could not push posted.json." >&2
exit 1
