#!/bin/bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$BASE_DIR"

echo "============================================================"
echo "  pgSwitch • Unified Database Backup & Recovery Platform"
echo "============================================================"

echo "[1/4] Starting Multi-Database Docker Sandbox (PG16 + MySQL8 + MinIO)..."
docker compose -f sandbox/docker-compose.yml up -d

echo "[2/4] Waiting for PostgreSQL Primary & MySQL Prod to become healthy..."
for i in {1..30}; do
    pg_health=$(docker inspect --format='{{.State.Health.Status}}' pgswitch-primary 2>/dev/null || echo "starting")
    my_health=$(docker inspect --format='{{.State.Health.Status}}' pgswitch-mysql 2>/dev/null || echo "starting")
    if [ "$pg_health" = "healthy" ] && [ "$my_health" = "healthy" ]; then
        echo "      Databases are healthy!"
        break
    fi
    sleep 2
done

echo "[3/4] Setting up Python virtual environment (.venv)..."
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
pip install --quiet --upgrade pip
pip install --quiet -r orchestrator/requirements.txt

echo "[4/4] Launching FastAPI Control Plane on http://localhost:8000 ..."
echo "      Press Ctrl+C to stop."
exec uvicorn orchestrator.main:app --host 0.0.0.0 --port 8000

