# Build context: repository root (see docker-compose.yml)
FROM python:3.11-slim AS builder
COPY alert_worker/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --prefix=/install -r /tmp/requirements.txt

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=builder /install /usr/local
RUN useradd --uid 1000 --create-home app
WORKDIR /app
COPY alert_worker/ /app/alert_worker/
USER app
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD ["python", "/app/alert_worker/healthcheck.py"]
CMD ["python", "-m", "alert_worker.worker"]
