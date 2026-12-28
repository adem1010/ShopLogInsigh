# Build context: repository root (see docker-compose.yml)
FROM python:3.11-slim AS builder
WORKDIR /build
COPY webapp/requirements.txt webapp/requirements-dev.txt ./
ARG INSTALL_DEV=false
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt \
 && if [ "$INSTALL_DEV" = "true" ]; then pip install --no-cache-dir --prefix=/install -r requirements-dev.txt; fi

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EVENTLET_NO_GREENDNS=yes \
    ES_TEMPLATE_DIR=/app/elasticsearch \
    UPLOAD_DIR=/data/uploads
COPY --from=builder /install /usr/local
RUN useradd --uid 1000 --create-home app && mkdir -p /data/uploads && chown -R app:app /data
WORKDIR /app
COPY webapp/ /app/
COPY scripts/ /app/scripts/
COPY alert_worker/ /app/alert_worker/
COPY elasticsearch/ /app/elasticsearch/
RUN chmod +x /app/entrypoint.sh
USER app
EXPOSE 8000
ENTRYPOINT ["/app/entrypoint.sh"]
