"""REST API v1, documented with APIFlask (OpenAPI 3 + Swagger UI at /api/docs)."""
from __future__ import annotations

from apiflask import APIBlueprint, Schema, abort
from apiflask.fields import Boolean, DateTime, Dict, Float, Integer, List, Nested, String
from apiflask.validators import Length, OneOf, Range
from flask import current_app

from ..auth import current_username
from ..services.search import LEVELS, LOG_TYPES, RANGES, SORT_FIELDS, CriteriaError, SearchCriteria

bp = APIBlueprint("api", __name__, url_prefix="/api/v1")


# -- schemas ---------------------------------------------------------------------------
class LogsQuery(Schema):
    q = String(load_default="", validate=Length(max=500), metadata={"description": "Texte libre (multi_match sur message, service, endpoint, ids…)"})
    level = List(String(validate=OneOf(LEVELS)), load_default=list, metadata={"description": "Répétable : ?level=ERROR&level=CRITICAL"})
    service = List(String(), load_default=list, metadata={"description": "Répétable, ex. payment-service"})
    log_type = List(String(validate=OneOf(LOG_TYPES)), load_default=list)
    start = DateTime(load_default=None, metadata={"description": "ISO 8601 (UTC si pas de fuseau)"})
    end = DateTime(load_default=None, metadata={"description": "ISO 8601 ; doit être ≥ start"})
    range = String(load_default="", validate=OneOf([""] + list(RANGES)), metadata={"description": "Période relative, prioritaire sur start/end"})
    sort = String(load_default="@timestamp", validate=OneOf(list(SORT_FIELDS)),
                  metadata={"description": "_score = pertinence (exact, puis même racine, puis fautes de frappe)"})
    order = String(load_default="desc", validate=OneOf(["asc", "desc"]))
    page = Integer(load_default=1, validate=Range(min=1))
    size = Integer(load_default=50, validate=Range(min=1, max=500))


class LogsPage(Schema):
    total = Integer(metadata={"description": "Nombre exact de résultats"})
    page = Integer()
    pages = Integer()
    size = Integer()
    took_ms = Integer(allow_none=True)
    cached = Boolean(metadata={"description": "Servi depuis le cache Redis (60 s, propre à l'utilisateur)"})
    criteria = Dict()
    hits = List(Dict(), metadata={"description": "Documents (_source + _id + _index)"})


class LogDetail(Schema):
    log = Dict()


class FilesQuery(Schema):
    status = String(load_default=None, validate=OneOf(["received", "validated", "processing", "done", "error"]))
    page = Integer(load_default=1, validate=Range(min=1))
    per_page = Integer(load_default=20, validate=Range(min=1, max=200))


class FileOut(Schema):
    file_id = String(attribute="_id")
    original_name = String()
    ext = String(allow_none=True)
    size_bytes = Integer()
    sha256 = String(allow_none=True)
    status = String()
    uploaded_at = DateTime()
    done_at = DateTime(allow_none=True)
    total_rows = Integer()
    indexed_count = Integer()
    rejected_count = Integer()
    error = String(allow_none=True)


class FilesPage(Schema):
    total = Integer()
    page = Integer()
    pages = Integer()
    files = List(Nested(FileOut))


class Stats(Schema):
    total_logs = Integer()
    logs_today = Integer()
    by_level = Dict(keys=String(), values=Integer())
    by_service = Dict(keys=String(), values=Integer())
    by_log_type = Dict(keys=String(), values=Integer())
    files = Dict(keys=String(), values=Integer(), metadata={"description": "Imports par statut"})


class KpiQuery(Schema):
    range = String(load_default="", validate=OneOf([""] + list(RANGES)))
    start = DateTime(load_default=None)
    end = DateTime(load_default=None)
    file_id = String(load_default=None, metadata={"description": "Limiter aux logs d'un import"})


class Rate(Schema):
    value = Float(allow_none=True, metadata={"description": "Pourcentage, null = N/A (pas de dénominateur, RG-12)"})
    numerator = Integer()
    denominator = Integer()


