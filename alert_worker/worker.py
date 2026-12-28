"""alert-worker container: evaluates the alert rules every ALERT_INTERVAL_SECONDS (APScheduler)."""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HEARTBEAT = Path(os.environ.get("HEARTBEAT_FILE", "/tmp/alert_worker.heartbeat"))


class JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {"timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
                   "level": record.levelname, "logger": record.name, "message": record.getMessage(),
                   "context": getattr(record, "context", {}) or {}, "trace_id": getattr(record, "trace_id", None)}
        if record.exc_info:
            payload["context"]["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for noisy in ("elastic_transport", "urllib3", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return logging.getLogger("alert_worker")


def config_from_env() -> dict:
    e = os.environ.get
    return {
        "es": e("ES_HOST", "http://localhost:9200"),
        "index": f"{e('ES_INDEX_PREFIX', 'logs-ecommerce')}-*",
        "mongo_uri": e("MONGO_URI", "mongodb://localhost:27017"), "mongo_db": e("MONGO_DB", "shoplog"),
        "redis_url": e("REDIS_URL", "redis://localhost:6379/0"),
        "channel": e("ALERTS_REDIS_CHANNEL", "alerts:new"),
        "interval": int(e("ALERT_INTERVAL_SECONDS", "60")),
        "cooldown": int(e("ALERT_DEFAULT_COOLDOWN_MIN", "15")),
        "notify": {
            "app_url": e("APP_PUBLIC_URL", "http://localhost:8000"),
            "slack_webhook": e("SLACK_WEBHOOK_URL", ""), "discord_webhook": e("DISCORD_WEBHOOK_URL", ""),
            "smtp_host": e("SMTP_HOST", ""), "smtp_port": e("SMTP_PORT", "587"), "smtp_user": e("SMTP_USER", ""),
            "smtp_password": e("SMTP_PASSWORD", ""), "smtp_from": e("SMTP_FROM", ""), "email_to": e("ALERT_EMAIL_TO", ""),
        },
    }


def build(cfg: dict, log):
    from elasticsearch import Elasticsearch
    from pymongo import MongoClient
    import redis

    from .engine import AlertEngine
    from .notifiers import Notifier
    from .store import AlertStore, RuleStore

    es = Elasticsearch(cfg["es"], request_timeout=20)
    db = MongoClient(cfg["mongo_uri"], tz_aware=True, serverSelectionTimeoutMS=5000)[cfg["mongo_db"]]
    r = redis.Redis.from_url(cfg["redis_url"], socket_timeout=5)
    rules, alerts = RuleStore(db["alert_rules"]), AlertStore(db["alerts"])
    rules.ensure_indexes()
    alerts.ensure_indexes()
    seeded = rules.seed_defaults(cfg["cooldown"])
    if seeded:
        log.info("default rules seeded", extra={"context": {"count": seeded}})
    channels = [c for c in ("slack", "discord") if cfg["notify"][f"{c}_webhook"]]
    if cfg["notify"]["smtp_host"]:
        channels.append("email")
    log.info("notification channels", extra={"context": {"configured": channels}})
    return AlertEngine(es, rules, alerts, Notifier(cfg["notify"]), lambda msg: r.publish(cfg["channel"], msg),
                       index=cfg["index"], default_cooldown=cfg["cooldown"])


def main() -> int:
    from apscheduler.schedulers.blocking import BlockingScheduler

    log = setup_logging()
    cfg = config_from_env()
    while True:  # wait for the backends (compose health checks normally make this instant)
        try:
            engine = build(cfg, log)
            break
        except Exception as exc:  # noqa: BLE001
            log.error("backends not ready", extra={"context": {"error": str(exc)}})
            time.sleep(5)

    def tick():
        started = time.monotonic()
        try:
            summary = engine.run_cycle()
            summary["seconds"] = round(time.monotonic() - started, 2)
            log.info("cycle done", extra={"context": summary})
        except Exception:  # noqa: BLE001
            log.exception("cycle failed")
        HEARTBEAT.write_text(str(time.time()))

    sched = BlockingScheduler(timezone="UTC")
    sched.add_job(tick, "interval", seconds=cfg["interval"], next_run_time=datetime.now(timezone.utc),
                  max_instances=1, coalesce=True)
    log.info("alert worker started", extra={"context": {"interval_s": cfg["interval"]}})
    sched.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
