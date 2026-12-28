"""Sprint 5: authentication & roles (T-08), rate limiting, search cache (RG-24), alert pages, WebSocket relay."""
import base64
import json
from datetime import datetime, timezone

import pytest

pytest.importorskip("flask_login")

from app import create_app  # noqa: E402
from app.auth import UserStore  # noqa: E402
from app.services.search import SearchCriteria, SearchService  # noqa: E402
from tests.test_search import RecordingES, hit  # noqa: E402


# -- fakes ---------------------------------------------------------------------------------------
class FakeCollection:
    def __init__(self):
        self.docs = {}

    def find_one(self, q):
        return self.docs.get(q.get("_id"))

    def update_one(self, q, op, upsert=False):
        if q["_id"] not in self.docs and upsert:
            self.docs[q["_id"]] = {"_id": q["_id"], **op.get("$setOnInsert", {})}


class FakeRedis:
    def __init__(self):
        self.data, self.published = {}, []

    def pipeline(self):
        r = self

        class P:
            def __init__(self):
                self.ops = []

            def incr(self, k):
                self.ops.append(("incr", k))

            def expire(self, k, s):
                self.ops.append(("expire", k))

            def execute(self):
                out = []
                for op, k in self.ops:
                    if op == "incr":
                        r.data[k] = int(r.data.get(k, 0)) + 1
                        out.append(r.data[k])
                    else:
                        out.append(True)
                return out
        return P()

    def get(self, k):
        return self.data.get(k)

    def setex(self, k, ttl, v):
        self.data[k] = v


class FakeAlerts:
    def __init__(self):
        now = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
        self.items = {"a1": {"_id": "a1", "rule_name": "Pic d'erreurs de paiement", "severity": "critical",
                             "initial_severity": "critical", "status": "open", "escalation_level": 1,
                             "condition": "valeur 30 % (> 10 % sur 5m)", "occurrences": 3, "created_at": now,
                             "last_seen_at": now, "description": "d", "groups": [], "comments": [],
                             "notifications": [], "search_args": {"log_type": ["transaction"]}, "last_value": 30}}

    def active(self):
        return [a for a in self.items.values() if a["status"] != "resolved"]


    def history(self, page=1, per_page=20):
        return list(self.items.values()), len(self.items)

    def stats(self):
        return {"per_day": [{"day": "2026-11-30", "count": 1}], "top_rules": [{"rule": "x", "count": 1}],
                "mttr_minutes": None, "resolved": 0, "by_status": {"open": 1}}

    def open_count(self):
        return len(self.active())

    def get(self, i):
        return self.items.get(i)

    def acknowledge(self, i, user):
        a = self.items.get(i)
        if not a or a["status"] != "open":
            return False
        a.update(status="acknowledged", acknowledged_by=user, acknowledged_at=datetime.now(timezone.utc))
        return True

    def resolve(self, i, user):
        a = self.items.get(i)
        if not a or a["status"] == "resolved":
            return False
        a.update(status="resolved", resolved_by=user, resolved_at=datetime.now(timezone.utc))
        return True

    def snooze(self, i, duration, user):
        return duration in ("30m", "1h", "4h")

    def comment(self, i, user, text):
        self.items[i]["comments"].append({"user": user, "text": text, "at": datetime.now(timezone.utc)})
        return bool(text)


class FakeRules:
    def __init__(self):
        from alert_worker.rules import DEFAULT_RULES, normalize
        self.items = {f"r{i}": dict(normalize(r), _id=f"r{i}") for i, r in enumerate(DEFAULT_RULES)}

    def all(self):
        return list(self.items.values())

    def get(self, i):
        return self.items.get(i)

    def create(self, data, user):
        self.items[f"r{len(self.items)}"] = dict(data, _id=f"r{len(self.items)}")

    def update(self, i, data, user):
        self.items[i].update(data)

    def set_active(self, i, active, user):
        self.items[i]["active"] = active

    def delete(self, i):
        self.items.pop(i)


class MsearchES(RecordingES):
    def msearch(self, searches):
        return {"responses": [{"hits": {"total": {"value": 0}}, "aggregations": {}} for _ in searches[1::2]]}


