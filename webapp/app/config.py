"""Configuration read from the environment (.env). No secret is hard-coded."""
import os


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class Config:
    SECRET_KEY = os.environ.get("FLASK_SECRET_KEY", "dev-only-change-me")

    ES_HOST = os.environ.get("ES_HOST", "http://localhost:9200")
    ES_INDEX_PREFIX = os.environ.get("ES_INDEX_PREFIX", "logs-ecommerce")
    ES_ERRORS_INDEX = os.environ.get("ES_ERRORS_INDEX", "logs-errors")

    MONGO_URI = os.environ.get("MONGO_URI", "mongodb://localhost:27017")
    MONGO_DB = os.environ.get("MONGO_DB", "shoplog")

    REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

    KIBANA_PUBLIC_URL = os.environ.get("KIBANA_PUBLIC_URL", "http://localhost:5601")
    KIBANA_DASHBOARD_ID = os.environ.get("KIBANA_DASHBOARD_ID", "shoplog-dashboard")
    KIBANA_ML_DASHBOARD_ID = os.environ.get("KIBANA_ML_DASHBOARD_ID", "shoplog-ml-stream")

    UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "/data/uploads")
    MAX_UPLOAD_MB = _int("MAX_UPLOAD_MB", 100)
    # Flask refuses bigger requests before the view runs (RG-02); 1 MB margin for multipart overhead.
    MAX_CONTENT_LENGTH = (MAX_UPLOAD_MB + 1) * 1024 * 1024
    INGEST_TIMEOUT_SECONDS = _int("INGEST_TIMEOUT_SECONDS", 180)
    INGEST_POLL_SECONDS = 1.0
    INGEST_STABLE_POLLS = 2

    RATE_LIMIT_PER_MIN = _int("RATE_LIMIT_PER_MIN", 100)
    SEARCH_CACHE_TTL = _int("SEARCH_CACHE_TTL", 60)

    # authentication / sessions (sessions are stored in Redis by Flask-Session)
    LOGIN_DISABLED = False
    SESSION_PERMANENT = True
    PERMANENT_SESSION_LIFETIME = 8 * 3600
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"   # blocks cross-site form posts (CSRF mitigation)
    DEMO_ADMIN_PASSWORD = os.environ.get("DEMO_ADMIN_PASSWORD", "")
    DEMO_USER_PASSWORD = os.environ.get("DEMO_USER_PASSWORD", "")

    # alerting (module G) / real time
    ALERT_DEFAULT_COOLDOWN_MIN = _int("ALERT_DEFAULT_COOLDOWN_MIN", 15)
    ALERTS_REDIS_CHANNEL = os.environ.get("ALERTS_REDIS_CHANNEL", "alerts:new")

    SOCKETIO_ASYNC_MODE = os.environ.get("SOCKETIO_ASYNC_MODE", "eventlet")
    # When False (unit tests), no connection to ES/Mongo/Redis is opened.
    CONNECT_BACKENDS = True
