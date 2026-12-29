#!/usr/bin/env bash
# Commit posted.json and push it. If someone else pushed in the meantime,
# rebase onto their commit and try again: losing this push would make the next
# run post the same listings again. Exits non-zero unless the state is saved.
set -u
fail() { echo "posted.json was NOT saved: $1" >&2; exit 1; }

git config user.name "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"

# Clean up after an earlier save that was killed partway, keeping the newest
# posted.json. Locks are only ever stale on a runner, where nothing else
# uses this checkout.
if [ "${GITHUB_ACTIONS:-}" = "true" ]; then
  rm -f .git/index.lock .git/HEAD.lock .git/refs/heads/*.lock
fi
if [ -d "$(git rev-parse --git-path rebase-merge)" ] || [ -d "$(git rev-parse --git-path rebase-apply)" ]; then
  # Mid-rebase, an untouched posted.json is the remote's older copy; ours is
  # safe in our commit. Only a file written since then is newer than that.
  changed=1; git diff --quiet HEAD -- posted.json && changed=0
  latest=$(mktemp) && cp posted.json "$latest" || fail "could not back it up"
  git rebase --abort || git rebase --quit || fail "stuck in a rebase"
  [ "$changed" = 0 ] || cp "$latest" posted.json || fail "could not restore it"
fi

git add posted.json || fail "git add"
git diff --staged --quiet || git commit -q -m "chore: update posted listings" || fail "git commit"

for attempt in 1 2 3; do
  timeout 20 git push -q && exit 0
  echo "Push attempt $attempt failed; rebasing and retrying."
  timeout 20 git pull -q --rebase || git rebase --abort 2>/dev/null
  sleep "$attempt"
done
fail "every push was rejected"
