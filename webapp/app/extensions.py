"""Shared clients. They are created by init_backends() in create_app()."""
from flask_socketio import SocketIO

socketio = SocketIO()


class Backends:
    """Holds the ES / Mongo / Redis clients (replaceable by fakes in tests)."""

    def __init__(self):
        self.es = None
        self.mongo_client = None
        self.db = None
        self.redis = None
        self.redis_raw = None  # bytes client for Flask-Session


backends = Backends()


def init_backends(app, logger) -> dict:
    """Open connections and ping each backend; failures are logged, not fatal."""
    from elasticsearch import Elasticsearch
    from pymongo import MongoClient
    import redis

    cfg = app.config
    backends.es = Elasticsearch(cfg["ES_HOST"], request_timeout=10, retry_on_timeout=True, max_retries=2)
    backends.mongo_client = MongoClient(cfg["MONGO_URI"], serverSelectionTimeoutMS=3000, tz_aware=True)
    backends.db = backends.mongo_client[cfg["MONGO_DB"]]
    backends.redis = redis.Redis.from_url(cfg["REDIS_URL"], socket_timeout=3, decode_responses=True)
    backends.redis_raw = redis.Redis.from_url(cfg["REDIS_URL"], socket_timeout=3)

    status = check_backends()
    for name, ok in status.items():
        if ok is True:
            logger.info("backend reachable", extra={"context": {"backend": name}})
        else:
            logger.error("backend unreachable", extra={"context": {"backend": name, "error": ok}})
    return status


def check_backends() -> dict:
    """Return {name: True | 'error message'} for each backend."""
    status = {}
    try:
        status["elasticsearch"] = True if backends.es.ping() else "ping failed"
    except Exception as exc:  # noqa: BLE001
        status["elasticsearch"] = str(exc)
    try:
        backends.mongo_client.admin.command("ping")
        status["mongodb"] = True
    except Exception as exc:  # noqa: BLE001
        status["mongodb"] = str(exc)
    try:
        status["redis"] = True if backends.redis.ping() else "ping failed"
    except Exception as exc:  # noqa: BLE001
        status["redis"] = str(exc)
    return status
