"""Search pages (US-04/05/07): form, results (DataTables server-side), export, history."""
from __future__ import annotations

from datetime import datetime, timezone

from flask import (Blueprint, Response, current_app, flash, jsonify, redirect, render_template, request,
                   stream_with_context, url_for)

from ..auth import current_username
from ..services.search import LEVELS, LOG_TYPES, MAX_WINDOW, PAGE_SIZE, RANGES, SCORE, CriteriaError, SearchCriteria

bp = Blueprint("search", __name__)

# DataTables column index -> sortable field (must match templates/results.html)
DT_COLUMNS = ["@timestamp", "level", "service", "message", None]


def _svc():
    return current_app.extensions["shoplog"].get("search")


def _facets():
    try:
        return _svc().facets()
    except Exception:  # noqa: BLE001 - the form still works without suggestions
        return {"level": LEVELS, "service": [], "log_type": LOG_TYPES}


def _form_values(args) -> dict:
    return {"q": args.get("q", ""), "level": args.getlist("level"), "service": args.getlist("service"),
            "log_type": args.getlist("log_type"), "start": args.get("start", ""), "end": args.get("end", ""),
            "range": args.get("range", "")}


@bp.get("/search")
def search_page():
    return render_template("search.html", facets=_facets(), form=_form_values(request.args), ranges=list(RANGES))


@bp.get("/results")
def results_page():
    try:
        criteria = SearchCriteria.from_mapping(request.args)
    except CriteriaError as exc:  # RG-18: error shown, no ES request
        flash(str(exc), "error")
        return render_template("search.html", facets=_facets(), form=_form_values(request.args),
                               ranges=list(RANGES)), 400
    args = criteria.to_query_args()
    base = {k: v for k, v in args.items() if k not in ("sort", "order")}
    sort_links = {"relevance": url_for("search.results_page", **base, sort=SCORE),
                  "date": url_for("search.results_page", **base, sort="@timestamp")}
    return render_template("results.html", criteria=criteria, args=args, sort_links=sort_links,
                           page_size=PAGE_SIZE, max_window=MAX_WINDOW)


@bp.get("/results/data")
def results_data():
    """DataTables server-side endpoint (filters come from the page URL, RG-19)."""
    args = request.args.to_dict(flat=False)
    col = request.args.get("order[0][column]", type=int)
    if col is not None and 0 <= col < len(DT_COLUMNS) and DT_COLUMNS[col]:
        args["sort"] = [DT_COLUMNS[col]]
        args["order"] = [request.args.get("order[0][dir]", "desc")]
    for k in ("draw", "offset", "limit", "record"):
        args.pop(k, None)
    flat = {k: (v if k in ("level", "service", "log_type") else v[0]) for k, v in args.items()}
    draw = request.args.get("draw", type=int, default=0)
    try:
        criteria = SearchCriteria.from_mapping(flat)
        # paging params are offset/limit: "start" is the search start date
        result = _svc().search(criteria, offset=request.args.get("offset", type=int, default=0),
                               size=request.args.get("limit", type=int, default=PAGE_SIZE), user=current_username())
    except CriteriaError as exc:
        return jsonify(draw=draw, error=str(exc), data=[], recordsTotal=0, recordsFiltered=0)
    except Exception:  # noqa: BLE001
        current_app.logger.exception("results query failed")
        return jsonify(draw=draw, error="Elasticsearch indisponible", data=[], recordsTotal=0, recordsFiltered=0)
    if request.args.get("record") == "1" and _svc().history is not None:
        try:
            _svc().history.record(criteria, result["total"], result["took_ms"], source="ui")
        except Exception:  # noqa: BLE001
            current_app.logger.warning("search history not recorded")
    shown = min(result["total"], MAX_WINDOW)
    return jsonify(draw=draw, recordsTotal=shown, recordsFiltered=shown, total=result["total"],
                   took_ms=result["took_ms"], cached=result.get("cached", False), sort=criteria.sort, order=criteria.order, data=result["hits"])


@bp.get("/results/export.csv")
def export_csv():
    """CSV of exactly the active filters and sort (RG-20)."""
    try:
        criteria = SearchCriteria.from_mapping(request.args)
    except CriteriaError as exc:
        return jsonify(error=str(exc)), 400
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    body = stream_with_context(_svc().export_csv(criteria))
    return Response(body, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="shoplog-export-{stamp}.csv"'})


@bp.get("/history")
def history_page():
    history = _svc().history if _svc() else None
    page = max(request.args.get("page", type=int, default=1), 1)
    items, total = history.list(page=page) if history else ([], 0)
    for item in items:
        try:
            item["args"] = SearchCriteria.from_mapping(item["criteria"]).to_query_args()
        except CriteriaError:
            item["args"] = {}
    pages = max((total + 19) // 20, 1)
    return render_template("history.html", items=items, total=total, page=page, pages=pages)


@bp.get("/history/<search_id>/rerun")
def rerun(search_id):
    item = _svc().history.get(search_id)
    if not item:
        flash("Recherche introuvable", "warning")
        return redirect(url_for("search.history_page"))
    return redirect(url_for("search.results_page", **SearchCriteria.from_mapping(item["criteria"]).to_query_args()))