@pytest.fixture
def env(store):
    users = UserStore(FakeCollection())
    users.create("admin", "admin-pw", "admin")
    users.create("analyste", "user-pw", "user")
    redis = FakeRedis()
    es = MsearchES([hit(1)], total=1)
    search = SearchService(es, cache=redis)
    services = {"files": store, "search": search, "users": users, "alerts": FakeAlerts(), "rules": FakeRules(),
                "redis": redis, "es": es, "health": lambda: {"elasticsearch": True}}
    app = create_app({"TESTING": True, "CONNECT_BACKENDS": False, "SOCKETIO_ASYNC_MODE": "threading",
                      "RATE_LIMIT_PER_MIN": 1000, "SECRET_KEY": "test"}, services=services)
    return app, services


def login(client, user, pwd):
    return client.post("/login", data={"username": user, "password": pwd})


# -- authentication & roles ------------------------------------------------------------------------
def test_pages_require_login(env):
    app, _ = env
    c = app.test_client()
    r = c.get("/search")
    assert r.status_code == 302 and "/login?next=/search" in r.headers["Location"]
    assert c.get("/api/v1/logs").status_code == 401
    assert c.post("/upload").status_code == 401
    assert c.get("/health").status_code == 200
    assert c.get("/api/openapi.json").status_code == 200  # docs stay public


