import pytest

from app.services.ingestion import IngestionService, UploadRejected, WorkflowError
from tests.conftest import FakeES, FakeUpload


class Clock:
    def __init__(self):
        self.t = 0.0

    def sleep(self, s):
        self.t += s

    def monotonic(self):
        return self.t


def make_service(store, tmp_path, es=None, timeout=30, max_bytes=10 * 1024 * 1024):
    clock = Clock()
    spawned = []
    svc = IngestionService(store, es or FakeES(), str(tmp_path), max_bytes=max_bytes, timeout=timeout,
                           poll_interval=1, stable_polls=2, spawn=lambda fn, *a: spawned.append((fn, a)),
                           sleep=clock.sleep, monotonic=clock.monotonic)
    return svc, spawned, clock


def upload(svc, samples, name):
    return svc.handle_upload(FakeUpload(name, (samples / name).read_bytes()))


def test_upload_valid_then_confirm(store, samples, tmp_path):
    svc, spawned, _ = make_service(store, tmp_path)
    doc = upload(svc, samples, "mixed_95_5.csv")
    assert doc["status"] == "validated"
    assert (doc["total_rows"], doc["expected_valid"], doc["expected_invalid"]) == (100, 95, 5)
    assert doc["duplicate_of"] is None
    assert len(doc["sha256"]) == 64
    assert (tmp_path / ".staging" / f"{doc['_id']}.raw").exists()

    confirmed = svc.confirm(doc["_id"])
    assert confirmed["status"] == "processing"
    assert (tmp_path / f"{doc['_id']}.csv").exists()
    assert not (tmp_path / ".staging" / f"{doc['_id']}.raw").exists()
    assert spawned and spawned[0][1] == (doc["_id"],)


def test_malformed_json_recorded_as_error(store, samples, tmp_path):
    svc, _, _ = make_service(store, tmp_path)
    with pytest.raises(UploadRejected) as exc:
        upload(svc, samples, "malformed.json")
    file_id = exc.value.doc["_id"]
    assert store.get(file_id)["status"] == "error"
    assert store.get(file_id)["error"] == "JSON malformé"
    assert not list(tmp_path.glob("*.json"))  # nothing handed to Logstash (T-02)


def test_extension_and_size_refused(store, tmp_path):
    svc, _, _ = make_service(store, tmp_path, max_bytes=10)
    with pytest.raises(UploadRejected, match="non autorisée"):
        svc.handle_upload(FakeUpload("x.exe", b"MZ"))
    with pytest.raises(UploadRejected, match="volumineux"):
        svc.handle_upload(FakeUpload("x.csv", b"@timestamp,level,service\n" * 3))
    assert all(d["status"] == "error" for d in store.docs.values())


def test_duplicate_requires_force(store, samples, tmp_path):
    svc, _, _ = make_service(store, tmp_path)
    first = upload(svc, samples, "orders_valid.csv")
    svc.confirm(first["_id"])

    second = upload(svc, samples, "orders_valid.csv")
    assert second["duplicate_of"]["file_id"] == first["_id"]
    with pytest.raises(WorkflowError) as exc:
        svc.confirm(second["_id"])
    assert exc.value.http_status == 409
    assert svc.confirm(second["_id"], force=True)["status"] == "processing"


def test_confirm_twice_conflicts(store, samples, tmp_path):
    svc, _, _ = make_service(store, tmp_path)
    doc = upload(svc, samples, "payments_180_18.json")
    svc.confirm(doc["_id"])
    with pytest.raises(WorkflowError) as exc:
        svc.confirm(doc["_id"])
    assert exc.value.http_status == 409
    with pytest.raises(WorkflowError) as exc:
        svc.confirm("unknown")
    assert exc.value.http_status == 404


def test_cancel(store, samples, tmp_path):
    svc, _, _ = make_service(store, tmp_path)
    doc = upload(svc, samples, "payments_180_18.json")
    svc.cancel(doc["_id"])
    assert store.get(doc["_id"]) is None
    assert not (tmp_path / ".staging" / f"{doc['_id']}.raw").exists()


def test_track_done_only_when_counts_complete_and_stable(store, samples, tmp_path):
    es = FakeES([(0, 0), (40, 2), (95, 5)])
    svc, _, clock = make_service(store, tmp_path, es=es)
    doc = upload(svc, samples, "mixed_95_5.csv")
    svc.confirm(doc["_id"])
    assert svc.track(doc["_id"]) == "done"
    final = store.get(doc["_id"])
    assert (final["status"], final["indexed_count"], final["rejected_count"]) == ("done", 95, 5)
    assert clock.t == 2  # 3 polls, 1 s apart: done as soon as counts match exactly


def test_track_timeout_sets_error(store, samples, tmp_path):
    es = FakeES([(10, 0)])
    svc, _, _ = make_service(store, tmp_path, es=es, timeout=5)
    doc = upload(svc, samples, "mixed_95_5.csv")
    svc.confirm(doc["_id"])
    assert svc.track(doc["_id"]) == "error"
    final = store.get(doc["_id"])
    assert final["status"] == "error" and "10/100" in final["error"]


def test_track_survives_es_errors(store, samples, tmp_path):
    class FlakyES(FakeES):
        def count(self, index, query, **kw):
            if self.calls < 2:
                self.calls += 1
                raise ConnectionError("es down")
            return super().count(index, query, **kw)

    svc, _, _ = make_service(store, tmp_path, es=FlakyES([(180, 0)]))
    doc = upload(svc, samples, "payments_180_18.json")
    svc.confirm(doc["_id"])
    assert svc.track(doc["_id"]) == "done"


def test_resume_pending(store, samples, tmp_path):
    svc, spawned, _ = make_service(store, tmp_path)
    doc = upload(svc, samples, "payments_180_18.json")
    svc.confirm(doc["_id"])
    spawned.clear()
    assert svc.resume_pending() == 1
    assert spawned[0][1] == (doc["_id"],)


def test_track_more_than_expected_needs_stability(store, samples, tmp_path):
    es = FakeES([(96, 5), (96, 5)])
    svc, _, clock = make_service(store, tmp_path, es=es)
    doc = upload(svc, samples, "mixed_95_5.csv")
    svc.confirm(doc["_id"])
    assert svc.track(doc["_id"]) == "done"
    assert clock.t == 1
