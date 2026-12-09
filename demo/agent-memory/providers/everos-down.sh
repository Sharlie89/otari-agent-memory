#!/usr/bin/env bash
# Stops the EverOS server ./everos-up.sh started. Its memory root (the root directory next to its checkout) stays.
HERE="$(cd "$(dirname "$0")" && pwd)"
PORT="${EVEROS_PORT:-8050}"
[ -f "$HERE/everos.pid" ] && { pkill -P "$(cat "$HERE/everos.pid")" 2>/dev/null; kill "$(cat "$HERE/everos.pid")" 2>/dev/null; rm -f "$HERE/everos.pid"; }
pid=$(lsof -ti "tcp:$PORT" -sTCP:LISTEN 2>/dev/null) && kill $pid 2>/dev/null && echo "everos stopped"
exit 0