def test_login_logout(env):
    app, _ = env
    c = app.test_client()
    assert login(c, "analyste", "wrong").status_code == 401
    r = c.post("/login", data={"username": "analyste", "password": "user-pw", "next": "/search"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/search")
    assert c.get("/search").status_code == 200
    assert b"analyste" in c.get("/search").data
    c.post("/logout")
    assert c.get("/search").status_code == 302


def test_open_redirect_blocked(env):
    app, _ = env
    r = app.test_client().post("/login", data={"username": "analyste", "password": "user-pw", "next": "//evil.example"})
    assert r.headers["Location"].endswith("/")


def test_passwords_are_bcrypt_hashed(env):
    _, s = env
    h = s["users"].col.docs["admin"]["password_hash"]
    assert h.startswith("$2") and "admin-pw" not in h


def test_t08_user_gets_403_on_rules_admin_gets_200(env):
    app, _ = env
    user = app.test_client()
    login(user, "analyste", "user-pw")
    assert user.get("/admin/rules").status_code == 403
    assert user.post("/admin/rules/r0/toggle").status_code == 403
    assert user.post("/admin/rules/r0/test").status_code == 403
    admin = app.test_client()
    login(admin, "admin", "admin-pw")
    assert admin.get("/admin/rules").status_code == 200


def test_basic_auth_on_api(env):
    app, _ = env
    token = base64.b64encode(b"analyste:user-pw").decode()
    r = app.test_client().get("/api/v1/logs", headers={"Authorization": f"Basic {token}"})
    assert r.status_code == 200
    bad = base64.b64encode(b"analyste:nope").decode()
    assert app.test_client().get("/api/v1/logs", headers={"Authorization": f"Basic {bad}"}).status_code == 401


def test_swagger_documents_basic_auth(env):
    app, _ = env
    spec = app.test_client().get("/api/openapi.json").json
    assert spec["components"]["securitySchemes"]["basicAuth"]["scheme"] == "basic"


# -- rate limiting / cache ----------------------------------------------------------------------------
def test_rate_limit_100_per_minute(env):
    app, _ = env
    app.config["RATE_LIMIT_PER_MIN"] = 5
    c = app.test_client()
    login(c, "analyste", "user-pw")  # anonymous request: counted for the IP, not the user
    codes = [c.get("/api/v1/stats").status_code for _ in range(6)]
    assert codes[:5] == [200] * 5 and codes[5] == 429
    r = c.get("/api/v1/stats")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) <= 60
    assert c.get("/health").status_code == 200  # exempt


def test_rate_limit_is_per_user(env):
    app, s = env
    app.config["RATE_LIMIT_PER_MIN"] = 2
    a, b = app.test_client(), app.test_client()
    login(a, "analyste", "user-pw")
    login(b, "admin", "admin-pw")
    a.get("/search")
    a.get("/search")
    assert a.get("/search").status_code == 429
    assert b.get("/search").status_code == 200
    assert any(k.startswith("ratelimit:analyste:") for k in s["redis"].data)


def test_search_cache_per_user_rg24():
    es, redis = RecordingES([hit(1)], total=1), FakeRedis()
    svc = SearchService(es, cache=redis, cache_ttl=60)
    c = SearchCriteria.from_mapping({"q": "declined"})
    first = svc.search(c, user="alice")
    second = svc.search(c, user="alice")
    assert first["cached"] is False and second["cached"] is True and len(es.calls) == 1
    assert svc.search(c, user="bob")["cached"] is False and len(es.calls) == 2  # never shared
    assert all(k.startswith("cache:search:") for k in redis.data)
    assert svc.cache_key(c, 0, 50, "alice") != svc.cache_key(c, 0, 50, "bob")


# -- alerts pages ------------------------------------------------------------------------------------
def test_any_user_can_acknowledge_and_resolve_rg17(env):
    app, s = env
    c = app.test_client()
    login(c, "analyste", "user-pw")
    assert c.get("/alerts").status_code == 200
    assert c.get("/alerts/a1").status_code == 200
    summary = c.get("/alerts/summary").json
    assert summary["open"] == 1 and summary["latest"][0]["id"] == "a1"
    assert summary["latest"][0]["severity"] == "critical"
    page = c.get("/alerts").data
    assert b'id="bell"' in page and b"bi-bell-fill" in page
    c.post("/alerts/a1/ack")
    assert s["alerts"].items["a1"]["status"] == "acknowledged"
    r = c.post("/alerts/a1/ack", headers={"Accept": "application/json"})
    assert r.status_code == 409
    c.post("/alerts/a1/comment", data={"text": "je regarde"})
    assert s["alerts"].items["a1"]["comments"][0]["user"] == "analyste"
    assert c.post("/alerts/a1/snooze", data={"duration": "1h"}).status_code == 302
    c.post("/alerts/a1/resolve")
    assert s["alerts"].items["a1"]["resolved_by"] == "analyste"
    assert c.get("/alerts/nope").status_code == 404


def test_admin_rule_crud_and_test(env):
    app, s = env
    c = app.test_client()
    login(c, "admin", "admin-pw")
    assert c.get("/admin/rules/new").status_code == 200
    assert c.get("/admin/rules/r0/edit").status_code == 200
    form = {"name": "Trop d'ERROR", "type": "threshold", "metric": "count", "window": "15m", "threshold": "100",
            "severity": "medium", "cooldown_min": "15", "query": '{"term": {"level": "ERROR"}}',
            "channels": ["slack"], "active": "on"}
    assert c.post("/admin/rules/new", data=form).status_code == 302
    assert any(r["name"] == "Trop d'ERROR" for r in s["rules"].all())
    bad = dict(form, name="x", query="{not json")
    r = c.post("/admin/rules/new", data=bad)
    assert r.status_code == 400 and "JSON invalide".encode() in r.data
    c.post("/admin/rules/r0/toggle")
    assert s["rules"].items["r0"]["active"] is False
    t = c.post("/admin/rules/r1/test", headers={"Accept": "application/json"})
    assert t.status_code == 200 and t.json["evaluations"] > 0 and "alerts" in t.json
    c.post("/admin/rules/r2/delete")
    assert "r2" not in s["rules"].items


# -- WebSocket ----------------------------------------------------------------------------------------
def test_websocket_requires_login_and_relays_alerts(env):
    from app.extensions import socketio
    from app.realtime import relay

    app, _ = env
    anonymous = socketio.test_client(app, flask_test_client=app.test_client())
    assert not anonymous.is_connected()

    c = app.test_client()
    login(c, "analyste", "user-pw")
    ws = socketio.test_client(app, flask_test_client=c)
    assert ws.is_connected()
    payload = {"event": "new", "alert": {"_id": "a9", "rule_name": "Pic", "severity": "critical"}}
    with app.app_context():
        relay(json.dumps(payload))
    received = [m for m in ws.get_received() if m["name"] == "new_alert"]
    assert received and received[0]["args"][0] == payload
    with app.app_context():
        assert relay("not json") is None
    ws.disconnect()
