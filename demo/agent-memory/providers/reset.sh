#!/usr/bin/env bash
# Starts the providers demo over: stops it, drops its database and its keys, and brings it up seeded again.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
"$HERE/down.sh"
docker exec otari-memory-pg psql -U otari -d otari -v ON_ERROR_STOP=1 -qc "drop database if exists otari_providers_demo with (force)"
rm -f "$HERE/keys.env"
"$HERE/up.sh"
