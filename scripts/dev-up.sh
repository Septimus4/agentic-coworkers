#!/usr/bin/env bash
# Start the platform processes on the host, for development. Logs go to .run/.
# Needs: the Foo stack up, the platform database up, and `python -m coworkers.bootstrap` done.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p .run
set -a; for f in deploy/.secrets/*.env; do . "$f"; done; set +a
export STS_ISSUER=http://localhost:8000/sts STS_JWKS_URL=http://localhost:8000/sts/jwks.json

start() { # name, command...
  local name=$1; shift
  nohup "$@" > ".run/$name.log" 2>&1 &
  echo $! > ".run/$name.pid"
  echo "started $name (pid $!)"
}

start api uv run uvicorn coworkers.api.app:app --port 8000
PORT=9101 CONNECTOR_AUDIENCE=http://localhost:9101/mcp REDMINE_URL=http://localhost:3080 \
  start tickets uv run python -m coworkers.connectors tickets
PORT=9102 CONNECTOR_AUDIENCE=http://localhost:9102/mcp GITEA_URL=http://localhost:3000 \
  start code uv run python -m coworkers.connectors code
PORT=9103 CONNECTOR_AUDIENCE=http://localhost:9103/mcp BOOKSTACK_URL=http://localhost:6875 \
  start wiki uv run python -m coworkers.connectors wiki

until curl -fsS localhost:8000/healthz > /dev/null 2>&1; do sleep 1; done
uv run python -m coworkers.sync

start provisioner uv run python -m coworkers.provision
start surface uv run python -m coworkers.surface
start worker uv run python -m coworkers.worker
echo "up. Logs: .run/*.log   Stop: scripts/dev-down.sh"
