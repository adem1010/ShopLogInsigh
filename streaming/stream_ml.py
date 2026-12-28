"""ShopLog Insight - real-time anomaly detection on the Kafka stream.

    Kafka `ecommerce-logs` --> tumbling windows (event time) --> Isolation Forest (ml/output/model_stream.joblib)
        --> Kafka `ml-scores`   one message per closed window (indexed in ES `ml-scores-*` by Logstash)
        --> MongoDB `alerts` + Redis `alerts:new`  when the window is abnormal (bell + /alerts in the webapp)

The model is trained by train_stream_model.py on windows of the simulated traffic, built with the
same code (features.Window) as here, so training and serving features are identical. It assumes
STREAM_WINDOW_SECONDS x STREAM_RATE ~ 15 events per window (the default 15 s x 1 event/s); if you
change the producer rate or the window, retrain with the matching --rate / --window.
MODEL_PATH=/model/model.joblib uses the batch model of ml/detect_anomalies.py instead.

Windows are closed when wall clock > end + STREAM_GRACE_SECONDS; events arriving later are counted
as `late` and dropped. Offsets are committed after each closed window has been published to Kafka
(a crash loses at most the window in progress, acceptable for monitoring).
"""
from __future__ import annotations

import json
import logging
import os
import signal
import time
from datetime import datetime, timedelta, timezone

from features import Scorer, Window, parse_ts

log = logging.getLogger("stream.ml")
RULE_ID = "ml-isolation-forest"
RULE_NAME = "Anomalie détectée par le modèle ML (temps réel)"


class AlertSink:
    """Opens / updates one alert per anomaly episode, like the alert-worker (RG-13: one open alert per rule)."""

    def __init__(self, mongo_uri: str, mongo_db: str, redis_url: str, channel: str, critical_score: float):
        import redis
        from pymongo import MongoClient
        from alert_worker.store import AlertStore
        self.alerts = AlertStore(MongoClient(mongo_uri, tz_aware=True, serverSelectionTimeoutMS=5000)[mongo_db]["alerts"])
        self.redis = redis.Redis.from_url(redis_url, socket_timeout=5)
        self.channel = channel
        self.critical_score = critical_score

    def raise_alert(self, doc: dict, now: datetime) -> str:
        from alert_worker.engine import public_alert
        severity = "critical" if doc["score_anomalie"] >= self.critical_score else "high"
        condition = (f"score {doc['score_anomalie']:.3f} > seuil {doc['seuil']:.3f} sur la fenêtre "
                     f"{doc['debut_fenetre'][11:19]} ({doc['explication']})")
        groups = [{"key": k, "value": round(doc[k], 3) if isinstance(doc[k], float) else doc[k]}
                  for k in ("nb_logs", "taux_echec", "nb_erreurs", "temps_reponse_moyen", "nb_fraudes")]
        current = self.alerts.find_open(RULE_ID)
        if current:
            self.alerts.update(current["_id"], set_fields={"last_value": doc["score_anomalie"], "last_seen_at": now,
                                                           "condition": condition, "groups": groups},
                               inc={"occurrences": 1})
            return "updated"
        alert = {
            "rule_id": RULE_ID, "rule_name": RULE_NAME, "source": "ml-stream",
            "description": "Fenêtre de trafic jugée anormale par l'Isolation Forest appliqué au flux Kafka "
                           "(volume, taux d'échec, erreurs, latence, fraudes, utilisateurs).",
            "severity": severity, "initial_severity": severity, "status": "open", "escalation_level": 1,
            "value": doc["score_anomalie"], "last_value": doc["score_anomalie"], "threshold": doc["seuil"],
            "condition": condition, "groups": groups, "window": f"{doc['duree_s']}s", "occurrences": 1,
            "created_at": now, "last_seen_at": now, "snoozed_until": None, "channels": [],
            "search_args": {"range": "15m"}, "comments": [], "notifications": [],
        }
        alert["_id"] = self.alerts.insert(alert)
        try:
            self.redis.publish(self.channel, json.dumps({"event": "new", "alert": public_alert(alert)}, default=str))
        except Exception as exc:  # noqa: BLE001 - the alert is stored anyway
            log.error("redis publish failed: %s", exc)
        return "new"


