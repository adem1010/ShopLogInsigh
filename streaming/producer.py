"""ShopLog Insight - real-time e-commerce traffic simulator, published on Kafka.

Every event is a JSON log (same schema as scripts/generate_logs.py) sent to the topic
KAFKA_TOPIC_LOGS (default `ecommerce-logs`), keyed by service, with the current timestamp.

Normal traffic: ~STREAM_RATE events/s (Poisson). Every INCIDENT_EVERY_SECONDS seconds an incident of
INCIDENT_DURATION_SECONDS is injected, cycling through INCIDENT_TYPES (0 = no incident):
  payment   x10 traffic, payments only, 30 % refused (like the `payment-spike` scenario)
  fraud     x4 traffic, fraud detections + refused payments from a single IP
  slow-api  x3 traffic, /api/checkout answering in 2.5 - 3.6 s
  outage    traffic drops to 5 %, the remaining requests fail with HTTP 503

    python producer.py                       # run forever
    python producer.py --duration 60         # one minute then stop
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))   # local run
sys.path.insert(0, "/app/scripts")                                            # container
from generate_logs import Generator  # noqa: E402

log = logging.getLogger("stream.producer")
WEIGHTS = {"transaction": 30, "error": 15, "user_activity": 35, "performance": 15, "fraud": 5}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


INCIDENT_RATE = {"payment": 10.0, "fraud": 4.0, "slow-api": 3.0, "outage": 0.05}


def make_event(gen: Generator, failure_rate: float, incident: str | None = None) -> dict:
    ts = now_iso()
    if incident == "payment":
        status = "failed" if gen.rng.random() < 0.30 else "success"
        return gen.transaction(ts, status, "payment-service")
    if incident == "fraud":
        ip = gen.ips[0]                                   # one attacking IP for the whole incident
        if gen.rng.random() < 0.5:
            r = gen.fraud(ts)
            r.update(client_ip=ip, message=f"Suspicious activity from {ip}: {r['reason']} (score {r['risk_score']})")
            return r
        r = gen.transaction(ts, "failed", "payment-service")
        r["client_ip"] = ip
        return r
    if incident == "slow-api" and gen.rng.random() < 0.6:
        r = gen.performance(ts)
        rt = round(gen.rng.uniform(2500, 3600), 1)
        r.update(endpoint="/api/checkout", service="api-gateway", response_time_ms=rt, db_latency_ms=round(rt * 0.4, 1),
                 level="WARNING", message=f"/api/checkout answered in {rt} ms")
        return r
    if incident == "outage":
        r = gen.error(ts)
        r.update(http_status=503, error_code="E503_UNAVAILABLE", level="CRITICAL", service="api-gateway",
                 message=f"Service unavailable: {r['endpoint']}")
        return r
    t = gen.rng.choices(list(WEIGHTS), weights=list(WEIGHTS.values()))[0]
    if t == "transaction":
        r = gen.rng.random()
        status = "refunded" if r < gen.refund_rate else ("failed" if r < gen.refund_rate + failure_rate else "success")
        return gen.transaction(ts, status)
    return getattr(gen, t)(ts)


def poisson(rng: random.Random, lam: float) -> int:
    """Number of events in one tick (Knuth; lam is small)."""
    limit, k, p = pow(2.718281828459045, -lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= limit:
            return k
        k += 1


def main(argv=None) -> int:
    e = os.environ.get
    ap = argparse.ArgumentParser()
    ap.add_argument("--bootstrap", default=e("KAFKA_BOOTSTRAP", "localhost:9094"))
    ap.add_argument("--topic", default=e("KAFKA_TOPIC_LOGS", "ecommerce-logs"))
    ap.add_argument("--rate", type=float, default=float(e("STREAM_RATE", "1.0")), help="events/s, normal traffic")
    ap.add_argument("--failure-rate", type=float, default=float(e("STREAM_FAILURE_RATE", "0.05")))
    ap.add_argument("--incident-every", type=float, default=float(e("INCIDENT_EVERY_SECONDS", "180")))
    ap.add_argument("--incident-duration", type=float, default=float(e("INCIDENT_DURATION_SECONDS", "20")))
    ap.add_argument("--incident-types", default=e("INCIDENT_TYPES", "payment,fraud,slow-api,outage"),
                    help="comma-separated, used in turn: " + ",".join(INCIDENT_RATE))
    ap.add_argument("--duration", type=float, default=0, help="seconds, 0 = forever")
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args(argv)
    kinds = [k.strip() for k in args.incident_types.split(",") if k.strip()]
    unknown = set(kinds) - set(INCIDENT_RATE)
    if unknown:
        ap.error(f"unknown incident types: {', '.join(sorted(unknown))}")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    from confluent_kafka import Producer
    producer = Producer({"bootstrap.servers": args.bootstrap, "client.id": "shoplog-producer",
                         "acks": "all", "enable.idempotence": True, "linger.ms": 50,
                         "compression.type": "lz4"})
    gen = Generator(seed=args.seed if args.seed is not None else random.randrange(1 << 30))

    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    errors = 0

    def on_delivery(err, _msg):
        nonlocal errors
        if err:
            errors += 1
            log.error("delivery failed: %s", err)

    tick = 0.1
    started = time.monotonic()
    sent = last_report = 0
    current = None
    while not stop and (not args.duration or time.monotonic() - started < args.duration):
        elapsed = time.monotonic() - started
        kind = None
        if args.incident_every and kinds and elapsed >= args.incident_every and \
                (elapsed % args.incident_every) < args.incident_duration:
            kind = kinds[(int(elapsed // args.incident_every) - 1) % len(kinds)]
        if kind != current:
            log.warning("incident %s", f"STARTED: {kind}" if kind else f"ended: {current}")
            current = kind
        lam = args.rate * tick * (INCIDENT_RATE[kind] if kind else 1)
        for _ in range(poisson(gen.rng, lam)):
            ev = make_event(gen, args.failure_rate, kind)
            producer.produce(args.topic, key=ev["service"], value=json.dumps(ev, ensure_ascii=False),
                             on_delivery=on_delivery)
            sent += 1
        producer.poll(0)
        if elapsed - last_report >= 30:
            last_report = elapsed
            log.info("sent=%d delivery_errors=%d", sent, errors)
        time.sleep(tick)
    producer.flush(10)
    log.info("stopped, sent=%d delivery_errors=%d", sent, errors)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
