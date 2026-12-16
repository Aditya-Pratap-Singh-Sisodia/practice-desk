#!/usr/bin/env bash
set -euo pipefail

PORT="${PORT:-7860}"

# Initialize schema safely once before launching parallel processes
python -c "from app.db import init_db; init_db()"

# Start standalone background worker OS process (isolated from Uvicorn's GIL/event loop)
python -m app.worker &
WORKER_PID=$!

# Start FastAPI web server
uvicorn app.main:app --host 0.0.0.0 --port "${PORT}" &
API_PID=$!

cleanup() {
  kill -TERM "${WORKER_PID}" "${API_PID}" 2>/dev/null || true
  wait "${WORKER_PID}" "${API_PID}" 2>/dev/null || true
}
trap cleanup SIGTERM SIGINT

# Exit container if either process dies unexpectedly so orchestrator restarts cleanly
wait -n "${WORKER_PID}" "${API_PID}"
EXIT_CODE=$?
cleanup
exit "${EXIT_CODE}"
