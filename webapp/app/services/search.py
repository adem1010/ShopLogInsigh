"""Log search: criteria validation, Elasticsearch Query DSL, paging, export (US-04/05/07).

Pure Python apart from the `es` client passed in, so the DSL builder is unit-testable.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterator, Mapping

log = logging.getLogger("shoplog.search")

LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
LOG_TYPES = ["transaction", "error", "user_activity", "performance", "fraud"]
RANGES = {"15m": timedelta(minutes=15), "1h": timedelta(hours=1), "24h": timedelta(hours=24),
          "7d": timedelta(days=7), "30d": timedelta(days=30)}
SCORE = "_score"             # sort by relevance (default when there is a search text)
SORT_FIELDS = {SCORE: SCORE, "@timestamp": "@timestamp", "level": "level", "service": "service",
               "log_type": "log_type", "message": "message.raw"}
TEXT_FIELDS = ["message^3", "service", "endpoint", "error_code", "order_id", "user_id",
               "product_id", "trace_id", "session_id", "reason", "payment_method", "status"]
# Stemmed sub-fields (analyzer `shoplog_stem`, see elasticsearch/logs-ecommerce-template.json):
# "payments" / "payment", "failed" / "failing" / "fail", "timeouts" / "timeout" share the same root.
STEM_FIELDS = ["message.stem^3", "reason.stem", "status.stem", "event.stem"]
PAGE_SIZE = 50
MAX_WINDOW = 10_000          # ES index.max_result_window for from/size paging
EXPORT_MAX_ROWS = 100_000
EXPORT_COLUMNS = ["@timestamp", "level", "service", "log_type", "message", "trace_id",
                  "order_id", "user_id", "amount", "payment_method", "status",
                  "http_status", "endpoint", "product_id", "error_code",
                  "session_id", "event", "client_ip", "response_time_ms", "db_latency_ms",
                  "reason", "risk_score", "file_id", "_id"]
LIST_FIELDS = ("level", "service", "log_type")


class CriteriaError(ValueError):
    """Invalid search criteria: reported to the user, no ES request is sent (RG-18)."""


def _parse_dt(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise CriteriaError(f"Date invalide : {value}") from exc
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)  # naive = UTC


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if dt else None


@dataclass
class SearchCriteria:
    q: str = ""
    level: list[str] = field(default_factory=list)
    service: list[str] = field(default_factory=list)
    log_type: list[str] = field(default_factory=list)
    start: datetime | None = None
    end: datetime | None = None
    range: str = ""
    sort: str = "@timestamp"
    order: str = "desc"

    # -- construction / validation ----------------------------------------------------
    @classmethod
    def from_mapping(cls, data: Mapping) -> "SearchCriteria":
        """Build from request.args (MultiDict), API query data or a stored dict."""
        def get_list(name):
            if hasattr(data, "getlist"):
                raw = data.getlist(name)
            else:
                raw = data.get(name) or []
                raw = [raw] if isinstance(raw, str) else list(raw)
            out = []
            for item in raw:  # accept "A,B" as well as repeated parameters
                out += [x.strip() for x in str(item).split(",") if x.strip()]
            return list(dict.fromkeys(out))

        c = cls(
            q=(data.get("q") or "").strip(),
            level=list(dict.fromkeys(x.upper() for x in get_list("level"))),
            service=get_list("service"),
            log_type=get_list("log_type"),
            start=_parse_dt(data.get("start")),
            end=_parse_dt(data.get("end")),
            range=(data.get("range") or "").strip(),
            sort=(data.get("sort") or cls.default_sort_for(data.get("q"))),
            order=(data.get("order") or "desc").lower(),
        )
        c.validate()
        return c

    @staticmethod
    def default_sort_for(q) -> str:
        """Relevance when there is a text to rank by, otherwise the most recent logs first."""
        return SCORE if (q or "").strip() else "@timestamp"

    def validate(self) -> None:
        bad = [x for x in self.level if x not in LEVELS]
        if bad:
            raise CriteriaError(f"Niveau inconnu : {', '.join(bad)}")
        bad = [x for x in self.log_type if x not in LOG_TYPES]
        if bad:
            raise CriteriaError(f"Type de log inconnu : {', '.join(bad)}")
        if self.range and self.range not in RANGES:
            raise CriteriaError(f"Période inconnue : {self.range}")
        if self.sort not in SORT_FIELDS:
            raise CriteriaError(f"Tri impossible sur : {self.sort}")
        if self.order not in ("asc", "desc"):
            raise CriteriaError("Ordre de tri : asc ou desc")
        if self.start and self.end and self.end < self.start:  # RG-18
            raise CriteriaError("La date de fin est antérieure à la date de début")
        if len(self.q) > 500:
            raise CriteriaError("Texte de recherche trop long (500 caractères max)")

    def time_bounds(self, now: datetime | None = None) -> tuple[datetime | None, datetime | None]:
        if self.range:
            now = now or datetime.now(timezone.utc)
            return now - RANGES[self.range], now
        return self.start, self.end

    # -- serialisation (history, URLs) ------------------------------------------------
    def to_dict(self) -> dict:
        d = asdict(self)
        d["start"], d["end"] = _iso(self.start), _iso(self.end)
        return d

    def to_query_args(self) -> dict:
        """Non-empty values only, for url_for(); lists become repeated parameters."""
        d = self.to_dict()
        if d["sort"] == self.default_sort_for(self.q):
            d.pop("sort")
        if d["order"] == "desc":
            d.pop("order")
        return {k: v for k, v in d.items() if v not in (None, "", [])}

    def summary(self) -> str:
        parts = []
        if self.q:
            parts.append(f"« {self.q} »")
        for name in LIST_FIELDS:
            if getattr(self, name):
                parts.append(f"{name}={'|'.join(getattr(self, name))}")
        if self.range:
            parts.append(f"dernières {self.range}")
        elif self.start or self.end:
            parts.append(f"{_iso(self.start) or '…'} → {_iso(self.end) or '…'}")
        return ", ".join(parts) or "tous les logs"

    # -- Query DSL -------------------------------------------------------------------
    def to_query(self, now: datetime | None = None) -> dict:
        must, filters = [], []
        if self.q:
            # A document matches if any of the three strategies does; the score ranks
            # exact words first, then words sharing the same root, then typo matches.
            must.append({"bool": {"minimum_should_match": 1, "should": [
                # 1. exact terms
                {"multi_match": {"query": self.q, "fields": TEXT_FIELDS, "type": "best_fields",
                                 "operator": "and", "lenient": True, "boost": 3}},
                # 2. stemming: "payments failed" finds "Payment failure", "multiple_failed_payments"
                {"multi_match": {"query": self.q, "fields": STEM_FIELDS, "type": "best_fields",
                                 "operator": "and", "lenient": True, "boost": 2}},
                # 3. typos ("declnied" -> "declined"). AUTO = 0 edits for 1-2 chars, 1 for 3-5,
                #    2 beyond; the first character must match.
                {"multi_match": {"query": self.q, "fields": TEXT_FIELDS, "type": "best_fields",
                                 "operator": "and", "lenient": True, "fuzziness": "AUTO",
                                 "prefix_length": 1, "max_expansions": 50}},
            ]}})
        for name in LIST_FIELDS:
            values = getattr(self, name)
            if values:
                filters.append({"terms": {name: values}})
        start, end = self.time_bounds(now)
        if start or end:
            rng = {"format": "strict_date_optional_time"}
            if start:
                rng["gte"] = _iso(start)
            if end:
                rng["lte"] = _iso(end)
            filters.append({"range": {"@timestamp": rng}})
        if not must and not filters:
            return {"match_all": {}}
        return {"bool": {"must": must or [{"match_all": {}}], "filter": filters}}

    def to_sort(self) -> list:
        if self.sort == SCORE:
            return [{SCORE: {"order": self.order}}, {"@timestamp": {"order": "desc"}}]
        primary = {SORT_FIELDS[self.sort]: {"order": self.order, "unmapped_type": "keyword"}}
        tiebreak = {"@timestamp": {"order": "desc"}} if self.sort != "@timestamp" else None
        return [primary] + ([tiebreak] if tiebreak else [])


def hit_to_row(hit: dict) -> dict:
    src = dict(hit.get("_source", {}))
    src["_id"] = hit["_id"]
    src["_index"] = hit.get("_index")
    return src


class SearchService:
    def __init__(self, es, index_pattern: str = "logs-ecommerce-*", history=None, cache=None, cache_ttl: int = 60):
        self.es = es
        self.index = index_pattern
        self.history = history  # SearchHistory or None
        self.cache = cache      # Redis client (decode_responses=True) or None
        self.cache_ttl = cache_ttl

    def cache_key(self, criteria: SearchCriteria, offset: int, size: int, user: str) -> str:
        """RG-24: the user is part of the key, so a cached page is never served to someone else."""
        raw = json.dumps({"c": criteria.to_dict(), "o": offset, "s": size, "u": user, "i": self.index},
                         sort_keys=True, default=str)
        return "cache:search:" + hashlib.sha256(raw.encode()).hexdigest()

    def search(self, criteria: SearchCriteria, page: int = 1, size: int = PAGE_SIZE,
               offset: int | None = None, now: datetime | None = None, user: str | None = None) -> dict:
        """One page of results. `offset` (DataTables `start`) takes precedence over `page`.
        Cached in Redis for `cache_ttl` seconds per user when `user` is given."""
        size = max(1, min(int(size), 500))
        offset = (max(int(page), 1) - 1) * size if offset is None else max(int(offset), 0)
        if offset + size > MAX_WINDOW:
            raise CriteriaError(f"Au-delà de {MAX_WINDOW} résultats : affinez la recherche ou utilisez l'export CSV")
        key = self.cache_key(criteria, offset, size, user) if (self.cache is not None and user) else None
        if key:
            try:
                cached = self.cache.get(key)
                if cached:
                    return {**json.loads(cached), "cached": True}
            except Exception:  # noqa: BLE001 - cache is best effort
                log.warning("search cache read failed")
        result = self._search_es(criteria, offset, size, now)
        if key:
            try:
                self.cache.setex(key, self.cache_ttl, json.dumps(result, default=str))
            except Exception:  # noqa: BLE001
                log.warning("search cache write failed")
        return {**result, "cached": False}

    def _search_es(self, criteria: SearchCriteria, offset: int, size: int, now: datetime | None) -> dict:
        resp = self.es.search(index=self.index, query=criteria.to_query(now), sort=criteria.to_sort(),
                              from_=offset, size=size, track_total_hits=True,
                              ignore_unavailable=True, allow_no_indices=True)
        total = resp["hits"]["total"]["value"]
        return {
            "total": total, "offset": offset, "size": size,
            "page": offset // size + 1, "pages": max((min(total, MAX_WINDOW) + size - 1) // size, 1),
            "took_ms": resp.get("took"), "hits": [hit_to_row(h) for h in resp["hits"]["hits"]],
        }

    def get(self, doc_id: str) -> dict | None:
        resp = self.es.search(index=self.index, query={"ids": {"values": [doc_id]}}, size=1,
                              ignore_unavailable=True, allow_no_indices=True)
        hits = resp["hits"]["hits"]
        return hit_to_row(hits[0]) if hits else None

    def facets(self, size: int = 50) -> dict:
        """Distinct values for the filter drop-downs."""
        aggs = {name: {"terms": {"field": name, "size": size}} for name in LIST_FIELDS}
        resp = self.es.search(index=self.index, size=0, aggs=aggs, ignore_unavailable=True, allow_no_indices=True)
        out = {name: [b["key"] for b in resp.get("aggregations", {}).get(name, {}).get("buckets", [])]
               for name in LIST_FIELDS}
        out["level"] = sorted(set(out["level"]) | set(LEVELS), key=lambda x: LEVELS.index(x) if x in LEVELS else 99)
        out["log_type"] = sorted(set(out["log_type"]) | set(LOG_TYPES))
        return out

    def stats(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        aggs = {name: {"terms": {"field": name, "size": 50}} for name in LIST_FIELDS}
        aggs["today"] = {"filter": {"range": {"@timestamp": {"gte": _iso(today)}}}}
        resp = self.es.search(index=self.index, size=0, track_total_hits=True, aggs=aggs,
                              ignore_unavailable=True, allow_no_indices=True)
        a = resp.get("aggregations", {})
        out = {"total_logs": resp["hits"]["total"]["value"], "logs_today": a.get("today", {}).get("doc_count", 0)}
        for name in LIST_FIELDS:
            out[f"by_{name}"] = {b["key"]: b["doc_count"] for b in a.get(name, {}).get("buckets", [])}
        return out

    def iter_export(self, criteria: SearchCriteria, batch: int = 1000, max_rows: int = EXPORT_MAX_ROWS,
                    now: datetime | None = None) -> Iterator[dict]:
        """All matching rows in display order, via point-in-time + search_after (RG-20)."""
        now = now or datetime.now(timezone.utc)  # freeze relative ranges for the whole export
        pit = self.es.open_point_in_time(index=self.index, keep_alive="2m",
                                         ignore_unavailable=True)["id"]
        sort = criteria.to_sort() + [{"_shard_doc": "asc"}]
        after, sent = None, 0
        try:
            while sent < max_rows:
                kwargs = {"search_after": after} if after else {}
                resp = self.es.search(query=criteria.to_query(now), sort=sort, size=min(batch, max_rows - sent),
                                      pit={"id": pit, "keep_alive": "2m"}, track_total_hits=False, **kwargs)
                hits = resp["hits"]["hits"][: max_rows - sent]
                if not hits:
                    break
                pit = resp.get("pit_id", pit)
                for h in hits:
                    yield hit_to_row(h)
                sent += len(hits)
                after = hits[-1]["sort"]
        finally:
            try:
                self.es.close_point_in_time(id=pit)
            except Exception:  # noqa: BLE001
                pass

    def export_csv(self, criteria: SearchCriteria, **kwargs) -> Iterator[str]:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=EXPORT_COLUMNS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        yield buf.getvalue()
        for row in self.iter_export(criteria, **kwargs):
            buf.seek(0)
            buf.truncate()
            writer.writerow({k: ("" if v is None else v) for k, v in row.items() if k in EXPORT_COLUMNS})
            yield buf.getvalue()


class SearchHistory:
    """Mongo `searches` collection (US-07)."""

    def __init__(self, collection):
        self.col = collection

    def ensure_indexes(self) -> None:
        self.col.create_index([("created_at", -1)])

    def record(self, criteria: SearchCriteria, total: int, took_ms: int | None, source: str = "ui",
               user: str | None = None) -> None:
        self.col.insert_one({"criteria": criteria.to_dict(), "summary": criteria.summary(), "total": total,
                             "took_ms": took_ms, "source": source, "user": user,
                             "created_at": datetime.now(timezone.utc)})

    def list(self, page: int = 1, per_page: int = 20, user: str | None = None) -> tuple[list[dict], int]:
        query = {"user": user} if user else {}
        total = self.col.count_documents(query)
        items = list(self.col.find(query).sort("created_at", -1).skip((max(page, 1) - 1) * per_page).limit(per_page))
        return items, total

    def get(self, search_id) -> dict | None:
        from bson import ObjectId
        from bson.errors import InvalidId
        try:
            return self.col.find_one({"_id": ObjectId(search_id)})
        except InvalidId:
            return None
