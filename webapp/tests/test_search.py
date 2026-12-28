from datetime import datetime, timezone

import pytest
from werkzeug.datastructures import MultiDict

from app.services.search import CriteriaError, SearchCriteria, SearchService

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)


class RecordingES:
    """Returns canned hits and keeps the last search() kwargs."""

    def __init__(self, hits=None, total=None, pages=None):
        self.hits = hits or []
        self.total = len(self.hits) if total is None else total
        self.pages = pages        # list of hit lists for search_after paging
        self.calls = []

    def search(self, **kw):
        self.calls.append(kw)
        if "pit" in kw:
            page = self.pages.pop(0) if self.pages else []
            return {"hits": {"hits": page}, "pit_id": "pit-2"}
        if kw.get("size") == 0:
            return {"hits": {"total": {"value": self.total}}, "aggregations": {
                "level": {"buckets": [{"key": "ERROR", "doc_count": 3}]},
                "service": {"buckets": [{"key": "payment-service", "doc_count": 5}]},
                "log_type": {"buckets": []}, "today": {"doc_count": 2}}}
        return {"took": 4, "hits": {"total": {"value": self.total}, "hits": self.hits}}

    def open_point_in_time(self, **kw):
        return {"id": "pit-1"}

    def close_point_in_time(self, **kw):
        self.closed = kw["id"]


def hit(i, **src):
    return {"_id": f"id{i}", "_index": "logs-ecommerce-2026.11.26", "sort": [i],
            "_source": {"@timestamp": "2026-11-26T10:00:00Z", "level": "ERROR", "service": "payment-service",
                        "message": f"msg {i}", **src}}


# -- criteria ----------------------------------------------------------------------------
def test_from_multidict_lists_and_csv_values():
    c = SearchCriteria.from_mapping(MultiDict([("level", "error"), ("level", "CRITICAL,ERROR"),
                                               ("service", "payment-service"), ("q", "  declined ")]))
    assert c.level == ["ERROR", "CRITICAL"]
    assert c.service == ["payment-service"] and c.q == "declined"


def test_end_before_start_is_refused_rg18():
    with pytest.raises(CriteriaError, match="antérieure"):
        SearchCriteria.from_mapping({"start": "2026-11-26T10:00:00Z", "end": "2026-11-26T09:00:00Z"})


@pytest.mark.parametrize("args", [{"level": "LOUD"}, {"log_type": "nope"}, {"range": "3y"},
                                  {"sort": "amount"}, {"order": "up"}, {"start": "yesterday"}])
def test_invalid_criteria(args):
    with pytest.raises(CriteriaError):
        SearchCriteria.from_mapping(args)


def test_naive_dates_are_utc():
    c = SearchCriteria.from_mapping({"start": "2026-11-26T10:00"})
    assert c.start == datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc)


def test_query_match_all_when_empty():
    assert SearchCriteria().to_query() == {"match_all": {}}


def test_query_dsl_t04_shape():
    c = SearchCriteria.from_mapping({"service": "payment-service", "level": "ERROR", "range": "24h", "q": "declined"})
    q = c.to_query(NOW)["bool"]
    exact, stem, fuzzy = [s["multi_match"] for s in q["must"][0]["bool"]["should"]]
    assert exact["query"] == stem["query"] == fuzzy["query"] == "declined"
    assert "fuzziness" not in exact and exact["boost"] > stem["boost"]
    assert all(f.split("^")[0].endswith(".stem") for f in stem["fields"])
    assert fuzzy["fuzziness"] == "AUTO"
    assert {"terms": {"service": ["payment-service"]}} in q["filter"]
    assert {"terms": {"level": ["ERROR"]}} in q["filter"]
    rng = [f for f in q["filter"] if "range" in f][0]["range"]["@timestamp"]
    assert rng["gte"] == "2026-11-25T12:00:00Z" and rng["lte"] == "2026-11-26T12:00:00Z"


