from flask import Blueprint, current_app, jsonify, render_template, request

from ..services.kpi import fmt_pct

bp = Blueprint("main", __name__)


def _services():
    return current_app.extensions["shoplog"]


@bp.app_template_filter("pct")
def pct(kpi):
    return fmt_pct(kpi)


@bp.get("/")
def index():
    files = _services().get("files")
    kpi = _services().get("kpi")
    data, error = None, None
    try:
        data = kpi.home() if kpi else None
    except Exception:  # noqa: BLE001 - the page still renders without ES
        current_app.logger.exception("home KPIs failed")
        error = "Elasticsearch indisponible : indicateurs non chargés."
    file_count = sum(files.status_counts().values()) if files else 0
    return render_template("index.html", data=data, error=error, file_count=file_count,
                           recent=files.recent(5) if files else [])


def kibana_dashboards() -> list[dict]:
    """Dashboards shown as tabs on /kibana (ids of the saved objects imported by kibana-init)."""
    return [
        {"key": "overview", "label": "Vue d'ensemble", "icon": "bi-bar-chart",
         "id": current_app.config["KIBANA_DASHBOARD_ID"], "time": "now-24h", "refresh": 30000},
        {"key": "ml", "label": "ML temps réel (Kafka)", "icon": "bi-cpu",
         "id": current_app.config["KIBANA_ML_DASHBOARD_ID"], "time": "now-30m", "refresh": 10000},
    ]


@bp.get("/kibana")
def kibana_page():
    dashboards = kibana_dashboards()
    current = next((d for d in dashboards if d["key"] == request.args.get("d")), dashboards[0])
    return render_template("kibana.html", dashboards=dashboards, current=current,
                           dashboard_id=current["id"])


@bp.get("/storage")
def storage_page():
    """What Elasticsearch and MongoDB each store (one panel per backend)."""
    svc = _services().get("storage")
    data = svc.overview() if svc else {"es": {"error": "non configuré"}, "mongo": {"error": "non configuré"}}
    return render_template("storage.html", es=data["es"], mongo=data["mongo"])


@bp.get("/health")
def health():
    status = _services()["health"]()
    healthy = all(v is True for v in status.values())
    body = {"status": "ok" if healthy else "degraded",
            "backends": {k: ("up" if v is True else f"down: {v}") for k, v in status.items()}}
    return jsonify(body), (200 if healthy else 503)
