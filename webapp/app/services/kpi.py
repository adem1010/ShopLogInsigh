"""Business KPIs computed with Elasticsearch aggregations (US-06).

Rules: RG-07 (a sale = transaction with status success), RG-08 (N failed attempts
on one order = 1 order), RG-09 (refunds are not payment errors), RG-10 (cart
abandoned = add_to_cart with no checkout within 30 min), RG-11 (navigation 404s
are not payment errors: only `transaction` logs are used), RG-12 (no denominator
-> None, displayed "N/A", never 0 %).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .search import _iso

ABANDON_WINDOW = timedelta(minutes=30)
ORDERS_ENDPOINT = "/api/orders"
CARDINALITY_PRECISION = 40_000  # exact counts up to 40k distinct values


def ratio(numerator: int, denominator: int) -> dict:
    """RG-12: rate in % or None when the denominator is 0."""
    value = round(numerator * 100.0 / denominator, 2) if denominator else None
    return {"value": value, "numerator": numerator, "denominator": denominator}


def fmt_pct(kpi: dict | None) -> str:
    if not kpi or kpi.get("value") is None:
        return "N/A"
    return f"{kpi['value']:.1f} %".replace(".", ",")


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class KpiService:
    def __init__(self, es, index_pattern: str = "logs-ecommerce-*"):
        self.es = es
        self.index = index_pattern

    # -- helpers ------------------------------------------------------------------------
    def _base_filters(self, start: datetime | None, end: datetime | None, file_id: str | None) -> list:
        filters = []
        if start or end:
            rng = {}
            if start:
                rng["gte"] = _iso(start)
            if end:
                rng["lte"] = _iso(end)
            filters.append({"range": {"@timestamp": rng}})
        if file_id:
            filters.append({"term": {"file_id": file_id}})
        return filters

    def _search(self, **kw) -> dict:
        return self.es.search(index=self.index, size=0, ignore_unavailable=True, allow_no_indices=True, **kw)

    # -- KPIs -----------------------------------------------------------------------------
    def compute(self, start: datetime | None = None, end: datetime | None = None,
                file_id: str | None = None) -> dict:
        base = self._base_filters(start, end, file_id)
        card = {"precision_threshold": CARDINALITY_PRECISION}
        aggs = {
            # RG-07 / RG-08: distinct orders with a successful transaction
            "orders_success": {"filter": {"bool": {"filter": [{"term": {"log_type": "transaction"}},
                                                               {"term": {"status": "success"}}]}},
                               "aggs": {"orders": {"cardinality": {"field": "order_id", **card}}}},
            "sessions": {"filter": {"term": {"log_type": "user_activity"}},
                         "aggs": {"n": {"cardinality": {"field": "session_id", **card}}}},
            # RG-09: attempts = success + failed (refunded excluded); RG-11: transactions only
            "payments": {"filter": {"bool": {"filter": [{"term": {"log_type": "transaction"}},
                                                         {"terms": {"status": ["success", "failed"]}}]}},
                         "aggs": {"failed": {"filter": {"term": {"status": "failed"}}}}},
            "orders_time": {"filter": {"bool": {"filter": [{"term": {"endpoint": ORDERS_ENDPOINT}},
                                                            {"exists": {"field": "response_time_ms"}}]}},
                            "aggs": {"avg": {"avg": {"field": "response_time_ms"}}}},
            "errors": {"filter": {"terms": {"level": ["ERROR", "CRITICAL"]}},
                       "aggs": {"by_service": {"terms": {"field": "service", "size": 20}}}},
        }
        resp = self._search(query={"bool": {"filter": base}}, aggs=aggs, track_total_hits=True)
        a = resp["aggregations"]
        orders = a["orders_success"]["orders"]["value"]
        sessions = a["sessions"]["n"]["value"]
        attempts = a["payments"]["doc_count"]
        failed = a["payments"]["failed"]["doc_count"]
        avg_ms = a["orders_time"]["avg"]["value"]
        carts, abandoned = self.cart_abandonment(base)
        return {
            "period": {"start": _iso(start), "end": _iso(end), "file_id": file_id},
            "total_logs": resp["hits"]["total"]["value"],
            "conversion_rate": ratio(orders, sessions),
            "cart_abandonment_rate": ratio(abandoned, carts),
            "payment_error_rate": ratio(failed, attempts),
            "avg_order_time_ms": {"value": round(avg_ms, 1) if avg_ms is not None else None,
                                  "count": a["orders_time"]["doc_count"]},
            "errors_by_service": {b["key"]: b["doc_count"] for b in a["errors"]["by_service"]["buckets"]},
            "errors_total": a["errors"]["doc_count"],
        }

    def cart_abandonment(self, base_filters: list) -> tuple[int, int]:
        """RG-10: (sessions with add_to_cart, of which abandoned). Session-level logic in Python
        over a composite aggregation (first cart time + checkout times per session)."""
        query = {"bool": {"filter": base_filters + [{"term": {"log_type": "user_activity"}},
                                                    {"terms": {"event": ["add_to_cart", "checkout"]}}]}}
        aggs = {"sessions": {
            "composite": {"size": 1000, "sources": [{"s": {"terms": {"field": "session_id"}}}]},
            "aggs": {
                "cart": {"filter": {"term": {"event": "add_to_cart"}},
                         "aggs": {"first": {"min": {"field": "@timestamp"}}}},
                "co": {"filter": {"term": {"event": "checkout"}},
                       "aggs": {"times": {"top_hits": {"size": 100, "sort": [{"@timestamp": "asc"}],
                                                       "_source": ["@timestamp"]}}}},
            }}}
        carts = abandoned = 0
        after = None
        while True:
            if after:
                aggs["sessions"]["composite"]["after"] = after
            resp = self._search(query=query, aggs=aggs)
            block = resp["aggregations"]["sessions"]
            for b in block["buckets"]:
                if not b["cart"]["doc_count"]:
                    continue
                carts += 1
                first = datetime.fromtimestamp(b["cart"]["first"]["value"] / 1000, timezone.utc)
                checkouts = [_parse_ts(h["_source"]["@timestamp"]) for h in b["co"]["times"]["hits"]["hits"]]
                if not any(first <= t <= first + ABANDON_WINDOW for t in checkouts):
                    abandoned += 1
            after = block.get("after_key")
            if not after or not block["buckets"]:
                return carts, abandoned

    def logs_per_hour(self, hours: int = 24, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(timezone.utc)
        end = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        start = end - timedelta(hours=hours)
        resp = self._search(
            query={"range": {"@timestamp": {"gte": _iso(start), "lt": _iso(end)}}},
            aggs={"h": {"date_histogram": {"field": "@timestamp", "fixed_interval": "1h",
                                           "min_doc_count": 0,
                                           "extended_bounds": {"min": _iso(start), "max": _iso(end - timedelta(hours=1))}}}})
        return [{"hour": b["key_as_string"], "count": b["doc_count"]} for b in resp["aggregations"]["h"]["buckets"]]

    def latest(self, size: int = 10) -> list[dict]:
        resp = self.es.search(index=self.index, size=size, sort=[{"@timestamp": "desc"}],
                              ignore_unavailable=True, allow_no_indices=True)
        return [dict(h["_source"], _id=h["_id"]) for h in resp["hits"]["hits"]]

    def home(self, now: datetime | None = None) -> dict:
        """Everything the home page shows, in a few ES requests."""
        now = now or datetime.now(timezone.utc)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        resp = self._search(track_total_hits=True, aggs={
            "today": {"filter": {"range": {"@timestamp": {"gte": _iso(today)}}}},
            "errors": {"filter": {"terms": {"level": ["ERROR", "CRITICAL"]}}},
        })
        a = resp["aggregations"]
        return {
            "total_logs": resp["hits"]["total"]["value"],
            "logs_today": a["today"]["doc_count"],
            "errors_total": a["errors"]["doc_count"],
            "today_kpi": self.compute(start=today, end=now),
            "per_hour": self.logs_per_hour(24, now),
            "latest": self.latest(10),
        }

