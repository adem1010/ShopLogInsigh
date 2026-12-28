"""Per-user rate limiting in Redis: key ratelimit:<user>:<minute>, RATE_LIMIT_PER_MIN requests."""
from __future__ import annotations

import time

from flask import current_app, jsonify, render_template, request
from flask_login import current_user

EXEMPT_ENDPOINTS = {"static", "main.health"}


def _identity() -> str:
    if current_user and current_user.is_authenticated:
        return current_user.get_id()
    return f"ip:{request.remote_addr}"


def hit(redis_client, identity: str, limit: int, now: float | None = None) -> tuple[bool, int, int]:
    """Count one request; returns (allowed, count, seconds until the window resets)."""
    now = now or time.time()
    minute = int(now // 60)
    key = f"ratelimit:{identity}:{minute}"
    pipe = redis_client.pipeline()
    pipe.incr(key)
    pipe.expire(key, 70)
    count = pipe.execute()[0]
    return count <= limit, count, 60 - int(now % 60)


def install(app) -> None:
    @app.before_request
    def _rate_limit():
        r = current_app.extensions["shoplog"].get("redis")
        limit = current_app.config.get("RATE_LIMIT_PER_MIN", 0)
        if r is None or not limit or request.endpoint in EXEMPT_ENDPOINTS:
            return None
        try:
            allowed, count, reset = hit(r, _identity(), limit)
        except Exception:  # noqa: BLE001 - Redis down: do not block users
            current_app.logger.warning("rate limiter unavailable")
            return None
        if allowed:
            return None
        current_app.logger.warning("rate limit exceeded", extra={"context": {"who": _identity(), "count": count}})
        if request.path.startswith("/api/") or request.accept_mimetypes.best == "application/json" \
                or request.method != "GET":
            resp = jsonify(message=f"Trop de requêtes : {limit} par minute maximum")
        else:
            resp = render_template("error.html", code=429, message=f"Trop de requêtes ({limit}/min). Réessayez dans {reset} s.")
        if isinstance(resp, str):
            from flask import make_response
            resp = make_response(resp)
        resp.status_code = 429
        resp.headers["Retry-After"] = str(reset)
        return resp
