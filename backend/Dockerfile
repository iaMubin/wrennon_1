FROM python:3.15-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1

# Install dependencies first (cached layer — only re-runs when
# requirements.txt changes, not on every code change)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the backend code
COPY . .

# NOTE: If Render's build context is set to the root directory, 
# this will copy the whole repo. If it's set to 'backend', we can't access 'frontend'.

# Install curl for healthchecks and postgresql-client (pg_dump) for automated DB backups
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl postgresql-client \
    && rm -rf /var/lib/apt/lists/*


# Create a non-root user and ensure runtime data/upload/backup directories exist
RUN useradd -m appuser \
    && mkdir -p /app/data /app/data/backups /app/uploads \
    && chown -R appuser:appuser /app

# Switch to the non-root user
USER appuser

# Fix Windows CRLF line endings and make startup scripts executable
RUN sed -i 's/\r$//' start.sh pre_deploy.sh && chmod +x start.sh pre_deploy.sh

EXPOSE 8000

# Readiness check verifies DB + Redis connectivity so unhealthy containers stop receiving traffic
HEALTHCHECK --interval=30s --timeout=10s --start-period=45s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-8000}/ready" || exit 1

# start.sh supports RUN_ROLE=all|web|worker and runs safe migration boot + uvicorn/worker.
# Policy-doc ingestion (needs GROQ/COHERE/PINECONE env vars) lives in pre_deploy.sh.
CMD ["./start.sh"]
