"""WebSocket (Flask-SocketIO): relays Redis `alerts:new` to the browsers as `new_alert` (US-12/US-14)."""
from __future__ import annotations

import json
import logging
import time

from flask import current_app
from flask_login import current_user

from .extensions import socketio

log = logging.getLogger("shoplog.realtime")


def on_connect(auth=None):
    """Only logged-in users receive alerts."""
    if current_app.config.get("LOGIN_DISABLED") or current_user.is_authenticated:
        return True
    return False


def register_handlers() -> None:
    """Attach the handlers to the current Socket.IO server (called by create_app after init_app,
    so that every app instance gets them, e.g. in tests)."""
    socketio.on_event("connect", on_connect)


def relay(raw) -> dict | None:
    """Turn one Redis message into a `new_alert` Socket.IO event for every connected client."""
    try:
        data = json.loads(raw if isinstance(raw, str) else raw.decode())
    except (ValueError, AttributeError):
        log.warning("invalid alert message ignored")
        return None
    socketio.emit("new_alert", data)
    return data


def start_alert_relay(redis_url: str, channel: str) -> None:
    """Background green thread: subscribe to Redis and relay forever (reconnects every 5 s).
    Uses its own connection without read timeout: a subscription blocks until a message arrives."""
    import redis

    def loop():
        client = redis.Redis.from_url(redis_url, decode_responses=True, socket_timeout=None,
                                      socket_keepalive=True, health_check_interval=30)
        while True:
            try:
                pubsub = client.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(channel)
                log.info("alert relay subscribed", extra={"context": {"channel": channel}})
                for message in pubsub.listen():
                    if message and message.get("type") == "message":
                        relay(message["data"])
            except Exception as exc:  # noqa: BLE001
                log.error("alert relay disconnected", extra={"context": {"error": str(exc)}})
                time.sleep(5)

    socketio.start_background_task(loop)
