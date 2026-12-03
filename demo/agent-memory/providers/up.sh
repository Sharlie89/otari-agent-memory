#!/usr/bin/env bash
# Starts the memory providers demo in the background and seeds it. Safe to run again.
#   - its own secrets in providers/.env and its own database, otari_providers_demo, in the otari-memory-pg container
#   - the guardrails service (the agent memory demo's docker-compose.yml)
#   - the reference memory provider on http://127.0.0.1:8040 (log: provider.log)
#   - the gateway on http://127.0.0.1:8030 (log: gateway.log)
#   - Alice and Bob with keys, memory on, and the organization's prompt-injection guardrail also checking memory
# ./down.sh stops the provider and the gateway.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
DEMO="$(dirname "$HERE")"
# OTARI_DIR: the checkout the gateway runs from (default: the one this demo is in).
ROOT="$(cd "${OTARI_DIR:-$DEMO/../..}" && pwd)"
ENV_FILE="$HERE/.env"
UV=(uvx --from uv==0.13.8 uv)
API=http://127.0.0.1:8030/api/v1

echo "== secrets"
touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
add_secret() { grep -q "^$1=" "$ENV_FILE" || { printf '%s=%s\n' "$1" "$(eval "$2")" >>"$ENV_FILE"; echo "added $1"; }; }
add_secret OTARI_SECRET_KEY \
  "(cd '$ROOT' && ${UV[*]} run --frozen python -c 'from gateway.services.secret_box import generate_secret_key; print(generate_secret_key())')"
add_secret OTARI_MASTER_KEY 'echo "sk-local-$(openssl rand -hex 16)"'
add_secret OTARI_PROVIDER_ACCOUNT_PEPPER 'openssl rand -base64 32'
set -a; . "$ENV_FILE"; set +a

echo "== postgres"
if ! docker container inspect otari-memory-pg >/dev/null 2>&1; then
  docker run -d --name otari-memory-pg -e POSTGRES_USER=otari -e POSTGRES_PASSWORD=otari -e POSTGRES_DB=otari \
    -v otari-memory-pg:/var/lib/postgresql/data -p 127.0.0.1:5433:5432 postgres:16-alpine >/dev/null
fi
docker start otari-memory-pg >/dev/null
for _ in $(seq 1 30); do docker exec otari-memory-pg pg_isready -U otari >/dev/null 2>&1 && break; sleep 1; done
pg() { docker exec otari-memory-pg psql -U otari -d otari -v ON_ERROR_STOP=1 -Atc "$1"; }
[ -n "$(pg "select 1 from pg_roles where rolname = 'otari_app'")" ] ||
  pg "create role otari_app login password 'otari_app' nosuperuser nobypassrls"
[ -n "$(pg "select 1 from pg_database where datname = 'otari_providers_demo'")" ] ||
  pg "create database otari_providers_demo owner otari_app"

echo "== guardrails service"
case "$(uname -m)" in arm64|aarch64) triple="aarch64-linux-gnu" ;; *) triple="x86_64-linux-gnu" ;; esac
OTARI_ENCODERFILE_IMAGE="docker.io/mzdotai/piguard.${triple}-encoderfile:v0.6.2" \
  docker compose -f "$DEMO/docker-compose.yml" -p otari-memory-guardrails up -d >/dev/null 2>&1
echo "up"

echo "== ollama"
curl -sf http://127.0.0.1:11434/api/tags >/dev/null || { (ollama serve >/dev/null 2>&1 &); sleep 3; }
for model in nomic-embed-text qwen2.5:3b qwen2.5:7b; do ollama pull "$model" >/dev/null 2>&1; echo "$model"; done

start() { # name port command...
  local name=$1 port=$2; shift 2
  if curl -s -o /dev/null "http://127.0.0.1:$port/"; then echo "$name already up on :$port"; return; fi
  (cd "$HERE" && nohup "$@" </dev/null >"$HERE/$name.log" 2>&1 & echo $! >"$HERE/$name.pid")
  echo "$name starting (log: $name.log)"
}
echo "== the reference memory provider and the gateway"
start provider 8040 "${UV[@]}" run --project "$ROOT" --frozen python "$HERE/reference_server.py" --port 8040
start gateway 8030 "${UV[@]}" run --project "$ROOT" --frozen otari serve -c "$HERE/otari-config.yml"
curl -sf -o /dev/null --retry 120 --retry-connrefused --retry-delay 1 "$API/health" ||
  { echo "the gateway did not come up: see gateway.log" >&2; exit 1; }
echo "gateway up on http://127.0.0.1:8030"

"$HERE/seed.sh"
