"""ShopLog Insight - Flask application factory."""
from __future__ import annotations

from datetime import datetime, timezone

from apiflask import APIFlask
from flask import Flask, jsonify, render_template, request

from .config import Config
from .extensions import backends, check_backends, init_backends, socketio
from .logging_json import setup_logging


def create_app(overrides: dict | None = None, services: dict | None = None) -> APIFlask:
    """Build the app. `services` lets tests inject fakes (files, ingestion, health)."""
    # APIFlask = Flask + OpenAPI: Swagger UI at /api/docs, spec at /api/openapi.json.
    # json_errors=False keeps the HTML error pages for the web UI (API errors stay JSON).
    app = APIFlask(__name__, title="ShopLog Insight API", version="1.0",
                   docs_path="/api/docs", spec_path="/api/openapi.json", json_errors=False)
    app.config["DESCRIPTION"] = ("API REST de ShopLog Insight : recherche dans les logs e-commerce "
                                 "indexés dans Elasticsearch, imports et statistiques.")
    app.config.from_object(Config)
    app.config.update(overrides or {})
    logger = setup_logging(app)

    # manage_session=False: Socket.IO handlers see the Flask(-Session) session, so Flask-Login works there.
    socketio.init_app(app, async_mode=app.config["SOCKETIO_ASYNC_MODE"], manage_session=False)

    from .auth import bp as auth_bp, install_guard, login_manager
    from . import ratelimit, realtime
    realtime.register_handlers()
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Connectez-vous pour accéder à cette page."
    login_manager.login_message_category = "info"

    if services is None:
        services = _build_services(app, logger)
    app.extensions["shoplog"] = services
    install_guard(app)       # 1. authentication (US-09)
    ratelimit.install(app)   # 2. 100 requests / min / user

    from .routes.main import bp as main_bp
    from .routes.upload import bp as upload_bp
    from .routes.search import bp as search_bp
    from .routes.api import bp as api_bp
    from .routes.alerts import bp as alerts_bp
    app.register_blueprint(auth_bp)
    app.register_blueprint(alerts_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(upload_bp)
    app.register_blueprint(search_bp)
    app.register_blueprint(api_bp)

    _register_template_helpers(app)
    _register_error_handlers(app)
    _document_api_security(app)
    logger.info("webapp started", extra={"context": {"es": app.config["ES_HOST"],
                                                      "upload_dir": app.config["UPLOAD_DIR"]}})
    return app


def _build_services(app: Flask, logger) -> dict:
    from .services.ingestion import FileStore, IngestionService
    from .services.kpi import KpiService
    from .services.search import SearchHistory, SearchService

    upload_dir = app.config["UPLOAD_DIR"]

    def health() -> dict:
        status = check_backends()
        status["upload_dir"] = _check_upload_dir(upload_dir)
        return status

    services: dict = {"health": health}
    if not app.config["CONNECT_BACKENDS"]:
        return services
    init_backends(app, logger)
    store = FileStore(backends.db["files"])
    try:
        store.ensure_indexes()
    except Exception as exc:  # noqa: BLE001
        logger.error("cannot create Mongo indexes", extra={"context": {"error": str(exc)}})
    ingestion = IngestionService(
        store, backends.es, app.config["UPLOAD_DIR"],
        max_bytes=app.config["MAX_UPLOAD_MB"] * 1024 * 1024,
        es_prefix=app.config["ES_INDEX_PREFIX"], errors_index=app.config["ES_ERRORS_INDEX"],
        timeout=app.config["INGEST_TIMEOUT_SECONDS"], poll_interval=app.config["INGEST_POLL_SECONDS"],
        stable_polls=app.config["INGEST_STABLE_POLLS"], spawn=socketio.start_background_task,
    )
    try:
        resumed = ingestion.resume_pending()
        if resumed:
            logger.info("resumed ingestion trackers", extra={"context": {"count": resumed}})
    except Exception as exc:  # noqa: BLE001
        logger.error("cannot resume trackers", extra={"context": {"error": str(exc)}})
    history = SearchHistory(backends.db["searches"])
    try:
        history.ensure_indexes()
    except Exception as exc:  # noqa: BLE001
        logger.error("cannot create Mongo indexes", extra={"context": {"error": str(exc)}})
    search = SearchService(backends.es, f"{app.config['ES_INDEX_PREFIX']}-*", history=history,
                           cache=backends.redis, cache_ttl=app.config["SEARCH_CACHE_TTL"])
    kpi = KpiService(backends.es, f"{app.config['ES_INDEX_PREFIX']}-*")
    from .services.storage import StorageService
    storage = StorageService(backends.es, backends.db, f"{app.config['ES_INDEX_PREFIX']}-*",
                             errors_index=app.config["ES_ERRORS_INDEX"])

    # users (bcrypt) + server-side sessions in Redis
    from flask_session import Session
    from .auth import UserStore
    users = UserStore(backends.db["users"])
    try:
        created = users.seed_demo(app.config["DEMO_ADMIN_PASSWORD"], app.config["DEMO_USER_PASSWORD"])
        if created:
            logger.info("demo accounts created", extra={"context": {"users": created}})
    except Exception as exc:  # noqa: BLE001
        logger.error("cannot seed users", extra={"context": {"error": str(exc)}})
    app.config.update(SESSION_TYPE="redis", SESSION_REDIS=backends.redis_raw, SESSION_KEY_PREFIX="session:")
    Session(app)

    # alerting (module G): rules + alerts, shared with the alert-worker container
    from alert_worker.store import AlertStore, RuleStore
    rules, alerts = RuleStore(backends.db["alert_rules"]), AlertStore(backends.db["alerts"])
    try:
        rules.ensure_indexes()
        alerts.ensure_indexes()
        rules.seed_defaults(app.config["ALERT_DEFAULT_COOLDOWN_MIN"])
    except Exception as exc:  # noqa: BLE001 - duplicate seed race with the worker is harmless
        logger.warning("alert rules init", extra={"context": {"error": str(exc)}})

    from .realtime import start_alert_relay
    start_alert_relay(app.config["REDIS_URL"], app.config["ALERTS_REDIS_CHANNEL"])

    services.update(files=store, ingestion=ingestion, search=search, kpi=kpi, storage=storage, users=users,
                    rules=rules, alerts=alerts, redis=backends.redis, es=backends.es)
    return services


def _check_upload_dir(path: str):
    """True when the shared uploads folder is writable, else an error message."""
    import os
    staging = os.path.join(path, ".staging")
    try:
        os.makedirs(staging, exist_ok=True)
        probe = os.path.join(staging, ".healthcheck")
        with open(probe, "w") as fh:
            fh.write("ok")
        os.remove(probe)
        return True
    except OSError as exc:
        return f"{path} not writable: {exc.strerror}"


def _wants_json() -> bool:
    if request.path.startswith("/api/"):
        return True
    if request.path.startswith("/upload") and request.method != "GET":
        return True
    return request.accept_mimetypes.best == "application/json"


def _register_error_handlers(app: Flask) -> None:
    @app.errorhandler(404)
    def not_found(_e):
        if _wants_json():
            return jsonify(error="Ressource introuvable"), 404
        return render_template("404.html"), 404

    @app.errorhandler(413)
    def too_large(_e):
        msg = f"Fichier trop volumineux (maximum {app.config['MAX_UPLOAD_MB']} Mo)"
        if _wants_json():
            return jsonify(error=msg), 413
        return render_template("error.html", code=413, message=msg), 413

    @app.errorhandler(403)
    def forbidden(_e):
        msg = "Accès réservé aux administrateurs"
        if _wants_json():
            return jsonify(error=msg), 403
        return render_template("error.html", code=403, message=msg), 403

    @app.errorhandler(500)
    def server_error(_e):
        if _wants_json():
            return jsonify(error="Erreur interne"), 500
        return render_template("error.html", code=500, message="Erreur interne du serveur"), 500


def _register_template_helpers(app: Flask) -> None:
    @app.template_filter("filesize")
    def filesize(n):
        n = float(n or 0)
        for unit in ("o", "Ko", "Mo", "Go"):
            if n < 1024 or unit == "Go":
                return f"{n:.0f} {unit}" if unit == "o" else f"{n:.1f} {unit}".replace(".", ",")
            n /= 1024

    @app.template_filter("num")
    def num(n):
        """12345 -> "12 345" (French thousands separator); None -> "—"."""
        return "—" if n is None else f"{n:,}".replace(",", "\u202f")

    @app.template_filter("dt")
    def dt(value):
        if not value:
            return ""
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        return str(value)

    @app.context_processor
    def inject_globals():
        from flask_login import current_user
        open_alerts = None
        alerts = app.extensions["shoplog"].get("alerts")
        if alerts is not None and (current_user.is_authenticated or app.config.get("LOGIN_DISABLED")):
            try:
                open_alerts = alerts.open_count()
            except Exception:  # noqa: BLE001
                open_alerts = None
        return {"kibana_url": app.config["KIBANA_PUBLIC_URL"], "max_upload_mb": app.config["MAX_UPLOAD_MB"],
                "open_alerts": open_alerts}


def _document_api_security(app) -> None:
    """Swagger: API calls need a session cookie or HTTP Basic credentials ("Authorize" button)."""
    @app.spec_processor
    def add_security(spec):
        spec.setdefault("components", {}).setdefault("securitySchemes", {})["basicAuth"] = {
            "type": "http", "scheme": "basic", "description": "Compte ShopLog (ex. analyste / admin)"}
        spec["security"] = [{"basicAuth": []}]
        return spec
