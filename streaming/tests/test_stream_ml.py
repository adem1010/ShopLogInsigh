"""Unit tests of the streaming ML (no Kafka / Mongo needed).

    docker compose run --rm --no-deps -v "$PWD/ml/output:/model:ro" stream-ml python -m pytest -q tests
"""
import os
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from features import Scorer, Window  # noqa: E402
from stream_ml import Detector  # noqa: E402
from producer import make_event  # noqa: E402
from generate_logs import Generator  # noqa: E402

MODEL = os.environ.get("MODEL_PATH", "/model/model_stream.joblib")
if not Path(MODEL).exists():
    MODEL = str(Path(__file__).resolve().parents[2] / "ml" / "output" / "model_stream.joblib")
T0 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)


def tx(status, user="U1", sec=0):
    return {"@timestamp": T0.replace(second=sec).isoformat(), "level": "ERROR" if status == "failed" else "INFO",
            "log_type": "transaction", "status": status, "user_id": user}


def test_window_features_follow_training_definitions():
    w = Window(T0)
    for i in range(8):
        w.add(tx("failed" if i < 2 else "success", user=f"U{i % 3}"))
    w.add(tx("refunded"))                                   # RG-09: not an attempt
    w.add({"log_type": "performance", "level": "INFO", "response_time_ms": 300.0})
    w.add({"log_type": "fraud", "level": "CRITICAL", "user_id": "U9"})
    f = w.features(fill_failure_rate=0.05, fill_response_time=200.0)
    assert f["nb_logs"] == 11 and f["nb_transactions"] == 9 and f["tentatives"] == 8
    assert f["taux_echec"] == pytest.approx(2 / 8) and f["alerte_regle"] == 1
    assert f["nb_erreurs"] == 3 and f["nb_fraudes"] == 1 and f["utilisateurs"] == 4
    assert f["temps_reponse_moyen"] == 300.0


def test_small_windows_use_fill_values():
    w = Window(T0)
    w.add(tx("failed"))
    f = w.features(fill_failure_rate=0.05, fill_response_time=200.0)
    assert f["taux_echec"] == 0.05 and f["temps_reponse_moyen"] == 200.0 and f["alerte_regle"] == 0


@pytest.fixture(scope="module")
def scorer():
    if not Path(MODEL).exists():
        pytest.skip("model_stream.joblib not found (run train_stream_model.py first)")
    return Scorer.load(MODEL)


def _window(gen, n, incident=None):
    w = Window(T0)
    for _ in range(n):
        w.add(make_event(gen, 0.05, incident))
    return w


def _feats(scorer, w):
    return w.features(scorer.fill_failure_rate, scorer.fill_response_time)


def test_model_separates_normal_traffic_from_payment_incident(scorer):
    gen = Generator(seed=1)
    normal = [scorer.score(_feats(scorer, _window(gen, 15)))[1] for _ in range(40)]
    assert sum(normal) <= 2                                  # few false positives (contamination 1 %)
    score, abnormal, why = scorer.score(_feats(scorer, _window(gen, 150, "payment")))
    assert abnormal and score > scorer.threshold and why


@pytest.mark.parametrize("kind,n", [("fraud", 60), ("slow-api", 45), ("outage", 0)])
def test_model_detects_other_incident_types(scorer, kind, n):
    gen = Generator(seed=2)
    assert scorer.score(_feats(scorer, _window(gen, n, kind)))[1]


def test_detector_closes_windows_and_drops_late_events(scorer):
    out = []
    det = Detector(scorer, window_s=15, grace_s=3, emit=out.append)
    base = int(T0.timestamp())
    det.add(tx("success", sec=0) | {"@timestamp": "2026-12-11T09:59:59+00:00"})  # partial first window
    for s in range(0, 30):
        det.add(tx("success", sec=s))
    assert det.close_ready(now=base + 3) == [] and det.stats["partial"] == 1   # skipped, not emitted
    assert det.close_ready(now=base + 15 + 2) == []          # still within the grace period
    docs = det.close_ready(now=base + 15 + 3)
    assert len(docs) == 1 and docs[0]["nb_logs"] == 15 and out == docs
    det.add(tx("success", sec=1))                            # belongs to a closed window
    assert det.stats["late"] == 1
    docs = det.close_ready(now=base + 63)                    # 10:00:15 + 10:00:30, 10:00:45 empty (outage)
    assert [d["nb_logs"] for d in docs] == [15, 0, 0] and det.windows == {}
