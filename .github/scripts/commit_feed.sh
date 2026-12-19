#!/usr/bin/env bash
# Commits the feed files that changed, and proves the app's own URL serves them afterwards.
# Usage: commit_feed.sh latest.json [latest-beta.json ...]
set -eu
[ "$#" -ge 1 ] || { echo "usage: commit_feed.sh FEED..." >&2; exit 2; }

CHANGED=""
for FEED in "$@"; do
  # A file the repo does not have yet is a change too: git diff says nothing about it.
  if [ -n "$(git status --porcelain -- "$FEED")" ]; then CHANGED="$CHANGED $FEED"; fi
done
if [ -z "$CHANGED" ]; then
  echo "$* already say this build"
  exit 0
fi

git config user.name "instinct-feed"
git config user.email "feed@users.noreply.github.com"
git add $CHANGED
SUM=$(for f in $CHANGED; do printf '%s %s, ' "$f" "$(python3 -c "import json;print(json.load(open('$f'))['versionCode'])")"; done)
git commit -m "feed: ${SUM%, }"
git pull --rebase --autostash origin main
git push

for FEED in $CHANGED; do
  WANT=$(python3 -c "import json;print(json.load(open('$FEED'))['versionCode'])")
  i=0
  while [ $i -lt 20 ]; do
    GOT=$(curl -s "https://raw.githubusercontent.com/$GITHUB_REPOSITORY/main/$FEED?cb=$(date +%s)" \
      | python3 -c "import sys,json;print(json.load(sys.stdin).get('versionCode',''))" || true)
    [ "$GOT" = "$WANT" ] && { echo "OK $FEED serves $WANT"; break; }
    i=$((i+1)); sleep 3
    [ $i -ge 20 ] && { echo "FAIL $FEED still serves '$GOT', wanted $WANT" >&2; exit 1; }
  done
done
