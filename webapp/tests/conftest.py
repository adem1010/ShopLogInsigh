import sys
from pathlib import Path

import pytest

WEBAPP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEBAPP))
# scripts/ lives at the repo root locally and at /app/scripts in the container
for candidate in (WEBAPP.parent / "scripts", WEBAPP / "scripts"):
    if candidate.is_dir():
        sys.path.insert(0, str(candidate))
        break


class FakeStore:
    """In-memory stand-in for services.ingestion.FileStore."""

    def __init__(self):
        self.docs = {}

    def insert(self, doc):
        self.docs[doc["_id"]] = dict(doc)

    def get(self, file_id):
        d = self.docs.get(file_id)
        return dict(d) if d else None

    def update(self, file_id, **fields):
        self.docs[file_id].update(fields)

    def delete(self, file_id):
        self.docs.pop(file_id, None)

    def find_duplicate(self, sha256, exclude_id):
        for d in self.docs.values():
            if d["sha256"] == sha256 and d["_id"] != exclude_id and d["status"] in ("processing", "done"):
                return dict(d)
        return None

    def recent(self, limit=10):
        return sorted(self.docs.values(), key=lambda d: d["uploaded_at"], reverse=True)[:limit]

    def by_status(self, status):
        return [d for d in self.docs.values() if d["status"] == status]

    def status_counts(self):
        counts = {}
        for d in self.docs.values():
            counts[d["status"]] = counts.get(d["status"], 0) + 1
        return counts

    def search(self, status=None, date_from=None, date_to=None, sort="uploaded_at", order="desc", page=1, per_page=20):
        items = [d for d in self.docs.values() if not status or d["status"] == status]
        return items, len(items)


class FakeES:
    """count() returns successive (indexed, rejected) pairs from `sequence`."""

    def __init__(self, sequence=None):
        self.sequence = list(sequence or [(0, 0)])
        self.calls = 0

    def count(self, index, query, **_):
        pair = self.sequence[min(self.calls // 2, len(self.sequence) - 1)]
        value = pair[1] if index == "logs-errors" else pair[0]
        self.calls += 1
        return {"count": value}


class FakeUpload:
    """Mimics werkzeug FileStorage (filename + save())."""

    def __init__(self, filename, content: bytes):
        self.filename = filename
        self.content = content

    def save(self, dst):
        Path(dst).write_bytes(self.content)


@pytest.fixture
def store():
    return FakeStore()


@pytest.fixture
def samples(tmp_path_factory):
    import generate_logs

    out = tmp_path_factory.mktemp("samples")
    generate_logs.build_samples(out)
    return out
