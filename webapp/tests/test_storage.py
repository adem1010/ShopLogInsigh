from datetime import datetime, timezone

import pytest

from app.services.storage import StorageService, bars, day_series

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def test_day_series_fills_missing_days():
    s = day_series({"2026-12-14": 10, "2026-12-12": 5, "2026-11-01": 99}, NOW, days=3)
    assert [d["day"] for d in s] == ["2026-12-12", "2026-12-13", "2026-12-14"]
    assert [d["count"] for d in s] == [5, 0, 10]          # out-of-window day ignored
    assert [d["height"] for d in s] == [50.0, 0, 100.0]
    assert s[0]["label"] == "12/12"


def test_bars_order_share_and_width():
    rows = bars({"ERROR": 10, "INFO": 30, "zzz": 60}, ["INFO", "ERROR"], {"INFO": "Info"})
    assert [r["key"] for r in rows] == ["INFO", "ERROR", "zzz"]   # known order first, unknown after
    assert rows[0]["label"] == "Info" and rows[0]["pct"] == 30.0
    assert rows[2]["width"] == 100.0 and rows[1]["width"] == pytest.approx(16.7)
    assert bars({}) == []


class _BrokenES:
    @property
    def cat(self):
        raise ConnectionError("down")


class _FakeMongo:
    def list_collection_names(self):
        raise ConnectionError("down")


def test_one_backend_down_does_not_hide_the_other():
    out = StorageService(_BrokenES(), _FakeMongo()).overview(NOW)
    assert "indisponible" in out["es"]["error"] and "indisponible" in out["mongo"]["error"]


class _FakeStorage:
    def overview(self):
        lvl = bars({"INFO": 90, "ERROR": 10}, ["INFO", "ERROR"])
        return {
            "es": {"logs": 100, "bytes": 2048, "rejected": 3, "ml_scores": 7,
                   "per_day": day_series({"2026-12-14": 4}, NOW), "levels": lvl,
                   "sources": bars({"files": 60, "kafka": 40}),
                   "families": [{"name": "logs-ecommerce-*", "role": "Logs", "indices": 2, "docs": 100, "bytes": 2048}]},
            "mongo": {"error": "ConnectionError: indisponible"},
        }


def test_storage_page_renders(tmp_path):
    pytest.importorskip("flask")
    from app import create_app
    app = create_app({"TESTING": True, "LOGIN_DISABLED": True, "CONNECT_BACKENDS": False,
                      "SOCKETIO_ASYNC_MODE": "threading", "UPLOAD_DIR": str(tmp_path)},
                     services={"storage": _FakeStorage(), "health": lambda: {}})
    html = app.test_client().get("/storage").get_data(as_text=True)
    assert "Elasticsearch" in html and "logs-ecommerce-*" in html and "2,0 Ko" in html
    assert "MongoDB ConnectionError: indisponible" in html   # Mongo down, ES panel still there
    assert 'href="/storage"' in html                           # nav link
