"""Upload workflow: staging, validation, duplicate detection, hand-off to
Logstash and verification of the indexed counts in Elasticsearch.

Status lifecycle stored in MongoDB `files` (US-01/02/03, RG-05):
    received -> validated -> processing -> done
                    \\-> error          \\-> error (timeout)
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import validation as v

log = logging.getLogger("shoplog.ingestion")

ASCENDING, DESCENDING = 1, -1  # pymongo sort constants (kept local: no pymongo import needed)

ACTIVE_STATUSES = ("processing", "done")  # used for duplicate detection (RG-06)
SORTABLE = {"uploaded_at", "original_name", "size_bytes", "status", "indexed_count", "rejected_count"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UploadRejected(Exception):
    def __init__(self, doc: dict, http_status: int = 400):
        super().__init__(doc.get("error"))
        self.doc = doc
        self.http_status = http_status


class WorkflowError(Exception):
    def __init__(self, message: str, http_status: int = 400, **extra):
        super().__init__(message)
        self.message = message
        self.http_status = http_status
        self.extra = extra


class FileStore:
    """Thin repository over the Mongo `files` collection."""

    def __init__(self, collection):
        self.col = collection

    def ensure_indexes(self) -> None:
        self.col.create_index([("sha256", ASCENDING)])
        self.col.create_index([("uploaded_at", DESCENDING)])
        self.col.create_index([("status", ASCENDING)])

    def insert(self, doc: dict) -> None:
        self.col.insert_one(doc)

    def get(self, file_id: str) -> dict | None:
        return self.col.find_one({"_id": file_id})

    def update(self, file_id: str, **fields) -> None:
        fields["updated_at"] = utcnow()
        self.col.update_one({"_id": file_id}, {"$set": fields})

    def delete(self, file_id: str) -> None:
        self.col.delete_one({"_id": file_id})

    def find_duplicate(self, sha256: str, exclude_id: str) -> dict | None:
        return self.col.find_one(
            {"sha256": sha256, "status": {"$in": list(ACTIVE_STATUSES)}, "_id": {"$ne": exclude_id}},
            sort=[("uploaded_at", DESCENDING)],
        )

    def recent(self, limit: int = 10) -> list[dict]:
        return list(self.col.find({}, {"preview": 0}).sort("uploaded_at", DESCENDING).limit(limit))

    def by_status(self, status: str) -> list[dict]:
        return list(self.col.find({"status": status}, {"_id": 1}))

    def status_counts(self) -> dict:
        return {row["_id"]: row["n"] for row in self.col.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}

    def search(self, status: str | None = None, date_from: datetime | None = None,
               date_to: datetime | None = None, sort: str = "uploaded_at", order: str = "desc",
               page: int = 1, per_page: int = 20) -> tuple[list[dict], int]:
        query: dict = {}
        if status:
            query["status"] = status
        if date_from or date_to:
            query["uploaded_at"] = {}
            if date_from:
                query["uploaded_at"]["$gte"] = date_from
            if date_to:
                query["uploaded_at"]["$lte"] = date_to
        sort = sort if sort in SORTABLE else "uploaded_at"
        direction = ASCENDING if order == "asc" else DESCENDING
        total = self.col.count_documents(query)
        cursor = (self.col.find(query, {"preview": 0}).sort(sort, direction)
                  .skip(max(page - 1, 0) * per_page).limit(per_page))
        return list(cursor), total


class IngestionService:
    def __init__(self, store: FileStore, es, upload_dir: str, max_bytes: int,
                 es_prefix: str = "logs-ecommerce", errors_index: str = "logs-errors",
                 timeout: float = 180, poll_interval: float = 1.0, stable_polls: int = 2,
                 spawn: Callable | None = None, sleep: Callable = time.sleep,
                 monotonic: Callable = time.monotonic):
        self.store = store
        self.es = es
        self.upload_dir = Path(upload_dir)
        self.staging_dir = self.upload_dir / ".staging"
        self.max_bytes = max_bytes
        self.es_pattern = f"{es_prefix}-*"
        self.errors_index = errors_index
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.stable_polls = stable_polls
        self.spawn = spawn or (lambda fn, *a: fn(*a))
        self.sleep = sleep
        self.monotonic = monotonic

    # -- step 1: receive + validate ---------------------------------------------
    def _raw_path(self, file_id: str) -> Path:
        return self.staging_dir / f"{file_id}.raw"

    def handle_upload(self, file_storage) -> dict:
        """Save to staging, validate, detect duplicates. Returns the file document."""
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        file_id = uuid.uuid4().hex[:12]
        name = os.path.basename(file_storage.filename or "")
        now = utcnow()
        doc = {
            "_id": file_id, "original_name": name, "ext": None, "size_bytes": 0, "sha256": None,
            "status": "received", "uploaded_at": now, "updated_at": now,
            "total_rows": 0, "expected_valid": 0, "expected_invalid": 0,
            "indexed_count": 0, "rejected_count": 0, "error": None, "error_details": None,
        }
        raw = self._raw_path(file_id)
        try:
            doc["ext"] = v.check_extension(name)
            file_storage.save(raw)
            doc["size_bytes"] = raw.stat().st_size
            v.check_size(doc["size_bytes"], self.max_bytes)
            doc["sha256"] = v.sha256_file(raw)
            self.store.insert(dict(doc))
            report = v.analyze(raw, doc["ext"])
        except v.ValidationError as exc:
            doc.update(status="error", error=exc.message, error_details=exc.details)
            if self.store.get(file_id):
                self.store.update(file_id, status="error", error=exc.message, error_details=exc.details)
            else:
                self.store.insert(dict(doc))
            raw.unlink(missing_ok=True)
            log.warning("upload refused", extra={"context": {"file_id": file_id, "name": name, "error": exc.message}})
            raise UploadRejected(doc) from exc

        doc.update(
            status="validated", total_rows=report.total_rows, expected_valid=report.valid_rows,
            expected_invalid=report.invalid_rows, columns=report.columns,
            invalid_samples=report.invalid_samples, preview=report.preview,
        )
        self.store.update(file_id, **{k: doc[k] for k in (
            "status", "total_rows", "expected_valid", "expected_invalid", "columns", "invalid_samples", "preview")})
        dup = self.store.find_duplicate(doc["sha256"], exclude_id=file_id)
        doc["duplicate_of"] = _dup_info(dup)
        log.info("upload validated", extra={"context": {
            "file_id": file_id, "name": name, "rows": report.total_rows, "invalid": report.invalid_rows,
            "duplicate_of": dup["_id"] if dup else None}})
        return doc

    # -- step 2: confirm -> Logstash ----------------------------------------------
    def confirm(self, file_id: str, force: bool = False) -> dict:
        doc = self.store.get(file_id)
        if not doc:
            raise WorkflowError("Import introuvable", 404)
        if doc["status"] != "validated":
            raise WorkflowError(f"Import déjà au statut « {doc['status']} »", 409)
        dup = self.store.find_duplicate(doc["sha256"], exclude_id=file_id)
        if dup and not force:  # RG-06: re-import only on explicit confirmation
            raise WorkflowError("Fichier déjà importé (même empreinte SHA-256)", 409, duplicate_of=_dup_info(dup))
        raw = self._raw_path(file_id)
        if not raw.exists():
            self.store.update(file_id, status="error", error="Fichier temporaire introuvable")
            raise WorkflowError("Fichier temporaire introuvable, merci de le renvoyer", 410)

        v.normalise(raw, doc["ext"], self.upload_dir, file_id)
        raw.unlink(missing_ok=True)
        self.store.update(file_id, status="processing", processing_started_at=utcnow(),
                          duplicate_of=dup["_id"] if dup else None)
        log.info("file handed to logstash", extra={"context": {"file_id": file_id, "forced": bool(dup)}})
        self.spawn(self.track, file_id)
        return self.store.get(file_id)

    def cancel(self, file_id: str) -> None:
        doc = self.store.get(file_id)
        if not doc:
            raise WorkflowError("Import introuvable", 404)
        if doc["status"] not in ("received", "validated", "error"):
            raise WorkflowError("Impossible d'annuler un import en cours ou terminé", 409)
        self._raw_path(file_id).unlink(missing_ok=True)
        self.store.delete(file_id)

    # -- step 3: verify in Elasticsearch (RG-05) ------------------------------------
    def count_in_es(self, file_id: str) -> tuple[int, int]:
        q = {"term": {"file_id": file_id}}
        ok = self.es.count(index=self.es_pattern, query=q, ignore_unavailable=True, allow_no_indices=True)
        ko = self.es.count(index=self.errors_index, query=q, ignore_unavailable=True, allow_no_indices=True)
        return int(ok["count"]), int(ko["count"])

    def track(self, file_id: str) -> str:
        """Poll ES until indexed + rejected == total rows and stable; else error on timeout."""
        doc = self.store.get(file_id)
        if not doc:
            return "missing"
        total = doc.get("total_rows", 0)
        start = self.monotonic()
        last, stable = None, 0
        while True:
            try:
                counts = self.count_in_es(file_id)
            except Exception as exc:  # noqa: BLE001 - ES may be briefly unavailable
                log.warning("count failed", extra={"context": {"file_id": file_id, "error": str(exc)}})
                counts = last
            if counts is not None:
                indexed, rejected = counts
                if counts != last:
                    self.store.update(file_id, indexed_count=indexed, rejected_count=rejected)
                stable = stable + 1 if counts == last else 0
                last = counts
                # exact match = verified; more than expected (re-read) must be stable first
                seen = indexed + rejected
                if seen == total or (seen > total and stable >= self.stable_polls - 1):
                    self.store.update(file_id, status="done", done_at=utcnow())
                    log.info("ingestion done", extra={"context": {
                        "file_id": file_id, "indexed": indexed, "rejected": rejected,
                        "seconds": round(self.monotonic() - start, 2)}})
                    return "done"
            if self.monotonic() - start > self.timeout:
                indexed, rejected = last or (0, 0)
                msg = f"Délai dépassé : {indexed + rejected}/{total} lignes vérifiées dans Elasticsearch"
                self.store.update(file_id, status="error", error=msg)
                log.error("ingestion timeout", extra={"context": {"file_id": file_id, "indexed": indexed,
                                                                   "rejected": rejected, "total": total}})
                return "error"
            self.sleep(self.poll_interval)

    def resume_pending(self) -> int:
        """Restart trackers for imports left in 'processing' (e.g. after a webapp restart)."""
        pending = self.store.by_status("processing")
        for doc in pending:
            self.spawn(self.track, doc["_id"])
        return len(pending)


def _dup_info(dup: dict | None) -> dict | None:
    if not dup:
        return None
    return {"file_id": dup["_id"], "original_name": dup.get("original_name"),
            "uploaded_at": dup.get("uploaded_at"), "status": dup.get("status")}
