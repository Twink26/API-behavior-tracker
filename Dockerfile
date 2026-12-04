# Multi-stage build for production-ready Docker image
FROM python:3.11-slim AS builder

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --user --no-cache-dir -r requirements.txt

# Production stage
FROM python:3.11-slim

WORKDIR /app

# Copy installed packages from builder
COPY --from=builder /root/.local /root/.local

# Copy application code and HTML templates
COPY app.py .
COPY templates ./templates
COPY landing ./landing

# Make sure scripts in .local are usable
ENV PATH=/root/.local/bin:$PATH

# Hosts like Render set PORT; default to 5000 for docker compose / Kubernetes
ENV PORT=5000
EXPOSE 5000

# Use gunicorn for production. WEB_CONCURRENCY = worker processes (default 2, fits 512 MB).
# exec so gunicorn gets SIGTERM directly and can shut down cleanly (flushing queued logs)
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:${PORT} --workers ${WEB_CONCURRENCY:-2} --timeout 120 --access-logfile - app:app"]
