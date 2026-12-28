"""Authentication (US-09): Flask-Login, users in Mongo (bcrypt), roles user / admin (RG-17)."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from functools import wraps
from urllib.parse import urlparse

import bcrypt
from flask import (Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for)
from flask_login import LoginManager, UserMixin, current_user, login_required, login_user, logout_user

log = logging.getLogger("shoplog.auth")
login_manager = LoginManager()
bp = Blueprint("auth", __name__)

ROLES = ("user", "admin")
PUBLIC_ENDPOINTS = {"auth.login", "main.health", "static"}
PUBLIC_PATHS = ("/api/docs", "/api/openapi.json")


class User(UserMixin):
    def __init__(self, username: str, role: str = "user"):
        self.id = username
        self.username = username
        self.role = role

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class UserStore:
    def __init__(self, collection):
        self.col = collection

    @staticmethod
    def hash_password(password: str) -> str:
        return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()

    def get(self, username: str) -> User | None:
        doc = self.col.find_one({"_id": username})
        return User(doc["_id"], doc.get("role", "user")) if doc else None

    def verify(self, username: str, password: str) -> User | None:
        doc = self.col.find_one({"_id": (username or "").strip()})
        if not doc or not password:
            return None
        if not bcrypt.checkpw(password.encode(), doc["password_hash"].encode()):
            return None
        return User(doc["_id"], doc.get("role", "user"))

    def create(self, username: str, password: str, role: str = "user") -> None:
        if role not in ROLES:
            raise ValueError(f"unknown role {role}")
        self.col.update_one({"_id": username}, {"$setOnInsert": {
            "password_hash": self.hash_password(password), "role": role,
            "created_at": datetime.now(timezone.utc)}}, upsert=True)

    def seed_demo(self, admin_password: str | None, user_password: str | None) -> list[str]:
        """Create the demo accounts if their password is configured (.env)."""
        created = []
        for name, pwd, role in (("admin", admin_password, "admin"), ("analyste", user_password, "user")):
            if pwd and not self.col.find_one({"_id": name}):
                self.create(name, pwd, role)
                created.append(name)
        return created


def _users() -> UserStore | None:
    return current_app.extensions["shoplog"].get("users")


@login_manager.user_loader
def load_user(username):
    store = _users()
    return store.get(username) if store else None


@login_manager.request_loader
def load_user_from_basic_auth(req):
    """API clients (curl, Swagger "Authorize") may use HTTP Basic instead of the session cookie."""
    auth = req.authorization
    store = _users()
    if auth and auth.type == "basic" and store:
        return store.verify(auth.username, auth.password)
    return None


def _wants_json() -> bool:
    return request.path.startswith("/api/") or request.accept_mimetypes.best == "application/json" \
        or request.headers.get("X-Requested-With") == "fetch"


def install_guard(app) -> None:
    """Every page / API call requires a logged-in user, except the login page, /health and the API docs."""
    @app.before_request
    def _require_login():
        if app.config.get("LOGIN_DISABLED"):
            return None
        if request.endpoint in PUBLIC_ENDPOINTS or request.path.startswith(PUBLIC_PATHS):
            return None
        if current_user.is_authenticated:
            return None
        if _wants_json() or request.method != "GET":
            return jsonify(message="Authentification requise"), 401
        return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))


def admin_required(view):
    """403 for authenticated non-admin users (T-08)."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_app.config.get("LOGIN_DISABLED"):
            return view(*args, **kwargs)
        if not current_user.is_authenticated:
            return current_app.login_manager.unauthorized()
        if not getattr(current_user, "is_admin", False):
            log.warning("admin page refused", extra={"context": {"user": current_user.get_id(), "path": request.path}})
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def current_username() -> str:
    if current_user and current_user.is_authenticated:
        return current_user.get_id()
    return "anonymous"


def _safe_next(target: str | None) -> str:
    if target and not urlparse(target).netloc and target.startswith("/") and not target.startswith("//"):
        return target
    return url_for("main.index")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        store = _users()
        user = store.verify(request.form.get("username", ""), request.form.get("password", "")) if store else None
        if user:
            login_user(user)
            log.info("login", extra={"context": {"user": user.id, "role": user.role}})
            return redirect(_safe_next(request.form.get("next")))
        log.warning("login failed", extra={"context": {"user": request.form.get("username", "")[:50]}})
        flash("Identifiant ou mot de passe incorrect", "error")
        return render_template("login.html", next=request.form.get("next", "")), 401
    return render_template("login.html", next=request.args.get("next", ""))


@bp.post("/logout")
@login_required
def logout():
    logout_user()
    flash("Vous êtes déconnecté.", "info")
    return redirect(url_for("auth.login"))
