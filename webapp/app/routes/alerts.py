"""Alerts dashboard (US-11/12) and rule administration (US-10, admin only, RG-17)."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from flask import (Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for)

from alert_worker import rules as R
from alert_worker.store import SNOOZE_CHOICES, aware

from ..auth import admin_required, current_username

bp = Blueprint("alerts", __name__)


def _svc(name):
    svc = current_app.extensions["shoplog"].get(name)
    if svc is None:
        abort(503)
    return svc


def _back(alert_id=None):
    if request.accept_mimetypes.best == "application/json":
        return None
    target = request.form.get("next") or (url_for("alerts.detail", alert_id=alert_id) if alert_id else url_for("alerts.dashboard"))
    return redirect(target if target.startswith("/") and not target.startswith("//") else url_for("alerts.dashboard"))


def _result(ok: bool, message_ok: str, message_ko: str, alert_id=None):
    if request.accept_mimetypes.best == "application/json":
        return jsonify(ok=ok, message=message_ok if ok else message_ko), (200 if ok else 409)
    flash(message_ok if ok else message_ko, "success" if ok else "warning")
    return _back(alert_id)


# -- alerts --------------------------------------------------------------------------------------
@bp.get("/alerts")
def dashboard():
    store = _svc("alerts")
    page = max(request.args.get("page", type=int, default=1), 1)
    history, total = store.history(page=page)
    return render_template("alerts.html", active=store.active(), history=history, total=total, page=page,
                           pages=max((total + 19) // 20, 1), stats=store.stats(), now=datetime.now(timezone.utc),
                           snooze_choices=list(SNOOZE_CHOICES))


@bp.get("/alerts/summary")
def summary():
    """Bell menu: number of open alerts + the 5 most severe / recent active ones."""
    store = _svc("alerts")
    latest = [{"id": str(a["_id"]), "rule_name": a["rule_name"], "severity": a["severity"], "status": a["status"],
               "escalation_level": a.get("escalation_level", 1),
               "created_at": aware(a["created_at"]).isoformat() if a.get("created_at") else None}
              for a in store.active()[:5]]
    return jsonify(open=store.open_count(), latest=latest)


@bp.get("/alerts/<alert_id>")
def detail(alert_id):
    alert = _svc("alerts").get(alert_id)
    if not alert:
        abort(404)
    return render_template("alert_detail.html", alert=alert, now=datetime.now(timezone.utc),
                           snooze_choices=list(SNOOZE_CHOICES))


@bp.post("/alerts/<alert_id>/ack")
def acknowledge(alert_id):
    ok = _svc("alerts").acknowledge(alert_id, current_username())
    return _result(ok, "Alerte acquittée", "Alerte déjà acquittée ou résolue", alert_id)


@bp.post("/alerts/<alert_id>/resolve")
def resolve(alert_id):
    ok = _svc("alerts").resolve(alert_id, current_username())
    return _result(ok, "Alerte résolue", "Alerte déjà résolue", alert_id)


@bp.post("/alerts/<alert_id>/snooze")
def snooze(alert_id):
    duration = request.form.get("duration") or (request.get_json(silent=True) or {}).get("duration")
    ok = _svc("alerts").snooze(alert_id, duration, current_username())
    return _result(ok, f"Notifications suspendues ({duration})", "Snooze impossible", alert_id)


@bp.post("/alerts/<alert_id>/comment")
def comment(alert_id):
    ok = _svc("alerts").comment(alert_id, current_username(), request.form.get("text", ""))
    return _result(ok, "Commentaire ajouté", "Commentaire vide", alert_id)


# -- rules (admin) ---------------------------------------------------------------------------------
JSON_FIELDS = ("query", "numerator", "search_args")


def _rule_from_form(form) -> dict:
    data = {k: form.get(k, "") for k in ("name", "description", "type", "metric", "field", "pattern", "group_by",
                                         "window", "threshold", "min_count", "severity", "cooldown_min")}
    data["channels"] = form.getlist("channels")
    data["active"] = form.get("active") == "on"
    for name in JSON_FIELDS:
        text = (form.get(name) or "").strip()
        if not text:
            data[name] = None if name != "search_args" else {}
            continue
        try:
            data[name] = json.loads(text)
        except json.JSONDecodeError as exc:
            raise R.RuleError(f"JSON invalide dans « {name} » : {exc.msg} (ligne {exc.lineno})") from exc
    return R.normalize(data, current_app.config["ALERT_DEFAULT_COOLDOWN_MIN"])


def _form_values(rule: dict | None) -> dict:
    rule = rule or {"type": "threshold", "metric": "count", "window": "5m", "severity": "medium", "threshold": 0,
                    "cooldown_min": current_app.config["ALERT_DEFAULT_COOLDOWN_MIN"], "active": True,
                    "channels": list(R.CHANNELS), "query": {"match_all": {}}}
    values = dict(rule)
    for name in JSON_FIELDS:
        v = rule.get(name)
        values[name] = json.dumps(v, ensure_ascii=False, indent=2) if v else ""
    return values


@bp.get("/admin/rules")
@admin_required
def rules_list():
    return render_template("rules.html", rules=_svc("rules").all())


@bp.route("/admin/rules/new", methods=["GET", "POST"])
@admin_required
def rule_new():
    if request.method == "POST":
        try:
            rule = _rule_from_form(request.form)
            _svc("rules").create(rule, current_username())
        except R.RuleError as exc:
            flash(str(exc), "error")
            return render_template("rule_form.html", rule=dict(request.form), is_new=True, R=R,
                                   selected=request.form.getlist("channels")), 400
        except Exception as exc:  # noqa: BLE001 - e.g. duplicate name
            flash(f"Enregistrement impossible : {exc}", "error")
            return render_template("rule_form.html", rule=dict(request.form), is_new=True, R=R,
                                   selected=request.form.getlist("channels")), 400
        flash(f"Règle « {rule['name']} » créée", "success")
        return redirect(url_for("alerts.rules_list"))
    values = _form_values(None)
    return render_template("rule_form.html", rule=values, is_new=True, R=R, selected=values["channels"])


@bp.route("/admin/rules/<rule_id>/edit", methods=["GET", "POST"])
@admin_required
def rule_edit(rule_id):
    existing = _svc("rules").get(rule_id)
    if not existing:
        abort(404)
    if request.method == "POST":
        try:
            rule = _rule_from_form(request.form)
            _svc("rules").update(rule_id, rule, current_username())
        except R.RuleError as exc:
            flash(str(exc), "error")
            return render_template("rule_form.html", rule=dict(request.form, _id=rule_id), is_new=False, R=R,
                                   selected=request.form.getlist("channels")), 400
        flash(f"Règle « {rule['name']} » enregistrée", "success")
        return redirect(url_for("alerts.rules_list"))
    values = _form_values(existing)
    return render_template("rule_form.html", rule=values, is_new=False, R=R, selected=values.get("channels", []))


@bp.post("/admin/rules/<rule_id>/toggle")
@admin_required
def rule_toggle(rule_id):
    rule = _svc("rules").get(rule_id) or abort(404)
    _svc("rules").set_active(rule_id, not rule.get("active", True), current_username())
    flash(f"Règle « {rule['name']} » {'désactivée' if rule.get('active', True) else 'activée'}", "success")
    return redirect(url_for("alerts.rules_list"))


@bp.post("/admin/rules/<rule_id>/delete")
@admin_required
def rule_delete(rule_id):
    rule = _svc("rules").get(rule_id) or abort(404)
    _svc("rules").delete(rule_id)
    flash(f"Règle « {rule['name']} » supprimée", "success")
    return redirect(url_for("alerts.rules_list"))


@bp.post("/admin/rules/<rule_id>/test")
@admin_required
def rule_test(rule_id):
    """Replay the rule over the last 24 h (number of simulated alerts)."""
    raw = _svc("rules").get(rule_id) or abort(404)
    try:
        rule = R.normalize(raw)
        out = R.simulate(_svc("es"), rule, hours=24, index=current_app.config["ES_INDEX_PREFIX"] + "-*")
    except R.RuleError as exc:
        return jsonify(error=str(exc)), 400
    except Exception as exc:  # noqa: BLE001
        current_app.logger.exception("rule test failed")
        return jsonify(error=f"Elasticsearch : {exc}"), 503
    return jsonify(out)


@bp.app_template_filter("ago")
def ago(value, now=None):
    if not value:
        return ""
    delta = (now or datetime.now(timezone.utc)) - aware(value)
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "à l'instant"
    if minutes < 60:
        return f"il y a {minutes} min"
    if minutes < 1440:
        return f"il y a {minutes // 60} h {minutes % 60:02d}"
    return f"il y a {minutes // 1440} j"
