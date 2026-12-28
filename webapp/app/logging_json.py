"""JSON application logs: timestamp, level, logger, message, context, trace_id."""
import json
import logging
import sys
import uuid
from datetime import datetime, timezone

from flask import g, has_request_context, request


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        trace_id = getattr(record, "trace_id", None)
        if trace_id is None and has_request_context():
            trace_id = g.get("trace_id")
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "context": getattr(record, "context", {}) or {},
            "trace_id": trace_id,
        }
        if record.exc_info:
            payload["context"] = {**payload["context"], "exception": self.formatException(record.exc_info)}
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(app) -> logging.Logger:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.DEBUG if app.debug else logging.INFO)
    for noisy in ("elastic_transport", "urllib3", "engineio", "socketio", "werkzeug"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    @app.before_request
    def _assign_trace_id():
        g.trace_id = request.headers.get("X-Trace-Id") or uuid.uuid4().hex[:16]

    @app.after_request
    def _return_trace_id(response):
        if has_request_context() and g.get("trace_id"):
            response.headers["X-Trace-Id"] = g.trace_id
        return response

    return logging.getLogger("shoplog")