def test_sort_has_tiebreak():
    assert SearchCriteria(sort="level", order="asc").to_sort()[0] == {"level": {"order": "asc", "unmapped_type": "keyword"}}
    assert len(SearchCriteria(sort="level").to_sort()) == 2
    assert SearchCriteria(sort="message").to_sort()[0].keys() == {"message.raw"}


def test_round_trip_query_args():
    c = SearchCriteria.from_mapping({"q": "x", "level": ["ERROR"], "start": "2026-11-26T10:00:00Z", "sort": "service"})
    again = SearchCriteria.from_mapping(c.to_query_args())
    assert again == c
    assert "order" not in c.to_query_args()  # default omitted
    assert "x" in c.summary() and "level=ERROR" in c.summary()


# -- service -------------------------------------------------------------------------------
def test_search_paging_and_total():
    es = RecordingES([hit(1), hit(2)], total=120)
    r = SearchService(es).search(SearchCriteria(), page=3)
    call = es.calls[-1]
    assert call["from_"] == 100 and call["size"] == 50 and call["track_total_hits"] is True
    assert (r["total"], r["page"], r["pages"]) == (120, 3, 3)
    assert r["hits"][0]["_id"] == "id1" and r["hits"][0]["message"] == "msg 1"


def test_search_beyond_window_refused():
    with pytest.raises(CriteriaError):
        SearchService(RecordingES()).search(SearchCriteria(), offset=9990, size=50)


def test_get_by_id():
    es = RecordingES([hit(7)])
    assert SearchService(es).get("id7")["_id"] == "id7"
    assert es.calls[-1]["query"] == {"ids": {"values": ["id7"]}}
    assert SearchService(RecordingES([])).get("nope") is None


def test_facets_and_stats():
    svc = SearchService(RecordingES(total=9))
    f = svc.facets()
    assert f["service"] == ["payment-service"] and f["level"][0] == "DEBUG"
    s = svc.stats(NOW)
    assert s["total_logs"] == 9 and s["logs_today"] == 2 and s["by_level"] == {"ERROR": 3}


def test_export_uses_same_query_and_pages_with_search_after():
    es = RecordingES(pages=[[hit(1), hit(2)], [hit(3)], []])
    c = SearchCriteria.from_mapping({"service": "payment-service", "level": "ERROR", "range": "24h"})
    lines = list(SearchService(es).export_csv(c, batch=2, now=NOW))
    assert lines[0].startswith("@timestamp,level,service")
    assert len(lines) == 4  # header + 3 rows
    pit_calls = [k for k in es.calls if "pit" in k]
    assert all(k["query"] == c.to_query(NOW) for k in pit_calls)
    assert pit_calls[1]["search_after"] == [2]
    assert pit_calls[0]["sort"][:-1] == c.to_sort()
    assert es.closed == "pit-2"


def test_export_respects_max_rows():
    es = RecordingES(pages=[[hit(1), hit(2)], [hit(3), hit(4)]])
    rows = list(SearchService(es).iter_export(SearchCriteria(), batch=2, max_rows=3, now=NOW))
    assert len(rows) == 3


def test_relevance_is_default_sort_with_text_only():
    assert SearchCriteria.from_mapping({"q": "failed"}).sort == "_score"
    assert SearchCriteria.from_mapping({}).sort == "@timestamp"
    assert SearchCriteria.from_mapping({"q": "failed", "sort": "@timestamp"}).sort == "@timestamp"


def test_relevance_sort_and_query_args():
    c = SearchCriteria.from_mapping({"q": "failed"})
    assert c.to_sort() == [{"_score": {"order": "desc"}}, {"@timestamp": {"order": "desc"}}]
    assert "sort" not in c.to_query_args()  # relevance is the default with a text
    by_date = SearchCriteria.from_mapping({"q": "failed", "sort": "@timestamp"})
    assert by_date.to_query_args()["sort"] == "@timestamp"  # must survive the round trip
    assert SearchCriteria.from_mapping(by_date.to_query_args()) == by_date