class Detector:
    def __init__(self, scorer: Scorer, window_s: int, grace_s: int, emit, alert_sink=None):
        self.scorer, self.window_s, self.grace_s = scorer, window_s, grace_s
        self.emit = emit                  # callable(dict) -> None
        self.alert_sink = alert_sink
        self.windows: dict[int, Window] = {}
        self.closed_until = 0             # epoch second: windows starting before it are closed
        self.started_at = None            # windows starting before the first event are partial
        self.stats = {"events": 0, "late": 0, "invalid": 0, "windows": 0, "anomalies": 0, "partial": 0}

    def add(self, ev: dict) -> None:
        ts = parse_ts(ev.get("@timestamp"))
        if ts is None:
            self.stats["invalid"] += 1
            return
        key = int(ts.timestamp()) // self.window_s * self.window_s
        if self.started_at is None:
            self.started_at = ts.timestamp()
        if key < self.closed_until:
            self.stats["late"] += 1
            return
        if key not in self.windows:
            self.windows[key] = Window(datetime.fromtimestamp(key, timezone.utc))
        self.windows[key].add(ev)
        self.stats["events"] += 1

    def close_ready(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        if self.started_at is not None:
            # a window without any event (e.g. outage) must be scored too: create the missing ones
            first = self.closed_until or int(self.started_at) // self.window_s * self.window_s
            for key in range(first, int(now) - self.window_s - self.grace_s + 1, self.window_s):
                if key not in self.windows:
                    self.windows[key] = Window(datetime.fromtimestamp(key, timezone.utc))
        out = []
        for key in sorted(k for k in self.windows if k + self.window_s + self.grace_s <= now):
            w = self.windows.pop(key)
            self.closed_until = max(self.closed_until, key + self.window_s)
            if key < self.started_at:     # consumption started mid-window: incomplete, not scored
                self.stats["partial"] += 1
                log.info("partial window %s skipped (%d events)", w.start.isoformat(), w.nb_logs)
                continue
            out.append(self._close(w))
        return out

    def _close(self, w: Window) -> dict:
        feats = w.features(self.scorer.fill_failure_rate, self.scorer.fill_response_time)
        score, abnormal, why = self.scorer.score(feats)
        doc = {"@timestamp": w.start.isoformat(), "debut_fenetre": w.start.isoformat(),
               "fin_fenetre": (w.start + timedelta(seconds=self.window_s)).isoformat(),
               "duree_s": self.window_s, **feats, "score_anomalie": round(score, 4),
               "seuil": round(self.scorer.threshold, 4), "anomalie": int(abnormal),
               "explication": why if abnormal else "", "modele": "isolation_forest"}
        self.stats["windows"] += 1
        self.emit(doc)
        if abnormal:
            self.stats["anomalies"] += 1
            log.warning("ANOMALY %s score=%.3f logs=%d taux_echec=%.2f (%s)", doc["debut_fenetre"], score,
                        feats["nb_logs"], feats["taux_echec"], why)
            if self.alert_sink:
                try:
                    self.alert_sink.raise_alert(doc, datetime.now(timezone.utc))
                except Exception as exc:  # noqa: BLE001 - keep scoring even if Mongo is down
                    log.error("alert failed: %s", exc)
        else:
            log.info("window %s logs=%d score=%.3f", doc["debut_fenetre"][11:19], feats["nb_logs"], score)
        return doc


def main() -> int:
    e = os.environ.get
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from confluent_kafka import Consumer, Producer

    bootstrap = e("KAFKA_BOOTSTRAP", "localhost:9094")
    topic_in, topic_out = e("KAFKA_TOPIC_LOGS", "ecommerce-logs"), e("KAFKA_TOPIC_SCORES", "ml-scores")
    scorer = Scorer.load(e("MODEL_PATH", "/model/model_stream.joblib"))
    log.info("model loaded: threshold=%.4f fill_taux_echec=%.3f fill_temps=%.1f",
             scorer.threshold, scorer.fill_failure_rate, scorer.fill_response_time)

    producer = Producer({"bootstrap.servers": bootstrap, "client.id": "shoplog-stream-ml", "acks": "all"})
    consumer = Consumer({"bootstrap.servers": bootstrap, "group.id": e("KAFKA_GROUP_ML", "shoplog-stream-ml"),
                         "auto.offset.reset": "latest", "enable.auto.commit": False})
    consumer.subscribe([topic_in])

    sink = None
    if e("ML_ALERTS_ENABLED", "true").lower() == "true":
        sink = AlertSink(e("MONGO_URI", "mongodb://localhost:27017"), e("MONGO_DB", "shoplog"),
                         e("REDIS_URL", "redis://localhost:6379/0"), e("ALERTS_REDIS_CHANNEL", "alerts:new"),
                         float(e("ML_CRITICAL_SCORE", "0.70")))

    def emit(doc: dict) -> None:
        producer.produce(topic_out, key=doc["debut_fenetre"], value=json.dumps(doc, ensure_ascii=False))

    det = Detector(scorer, int(e("STREAM_WINDOW_SECONDS", "15")), int(e("STREAM_GRACE_SECONDS", "3")), emit, sink)

    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    last_stats = time.time()
    while not stop:
        for msg in consumer.consume(num_messages=500, timeout=0.5):
            if msg.error():
                log.error("kafka: %s", msg.error())
                continue
            try:
                det.add(json.loads(msg.value()))
            except ValueError:
                det.stats["invalid"] += 1
        if det.close_ready():
            producer.flush(5)
            try:
                consumer.commit(asynchronous=False)
            except Exception as exc:  # noqa: BLE001 - e.g. nothing consumed yet
                log.debug("commit skipped: %s", exc)
        producer.poll(0)
        if time.time() - last_stats >= 60:
            last_stats = time.time()
            log.info("stats %s", det.stats)
    consumer.close()
    producer.flush(5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