class Kpi(Schema):
    period = Dict()
    total_logs = Integer()
    conversion_rate = Nested(Rate, metadata={"description": "Commandes success distinctes / sessions uniques (RG-07, RG-08)"})
    cart_abandonment_rate = Nested(Rate, metadata={"description": "Sessions add_to_cart sans checkout sous 30 min (RG-10)"})
    payment_error_rate = Nested(Rate, metadata={"description": "failed / (success + failed), remboursements exclus (RG-09)"})
    avg_order_time_ms = Dict()
    errors_by_service = Dict(keys=String(), values=Integer())
    errors_total = Integer()


# -- helpers ---------------------------------------------------------------------------
def _svc(name):
    svc = current_app.extensions["shoplog"].get(name)
    if svc is None:
        abort(503, "Service indisponible")
    return svc


def _run_search(query_data: dict, record: bool) -> dict:
    try:
        criteria = SearchCriteria.from_mapping(query_data)
    except CriteriaError as exc:  # RG-18: refused before any ES request
        abort(400, str(exc))
    search = _svc("search")
    try:
        result = search.search(criteria, page=query_data["page"], size=query_data["size"], user=current_username())
    except CriteriaError as exc:
        abort(400, str(exc))
    except Exception as exc:  # noqa: BLE001 - ES unreachable / query error
        current_app.logger.error("search failed", extra={"context": {"error": str(exc)}})
        abort(503, "Elasticsearch indisponible")
    if record and search.history is not None:
        try:
            search.history.record(criteria, result["total"], result["took_ms"], source="api")
        except Exception:  # noqa: BLE001 - history must not break the search
            current_app.logger.warning("search history not recorded")
    result["criteria"] = criteria.to_dict()
    return result


# -- routes ----------------------------------------------------------------------------
@bp.get("/logs")
@bp.input(LogsQuery, location="query")
@bp.output(LogsPage)
@bp.doc(tags=["Logs"], summary="Lister les logs filtrés",
        description="Filtres niveau / service / type / période, tri et pagination (50 par page par défaut).")
def list_logs(query_data):
    return _run_search(query_data, record=False)


@bp.get("/search")
@bp.input(LogsQuery, location="query")
@bp.output(LogsPage)
@bp.doc(tags=["Logs"], summary="Rechercher (texte libre + filtres)",
        description="Comme /logs, mais la recherche est enregistrée dans l'historique (collection Mongo `searches`).")
def search_logs(query_data):
    return _run_search(query_data, record=True)


@bp.get("/logs/<string:log_id>")
@bp.output(LogDetail)
@bp.doc(tags=["Logs"], summary="Détail d'un log", responses={404: "Log introuvable"})
def get_log(log_id):
    try:
        doc = _svc("search").get(log_id)
    except Exception:  # noqa: BLE001
        abort(503, "Elasticsearch indisponible")
    if not doc:
        abort(404, "Log introuvable")
    return {"log": doc}


@bp.get("/files")
@bp.input(FilesQuery, location="query")
@bp.output(FilesPage)
@bp.doc(tags=["Fichiers"], summary="Lister les imports")
def list_files(query_data):
    per_page = query_data["per_page"]
    items, total = _svc("files").search(status=query_data["status"], page=query_data["page"], per_page=per_page)
    return {"total": total, "page": query_data["page"], "pages": max((total + per_page - 1) // per_page, 1),
            "files": items}


@bp.get("/stats")
@bp.output(Stats)
@bp.doc(tags=["Statistiques"], summary="Statistiques globales")
def stats():
    try:
        out = _svc("search").stats()
    except Exception:  # noqa: BLE001
        abort(503, "Elasticsearch indisponible")
    out["files"] = _svc("files").status_counts()
    return out


@bp.get("/kpi")
@bp.input(KpiQuery, location="query")
@bp.output(Kpi)
@bp.doc(tags=["Statistiques"], summary="Indicateurs métier",
        description="Taux de conversion, d'abandon de panier, d'erreur de paiement, temps moyen des commandes, "
                    "erreurs par service. Sans période ni file_id : tout l'historique.")
def kpi(query_data):
    try:
        criteria = SearchCriteria.from_mapping({k: query_data.get(k) for k in ("range", "start", "end")})
    except CriteriaError as exc:
        abort(400, str(exc))
    start, end = criteria.time_bounds()
    try:
        return _svc("kpi").compute(start=start, end=end, file_id=query_data.get("file_id"))
    except Exception:  # noqa: BLE001
        abort(503, "Elasticsearch indisponible")
