#!/bin/bash
set -e
set -x

export RUN_ROLE=${RUN_ROLE:-all}
export WEB_CONCURRENCY=${WEB_CONCURRENCY:-2}

# SQLite cannot safely support concurrent write-heavy workers; clamp to 1 automatically.
if [[ "${DATABASE_URL:-sqlite}" == sqlite* ]] && [[ "${WEB_CONCURRENCY}" -gt 1 ]]; then
    echo "WARNING: SQLite detected; forcing WEB_CONCURRENCY=1 to avoid write lock contention."
    export WEB_CONCURRENCY=1
fi

if [[ "${SKIP_MIGRATIONS:-0}" != "1" ]] && [[ "${RUN_ROLE}" != "worker" ]]; then
    echo "==> Running database migrations (advisory-locked on Postgres)..."
    python -m app.db.migrate
fi

echo "==> Verifying app.main loads without errors..."
if ! python -c "import app.main"; then
    echo "ERROR: app.main failed to import! The traceback above is the root cause."
    exit 1
fi

if [[ "${RUN_ROLE}" == "worker" ]]; then
    echo "==> Starting Wrennon dedicated background worker/scheduler..."
    exec python -m app.worker
fi

echo "==> Starting Wrennon backend (role=${RUN_ROLE}) on port ${PORT:-8000} with ${WEB_CONCURRENCY} workers..."
# --ws-max-size: refuse WebSocket frames > 64 KiB at the protocol layer (default is
#   16 MiB). Chat text is capped at 2000 chars (re-checked by the app); uploads use HTTP.
# --timeout-graceful-shutdown: allow active SSE/WS/HTTP requests to finish cleanly on deploy.
# --proxy-headers/--forwarded-allow-ips: trust proxy X-Forwarded-For for accurate rate limiting.
exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers ${WEB_CONCURRENCY} \
    --ws-max-size 65536 --timeout-graceful-shutdown 25 \
    --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}"
