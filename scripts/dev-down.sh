#!/usr/bin/env bash
# Stop the processes started by scripts/dev-up.sh.
cd "$(dirname "$0")/.."
for pid in .run/*.pid; do
  [ -f "$pid" ] || continue
  pkill -P "$(cat "$pid")" 2>/dev/null; kill "$(cat "$pid")" 2>/dev/null
  rm -f "$pid"
done
echo "stopped"
