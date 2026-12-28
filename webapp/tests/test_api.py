import pytest

pytest.importorskip("apiflask")

from app import create_app  # noqa: E402
from app.services.search import SearchService  # noqa: E402
from tests.test_search import RecordingES, hit  # noqa: E402


class FakeHistory:
    def __init__(self):
        self.items = []

    def record(self, criteria, total, took_ms, source="ui", user=None):
        self.items.append({"criteria": criteria.to_dict(), "summary": criteria.summary(), "total": total,
                           "source": source, "_id": str(len(self.items))})

    def list(self, page=1, per_page=20, user=None):
        import datetime
        return [dict(i, created_at=datetime.datetime(2026, 11, 26)) for i in self.items], len(self.items)

    def get(self, sid):
        return next((i for i in self.items if i["_id"] == sid), None)


@pytest.fixture
def ctx(store):
    es = RecordingES([hit(1), hit(2, amount=12.5)], total=2)
    history = FakeHistory()
    search = SearchService(es, history=history)
    from app.services.kpi import KpiService
    from tests.test_kpi import KpiES
    services = {"files": store, "search": search, "kpi": KpiService(KpiES()), "health": lambda: {"elasticsearch": True}}
    app = create_app({"TESTING": True, "LOGIN_DISABLED": True, "CONNECT_BACKENDS": False, "SOCKETIO_ASYNC_MODE": "threading"}, services=services)
    return app.test_client(), es, history


def test_openapi_spec_and_swagger_ui(ctx):
    client, _, _ = ctx
    spec = client.get("/api/openapi.json").json
    assert spec["info"]["title"] == "ShopLog Insight API"
    paths = set(spec["paths"])
    assert {"/api/v1/logs", "/api/v1/logs/{log_id}", "/api/v1/files", "/api/v1/stats", "/api/v1/search",
            "/api/v1/kpi"} <= paths
    assert not any(p.startswith(("/upload", "/results", "/files")) for p in paths)  # web pages stay out of the spec
    assert b"swagger" in client.get("/api/docs").data.lower()


def test_logs_list_filters(ctx):
    client, es, history = ctx
    r = client.get("/api/v1/logs?service=payment-service&level=ERROR&range=24h&page=1&size=10")
    assert r.status_code == 200
    assert r.json["total"] == 2 and len(r.json["hits"]) == 2
    assert r.json["criteria"]["service"] == ["payment-service"]
    filters = es.calls[-1]["query"]["bool"]["filter"]
    assert {"terms": {"level": ["ERROR"]}} in filters
    assert history.items == []  # /logs does not record


def test_search_records_history(ctx):
    client, _, history = ctx
    assert client.get("/api/v1/search?q=declined").status_code == 200
    assert history.items[0]["source"] == "api" and history.items[0]["total"] == 2


def test_validation_errors(ctx):
    client, es, _ = ctx
    n = len(es.calls)
    assert client.get("/api/v1/logs?level=LOUD").status_code == 422
    assert client.get("/api/v1/logs?size=1000").status_code == 422
    r = client.get("/api/v1/logs?start=2026-11-26T10:00:00Z&end=2026-11-26T09:00:00Z")
    assert r.status_code == 400 and "antérieure" in r.json["message"]
    assert len(es.calls) == n  # RG-18: no ES request


def test_log_detail(ctx):
    client, _, _ = ctx
    r = client.get("/api/v1/logs/id1")
    assert r.status_code == 200 and r.json["log"]["_id"] == "id1"


def test_log_detail_404(store):
    services = {"files": store, "search": SearchService(RecordingES([])), "health": lambda: {}}
    app = create_app({"TESTING": True, "LOGIN_DISABLED": True, "CONNECT_BACKENDS": False, "SOCKETIO_ASYNC_MODE": "threading"}, services=services)
    r = app.test_client().get("/api/v1/logs/missing")
    assert r.status_code == 404 and r.is_json


def test_files_and_stats(ctx, store):
    import datetime
    store.insert({"_id": "f1", "original_name": "a.csv", "status": "done", "size_bytes": 10, "sha256": "x",
                  "uploaded_at": datetime.datetime(2026, 11, 26), "total_rows": 1, "indexed_count": 1, "rejected_count": 0})
    store.status_counts = lambda: {"done": 1}
    client, _, _ = ctx
    r = client.get("/api/v1/files")
    assert r.status_code == 200 and r.json["files"][0]["file_id"] == "f1"
    s = client.get("/api/v1/stats").json
    assert s["total_logs"] == 2 and s["files"] == {"done": 1} and s["by_service"] == {"payment-service": 5}


def test_search_pages(ctx):
    client, _, history = ctx
    assert client.get("/search").status_code == 200
    assert client.get("/results?service=payment-service&level=ERROR").status_code == 200
    r = client.get("/results?start=2026-11-26T10:00&end=2026-11-26T09:00")
    assert r.status_code == 400 and "antérieure".encode() in r.data
    d = client.get("/results/data?service=payment-service&draw=1&offset=0&limit=50&record=1"
                   "&order[0][column]=2&order[0][dir]=asc").json
    assert d["recordsTotal"] == 2 and d["total"] == 2 and d["sort"] == "service" and d["order"] == "asc"
    assert len(history.items) == 1
    client.get("/results/data?draw=2&offset=50&limit=50&start=2026-11-25T00:00:00Z")
    assert len(history.items) == 1  # paging is not a new search
    h = client.get("/history")
    assert h.status_code == 200 and b"Relancer" in h.data
    assert client.get("/history/0/rerun").status_code == 302


def test_export_csv_route(ctx):
    client, es, _ = ctx
    es.pages = [[hit(1), hit(2)], []]
    r = client.get("/results/export.csv?service=payment-service")
    assert r.status_code == 200 and r.mimetype == "text/csv"
    lines = r.data.decode().strip().splitlines()
    assert len(lines) == 3 and "attachment" in r.headers["Content-Disposition"]


def test_html_404_still_html(ctx):
    client, _, _ = ctx
    r = client.get("/does-not-exist")
    assert r.status_code == 404 and b"<html" in r.data


def test_kpi_api_and_pages(ctx):
    client, _, _ = ctx
    r = client.get("/api/v1/kpi?file_id=abc")
    assert r.status_code == 200 and r.json["payment_error_rate"]["value"] == 10.0
    assert client.get("/api/v1/kpi?start=2026-11-26T10:00:00Z&end=2026-11-26T09:00:00Z").status_code == 400
    assert client.get("/kpi").status_code == 404  # web KPI page removed; API only
    assert client.get("/kibana").status_code == 200 and b"shoplog-dashboard" in client.get("/kibana").data
    ml = client.get("/kibana?d=ml")
    assert ml.status_code == 200 and b"shoplog-ml-stream" in ml.data and b"now-30m" in ml.data
