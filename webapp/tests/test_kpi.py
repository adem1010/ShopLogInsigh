from datetime import datetime, timezone

import pytest

from app.services.kpi import KpiService, fmt_pct, ratio

T0 = datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc)


def ms(dt):
    return dt.timestamp() * 1000


def iso(minutes):
    return datetime.fromtimestamp(T0.timestamp() + minutes * 60, timezone.utc).isoformat().replace("+00:00", "Z")


def bucket(session, cart_minutes=None, checkout_minutes=()):
    return {"key": {"s": session},
            "cart": {"doc_count": 0 if cart_minutes is None else 1,
                     "first": {"value": None if cart_minutes is None else ms(T0) + cart_minutes * 60000}},
            "co": {"doc_count": len(checkout_minutes),
                   "times": {"hits": {"hits": [{"_source": {"@timestamp": iso(m)}} for m in checkout_minutes]}}}}


class KpiES:
    def __init__(self, orders=50, sessions=200, attempts=180, failed=18, avg=320.5, buckets=None):
        self.main = {"hits": {"total": {"value": 1000}}, "aggregations": {
            "orders_success": {"orders": {"value": orders}},
            "sessions": {"n": {"value": sessions}},
            "payments": {"doc_count": attempts, "failed": {"doc_count": failed}},
            "orders_time": {"doc_count": 12, "avg": {"value": avg}},
            "errors": {"doc_count": 7, "by_service": {"buckets": [{"key": "api-gateway", "doc_count": 5},
                                                                  {"key": "payment-service", "doc_count": 2}]}}}}
        self.pages = [buckets or []]
        self.calls = []

    def search(self, **kw):
        self.calls.append(kw)
        aggs = kw.get("aggs", {})
        if "sessions" in aggs and "composite" in aggs["sessions"]:
            page = self.pages.pop(0) if self.pages else []
            return {"aggregations": {"sessions": {"buckets": page, **({"after_key": {"s": "x"}} if page else {})}}}
        return self.main


def test_ratio_and_na_rg12():
    assert ratio(18, 180) == {"value": 10.0, "numerator": 18, "denominator": 180}
    assert ratio(0, 0)["value"] is None
    assert fmt_pct(ratio(0, 0)) == "N/A"
    assert fmt_pct(ratio(0, 10)) == "0,0 %"
    assert fmt_pct(ratio(18, 180)) == "10,0 %"


def test_t06_payment_error_rate_10_percent():
    k = KpiService(KpiES(attempts=180, failed=18)).compute(file_id="pay")
    assert k["payment_error_rate"]["value"] == 10.0
    assert fmt_pct(k["payment_error_rate"]) == "10,0 %"


def test_queries_follow_business_rules():
    es = KpiES()
    KpiService(es).compute(start=T0, end=T0, file_id="f1")
    main = es.calls[0]
    aggs = main["aggs"]
    # RG-09: refunds excluded from attempts; RG-11: transactions only
    pay = aggs["payments"]["filter"]["bool"]["filter"]
    assert {"terms": {"status": ["success", "failed"]}} in pay and {"term": {"log_type": "transaction"}} in pay
    # RG-07 / RG-08: distinct order ids with status success
    assert aggs["orders_success"]["aggs"]["orders"]["cardinality"]["field"] == "order_id"
    assert {"term": {"file_id": "f1"}} in main["query"]["bool"]["filter"]


def test_conversion_and_other_kpis():
    k = KpiService(KpiES(orders=50, sessions=200)).compute()
    assert k["conversion_rate"]["value"] == 25.0
    assert k["avg_order_time_ms"]["value"] == 320.5
    assert k["errors_by_service"] == {"api-gateway": 5, "payment-service": 2} and k["errors_total"] == 7
    assert k["cart_abandonment_rate"]["value"] is None  # no cart at all -> N/A


def test_conversion_na_without_sessions():
    assert KpiService(KpiES(sessions=0)).compute()["conversion_rate"]["value"] is None


def test_cart_abandonment_rg10():
    buckets = [
        bucket("s1", cart_minutes=0, checkout_minutes=[10]),     # checkout after 10 min -> converted
        bucket("s2", cart_minutes=0, checkout_minutes=[45]),     # checkout too late -> abandoned
        bucket("s3", cart_minutes=0),                            # never checked out -> abandoned
        bucket("s4", cart_minutes=20, checkout_minutes=[5]),     # checkout before the cart -> abandoned
        bucket("s5", checkout_minutes=[3]),                      # no cart: not in the denominator
        bucket("s6", cart_minutes=0, checkout_minutes=[30]),     # exactly 30 min -> converted
    ]
    k = KpiService(KpiES(buckets=buckets)).compute()
    assert k["cart_abandonment_rate"] == {"value": 60.0, "numerator": 3, "denominator": 5}


def test_logs_per_hour_and_home():
    class HistES(KpiES):
        def search(self, **kw):
            if "h" in kw.get("aggs", {}):
                return {"aggregations": {"h": {"buckets": [{"key_as_string": "2026-11-26T09:00:00.000Z", "doc_count": 4}]}}}
            if "today" in kw.get("aggs", {}):
                return {"hits": {"total": {"value": 9}}, "aggregations": {"today": {"doc_count": 3}, "errors": {"doc_count": 1}}}
            if kw.get("size") == 10:
                return {"hits": {"hits": [{"_id": "a", "_source": {"level": "INFO"}}]}}
            return super().search(**kw)

    h = KpiService(HistES()).home(now=T0)
    assert (h["total_logs"], h["logs_today"], h["errors_total"]) == (9, 3, 1)
    assert h["per_hour"] == [{"hour": "2026-11-26T09:00:00.000Z", "count": 4}]
    assert h["latest"][0]["_id"] == "a" and "conversion_rate" in h["today_kpi"]
