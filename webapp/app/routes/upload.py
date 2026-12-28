"""Upload (US-01/02/03) and Files page (US-08)."""
from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, abort, current_app, jsonify, render_template, request

from ..services.ingestion import UploadRejected, WorkflowError

bp = Blueprint("upload", __name__)

FILE_STATUSES = ["received", "validated", "processing", "done", "error"]


def _svc(name):
    svc = current_app.extensions["shoplog"].get(name)
    if svc is None:
        abort(503)
    return svc


def _public(doc: dict | None) -> dict | None:
    """JSON-friendly copy of a file document."""
    if doc is None:
        return None
    out = {("file_id" if k == "_id" else k): v for k, v in doc.items()}
    for k, val in list(out.items()):
        if isinstance(val, datetime):
            out[k] = val.isoformat()
        elif isinstance(val, dict):
            out[k] = {ik: (iv.isoformat() if isinstance(iv, datetime) else iv) for ik, iv in val.items()}
    return out


@bp.get("/upload")
def upload_page():
    return render_template("upload.html")


@bp.post("/upload")
def upload_file():
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify(error="Aucun fichier reçu", details="Champ multipart « file » attendu"), 400
    try:
        doc = _svc("ingestion").handle_upload(f)
    except UploadRejected as exc:
        return jsonify(error=exc.doc["error"], details=exc.doc.get("error_details"),
                       file=_public(exc.doc)), exc.http_status
    return jsonify(file=_public(doc)), 201


@bp.post("/upload/<file_id>/confirm")
def confirm_upload(file_id):
    payload = request.get_json(silent=True) or {}
    force = bool(payload.get("force")) or request.args.get("force") in ("1", "true")
    try:
        doc = _svc("ingestion").confirm(file_id, force=force)
    except WorkflowError as exc:
        return jsonify(error=exc.message, **{k: _public(v) if isinstance(v, dict) else v
                                             for k, v in exc.extra.items()}), exc.http_status
    return jsonify(file=_public(doc)), 202


@bp.delete("/upload/<file_id>")
def cancel_upload(file_id):
    try:
        _svc("ingestion").cancel(file_id)
    except WorkflowError as exc:
        return jsonify(error=exc.message), exc.http_status
    return "", 204


@bp.get("/upload/<file_id>/status")
def upload_status(file_id):
    doc = _svc("files").get(file_id)
    if not doc:
        return jsonify(error="Import introuvable"), 404
    doc.pop("preview", None)
    return jsonify(file=_public(doc))


@bp.get("/upload/recent")
def recent_uploads():
    return jsonify(files=[_public(d) for d in _svc("files").recent(10)])


def _parse_date(value: str | None, end_of_day: bool = False):
    if not value:
        return None
    try:
        d = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return d.replace(hour=23, minute=59, second=59) if end_of_day else d


@bp.get("/files")
def files_page():
    args = request.args
    status = args.get("status") if args.get("status") in FILE_STATUSES else None
    sort = args.get("sort", "uploaded_at")
    order = "asc" if args.get("order") == "asc" else "desc"
    try:
        page = max(int(args.get("page", 1)), 1)
    except ValueError:
        page = 1
    per_page = 20
    date_from = _parse_date(args.get("from"))
    date_to = _parse_date(args.get("to"), end_of_day=True)
    items, total = _svc("files").search(status=status, date_from=date_from, date_to=date_to,
                                        sort=sort, order=order, page=page, per_page=per_page)
    pages = max((total + per_page - 1) // per_page, 1)
    filter_args = {k: val for k, val in (("status", status), ("from", args.get("from")),
                                         ("to", args.get("to"))) if val}
    return render_template("files.html", files=items, total=total, page=page, pages=pages,
                           status=status, sort=sort, order=order, statuses=FILE_STATUSES, filter_args=filter_args,
                           date_from=args.get("from", ""), date_to=args.get("to", ""))
