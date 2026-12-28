#!/bin/sh
set -e
# The uploads folder is shared with Logstash through a bind mount. If Docker
# Desktop starts before WSL has mounted the project, the container gets an empty
# root-owned folder instead: exit so that Docker restarts us with the real mount.
UPLOAD_DIR="${UPLOAD_DIR:-/data/uploads}"
if ! mkdir -p "$UPLOAD_DIR/.staging" 2>/dev/null || ! [ -w "$UPLOAD_DIR/.staging" ]; then
  echo "{\"level\": \"ERROR\", \"logger\": \"entrypoint\", \"message\": \"upload dir not writable (bind mount missing?)\", \"context\": {\"path\": \"$UPLOAD_DIR\", \"uid\": $(id -u)}}" >&2
  sleep 5
  exit 1
fi
# Install the Elasticsearch index templates before serving traffic.
python /app/scripts/init_es.py --timeout 180
# One eventlet worker: required by Flask-SocketIO (WebSocket, module H).
exec gunicorn --worker-class eventlet --workers 1 --bind 0.0.0.0:8000 \
     --timeout 120 --access-logfile - "wsgi:app"
