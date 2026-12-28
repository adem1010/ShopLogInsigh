# Build context: repository root (see docker-compose.yml). One image, two services:
#   stream-producer : python producer.py      stream-ml : python stream_ml.py (default)
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
COPY streaming/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt pytest==8.3.3
RUN useradd --uid 1000 --create-home app
WORKDIR /app
COPY scripts/generate_logs.py /app/scripts/generate_logs.py
COPY alert_worker/ /app/alert_worker/
COPY streaming/ /app/
USER app
CMD ["python", "stream_ml.py"]
