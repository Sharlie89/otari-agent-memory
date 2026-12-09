#!/usr/bin/env bash
# Stops the provider and the gateway the providers demo started. The database and the containers stay.
HERE="$(cd "$(dirname "$0")" && pwd)"
for name in gateway provider; do
  pid_file="$HERE/$name.pid"
  [ -f "$pid_file" ] || continue
  pkill -P "$(cat "$pid_file")" 2>/dev/null; kill "$(cat "$pid_file")" 2>/dev/null
  rm -f "$pid_file"; echo "$name stopped"
done
# uv run leaves the server as a grandchild, so catch whatever is still listening.
for port in 8030 8040; do
  pid=$(lsof -ti "tcp:$port" -sTCP:LISTEN 2>/dev/null) && kill $pid 2>/dev/null && echo "stopped :$port"
done
exit 0
