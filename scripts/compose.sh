#!/usr/bin/env bash
# docker compose for Foo's stack plus the platform overlay: scripts/compose.sh up -d --wait
cd "$(dirname "$0")/.."
exec docker compose -p takehome -f docker-compose.yml -f deploy/compose.platform.yml "$@"
