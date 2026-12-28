#!/usr/bin/env python3
"""ShopLog Insight - synthetic e-commerce log generator.

Examples
--------
  # 1 000 transactions as CSV, reproducible
  python scripts/generate_logs.py --count 1000 --log-types transaction --format csv \
      --seed 1 --output data/samples/orders_valid.csv

  # mixed log types as JSON lines, 30 % payment failures (alerting demo)
  python scripts/generate_logs.py --count 500 --format json --payment-failure-rate 0.3

  # (re)build every demo file of data/samples/
  python scripts/generate_logs.py --samples data/samples

Totals are reproducible for a given --seed: the number of failed payments is
exactly round(rate * payment attempts). Faker is used for cosmetic values when
it is installed; otherwise a small built-in fallback is used (totals are
identical either way).
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOG_TYPES = ["transaction", "error", "user_activity", "performance", "fraud"]
LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# Column order of the generated CSV files (user-facing format).
CSV_FIELDS = [
    "@timestamp", "level", "service", "log_type", "message", "trace_id",
    "order_id", "user_id", "amount", "payment_method", "status",
    "http_status", "endpoint", "product_id", "error_code",
    "session_id", "event", "client_ip",
    "response_time_ms", "db_latency_ms",
    "reason", "risk_score",
]

ENDPOINTS = ["/api/orders", "/api/checkout", "/api/products", "/api/cart", "/api/search", "/api/users"]
PAYMENT_METHODS = ["card", "paypal", "apple_pay", "bank_transfer"]
FRAUD_REASONS = ["velocity_check", "ip_blacklist", "card_mismatch", "geo_anomaly", "multiple_failed_payments"]
ERROR_CATALOG = [
    # (http_status, error_code, message template, level)
    (500, "E500_INTERNAL", "Internal server error on {endpoint}", "ERROR"),
    (502, "E502_BAD_GATEWAY", "Bad gateway while calling upstream for {endpoint}", "ERROR"),
    (503, "E503_UNAVAILABLE", "Service unavailable: {endpoint}", "CRITICAL"),
    (504, "E504_TIMEOUT", "Upstream timeout on {endpoint}", "ERROR"),
    (404, "E404_NOT_FOUND", "Page not found: {endpoint}", "WARNING"),
    (409, "E409_OUT_OF_STOCK", "Product {product_id} out of stock", "WARNING"),
    (422, "E422_PRICE_MISMATCH", "Price mismatch for product {product_id}", "ERROR"),
]


class _Fallback:
    """Minimal subset of Faker used when Faker is not installed."""

    def __init__(self, rng: random.Random):
        self.rng = rng

    def ipv4_public(self) -> str:
        while True:
            a = self.rng.randint(1, 223)
            if a not in (10, 127, 169, 172, 192):
                return f"{a}.{self.rng.randint(0, 255)}.{self.rng.randint(0, 255)}.{self.rng.randint(1, 254)}"


def _faker(seed: int, rng: random.Random):
    try:
        from faker import Faker  # type: ignore
    except ImportError:
        return _Fallback(rng)
    fk = Faker("fr_FR")
    Faker.seed(seed)
    return fk


class Generator:
    def __init__(self, seed: int = 42, start: datetime | None = None, hours: float = 24.0,
                 payment_failure_rate: float = 0.05, refund_rate: float = 0.02):
        self.rng = random.Random(seed)
        self.fake = _faker(seed, self.rng)
        if start is None:
            now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
            start = now - timedelta(hours=hours)
        self.start = start
        self.hours = hours
        self.payment_failure_rate = payment_failure_rate
        self.refund_rate = refund_rate
        self.users = [f"U{self.rng.randint(10000, 99999)}" for _ in range(300)]
        self.products = [f"P{self.rng.randint(1000, 9999)}" for _ in range(120)]
        self.ips = [self.fake.ipv4_public() for _ in range(150)]

    # -- helpers -------------------------------------------------------------
    def _id(self) -> str:
        return uuid.UUID(int=self.rng.getrandbits(128), version=4).hex

    def _timestamps(self, n: int) -> list[str]:
        span = self.hours * 3600
        offsets = sorted(self.rng.uniform(0, span) for _ in range(n))
        return [(self.start + timedelta(seconds=o)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                for o in offsets]

    def _base(self, ts: str, level: str, service: str, log_type: str, message: str) -> dict:
        return {"@timestamp": ts, "level": level, "service": service, "log_type": log_type,
                "message": message, "trace_id": self._id()[:16]}

    # -- one record per log_type ---------------------------------------------
    def transaction(self, ts: str, status: str, service: str | None = None) -> dict:
        service = service or self.rng.choice(["payment-service"] * 3 + ["order-service"])
        order_id = f"ORD-{self.rng.randint(100000, 999999)}"
        amount = round(self.rng.lognormvariate(4.0, 0.7), 2)
        method = self.rng.choice(PAYMENT_METHODS)
        level = {"success": "INFO", "failed": "ERROR", "refunded": "WARNING"}[status]
        msg = {
            "success": f"Payment accepted for order {order_id} ({amount} EUR, {method})",
            "failed": f"Payment declined for order {order_id}: {self.rng.choice(['insufficient funds', 'card expired', '3DS failure', 'bank timeout'])}",
            "refunded": f"Refund issued for order {order_id} ({amount} EUR)",
        }[status]
        rec = self._base(ts, level, service, "transaction", msg)
        rec.update(order_id=order_id, user_id=self.rng.choice(self.users), amount=amount,
                   payment_method=method, status=status, client_ip=self.rng.choice(self.ips))
        return rec

    def error(self, ts: str) -> dict:
        http_status, code, tpl, level = self.rng.choice(ERROR_CATALOG)
        endpoint = self.rng.choice(ENDPOINTS)
        product = self.rng.choice(self.products)
        service = "catalog-service" if code in ("E409_OUT_OF_STOCK", "E422_PRICE_MISMATCH") else "api-gateway"
        rec = self._base(ts, level, service, "error", tpl.format(endpoint=endpoint, product_id=product))
        rec.update(http_status=http_status, endpoint=endpoint, product_id=product, error_code=code)
        return rec

    def user_activity(self, ts: str) -> dict:
        event = self.rng.choices(["view", "add_to_cart", "checkout", "abandon"], weights=[60, 20, 12, 8])[0]
        product = self.rng.choice(self.products)
        user = self.rng.choice(self.users)
        rec = self._base(ts, "INFO", "frontend", "user_activity", f"User {user} {event} product {product}")
        rec.update(session_id=f"S{self.rng.randint(1, 400):05d}", user_id=user, event=event,
                   product_id=product, client_ip=self.rng.choice(self.ips))
        return rec

    def performance(self, ts: str) -> dict:
        endpoint = self.rng.choice(ENDPOINTS)
        service = self.rng.choice(["api-gateway", "api-gateway", "database"])
        rt = round(self.rng.lognormvariate(5.3, 0.6), 1)
        db = round(rt * self.rng.uniform(0.1, 0.6), 1)
        level = "WARNING" if rt > 2000 else "INFO"
        rec = self._base(ts, level, service, "performance", f"{endpoint} answered in {rt} ms")
        rec.update(endpoint=endpoint, response_time_ms=rt, db_latency_ms=db)
        return rec

    def fraud(self, ts: str) -> dict:
        score = self.rng.randint(40, 100)
        reason = self.rng.choice(FRAUD_REASONS)
        level = "CRITICAL" if score >= 85 else "WARNING"
        ip = self.rng.choice(self.ips)
        rec = self._base(ts, level, "fraud-detector", "fraud", f"Suspicious activity from {ip}: {reason} (score {score})")
        rec.update(client_ip=ip, user_id=self.rng.choice(self.users), reason=reason, risk_score=score)
        return rec

    # -- batch ---------------------------------------------------------------
    def generate(self, count: int, log_types: list[str] | None = None,
                 transaction_service: str | None = None) -> list[dict]:
        log_types = log_types or LOG_TYPES
        weights = {"transaction": 30, "error": 15, "user_activity": 35, "performance": 15, "fraud": 5}
        types = self.rng.choices(log_types, weights=[weights[t] for t in log_types], k=count)
        n_tx = types.count("transaction")

        # Exact, reproducible statuses: failed = round(rate * attempts), refunds excluded (RG-09).
        n_refund = round(n_tx * self.refund_rate)
        n_attempts = n_tx - n_refund
        n_failed = round(n_attempts * self.payment_failure_rate)
        statuses = ["refunded"] * n_refund + ["failed"] * n_failed + ["success"] * (n_attempts - n_failed)
        self.rng.shuffle(statuses)

        records = []
        for ts, t in zip(self._timestamps(count), types):
            if t == "transaction":
                records.append(self.transaction(ts, statuses.pop(), transaction_service))
            else:
                records.append(getattr(self, t)(ts))
        return records


# -- writers -------------------------------------------------------------------
def write_csv(records: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in records:
            w.writerow(r)


def write_json(records: list[dict], path: Path, as_array: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        if as_array:
            json.dump(records, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        else:
            for r in records:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def invalid_rows(gen: Generator, n: int) -> list[dict]:
    """Rows violating RG-03 in different ways (missing / bad mandatory field)."""
    breakers = [
        lambda r: r.pop("level"),
        lambda r: r.pop("service"),
        lambda r: r.pop("@timestamp"),
        lambda r: r.update({"@timestamp": "not-a-date"}),
        lambda r: r.update({"service": ""}),
    ]
    rows = []
    for i, ts in enumerate(gen._timestamps(n)):
        r = gen.user_activity(ts)
        breakers[i % len(breakers)](r)
        rows.append(r)
    return rows


def build_samples(out_dir: Path) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    report = {}

    g = Generator(seed=1, refund_rate=0.0)
    recs = g.generate(1000, ["transaction"])
    write_csv(recs, out_dir / "orders_valid.csv")
    report["orders_valid.csv"] = len(recs)

    g = Generator(seed=2)
    valid = g.generate(95)
    bad = invalid_rows(g, 5)
    mixed = valid[:]
    for i, r in enumerate(bad):          # spread invalid rows through the file
        mixed.insert(10 + i * 18, r)
    write_csv(mixed, out_dir / "mixed_95_5.csv")
    report["mixed_95_5.csv"] = len(mixed)

    g = Generator(seed=3, payment_failure_rate=0.10, refund_rate=0.0)
    pays = g.generate(180, ["transaction"], transaction_service="payment-service")
    assert sum(r["status"] == "failed" for r in pays) == 18
    write_json(pays, out_dir / "payments_180_18.json")
    report["payments_180_18.json"] = len(pays)

    g = Generator(seed=4)
    good = g.generate(3)
    text = json.dumps(good[0]) + "\n" + json.dumps(good[1])[:-25] + "\n" + '{"level": "ERROR", "service": oops}\n'
    (out_dir / "malformed.json").write_text(text, encoding="utf-8")
    report["malformed.json"] = 3
    return report


# -- alert demo scenarios: logs dated "now" that break one default alert rule ----------------------
SCENARIOS = {
    "payment-spike": "Pic d'erreurs de paiement (critical) : 200 paiements sur 3 min, 30 % refusés",
    "server-errors": "Erreurs serveur (high) : 80 réponses HTTP 5xx sur 3 min",
    "fraud": "Suspicion de fraude (high) : 12 paiements refusés depuis la même IP sur 3 min",
    "slow-api": "API lente (medium) : /api/checkout à ~3 000 ms sur 3 min",
    "defective-product": "Produit défectueux (low) : 30 « out of stock » pour le même produit sur 10 min",
}


def build_scenario(name: str, seed: int = 7, now: datetime | None = None) -> list[dict]:
    now = (now or datetime.now(timezone.utc)) - timedelta(seconds=10)
    minutes = 10 if name == "defective-product" else 3
    g = Generator(seed=seed, start=now - timedelta(minutes=minutes), hours=minutes / 60, refund_rate=0.0)
    if name == "payment-spike":
        g.payment_failure_rate = 0.30
        return g.generate(200, ["transaction"], transaction_service="payment-service")
    stamps = g._timestamps
    if name == "server-errors":
        recs = []
        for ts in stamps(80):
            r = g.error(ts)
            code = g.rng.choice([500, 502, 503, 504])
            r.update(http_status=code, error_code=f"E{code}", level="CRITICAL" if code == 503 else "ERROR",
                     service="api-gateway", message=f"HTTP {code} on {r['endpoint']}")
            recs.append(r)
        return recs
    if name == "fraud":
        ip = g.fake.ipv4_public()
        recs = [g.transaction(ts, "failed", "payment-service") for ts in stamps(12)]
        for r in recs:
            r["client_ip"] = ip
        return recs + [g.transaction(ts, "success", "payment-service") for ts in stamps(20)]
    if name == "slow-api":
        recs = []
        for ts in stamps(30):
            r = g.performance(ts)
            rt = round(g.rng.uniform(2500, 3600), 1)
            r.update(endpoint="/api/checkout", service="api-gateway", response_time_ms=rt,
                     db_latency_ms=round(rt * 0.4, 1), level="WARNING", message=f"/api/checkout answered in {rt} ms")
            recs.append(r)
        return recs
    if name == "defective-product":
        product = g.rng.choice(g.products)
        recs = []
        for i, ts in enumerate(stamps(30)):
            r = g.error(ts)
            msg, code, http = (("Product {p} out of stock", "E409_OUT_OF_STOCK", 409) if i % 3 else
                               ("Price mismatch for product {p}", "E422_PRICE_MISMATCH", 422))
            r.update(service="catalog-service", product_id=product, error_code=code, http_status=http,
                     level="WARNING", message=msg.format(p=product))
            recs.append(r)
        return recs
    raise ValueError(f"unknown scenario {name}")


ANOMALY_TYPES = list(SCENARIOS) + ["outage"]


def build_anomalous(count: int, n_anomalies: int, seed: int = 42, start: datetime | None = None,
                    hours: float = 24.0, payment_failure_rate: float = 0.05) -> tuple[list[dict], list[dict]]:
    """Normal traffic over `hours` + `n_anomalies` incidents at random times (all ANOMALY_TYPES in turn).

    Returns (records sorted by time, incidents = ground truth). `outage` removes the traffic of a
    20-minute span and leaves only a few HTTP 503 errors in it.
    """
    gen = Generator(seed=seed, start=start, hours=hours, payment_failure_rate=payment_failure_rate)
    records = gen.generate(count)
    rng = random.Random(seed + 1)
    span = hours * 3600
    if n_anomalies and span / n_anomalies < 25 * 60:
        raise ValueError(f"{n_anomalies} anomalies do not fit in {hours} h (at least 25 min between two)")
    # evenly spaced slots, random position inside each slot: incidents never overlap
    slot = span / max(n_anomalies, 1)
    types = [ANOMALY_TYPES[i % len(ANOMALY_TYPES)] for i in range(n_anomalies)]
    rng.shuffle(types)
    incidents = []
    for i, kind in enumerate(types):
        end = gen.start + timedelta(seconds=i * slot + rng.uniform(22 * 60, slot))
        if kind == "outage":
            begin = end - timedelta(minutes=20)
            lo, hi = _iso(begin), _iso(end)
            records = [r for r in records if not lo <= r["@timestamp"] <= hi]
            extra = build_scenario("server-errors", seed=seed + 100 + i, now=end + timedelta(seconds=10))[:8]
            for r in extra:
                r.update(http_status=503, error_code="E503", level="CRITICAL", message=f"HTTP 503 on {r['endpoint']}")
            desc = "Panne : plus de trafic pendant 20 min, quelques erreurs HTTP 503"
        else:
            extra = build_scenario(kind, seed=seed + 100 + i, now=end + timedelta(seconds=10))
            begin = end - timedelta(minutes=10 if kind == "defective-product" else 3)
            desc = SCENARIOS[kind]
        records += extra
        incidents.append({"type": kind, "debut": _iso(begin), "fin": _iso(end), "logs": len(extra), "description": desc})
    records.sort(key=lambda r: r["@timestamp"])
    return records, incidents


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--count", type=int, default=1000, help="number of log lines (default 1000)")
    p.add_argument("--format", choices=["csv", "json"], default="csv")
    p.add_argument("--json-array", action="store_true", help="write a JSON array instead of JSON lines")
    p.add_argument("--start", type=_parse_dt, default=None, help="ISO start date (default: now - --hours)")
    p.add_argument("--hours", type=float, default=24.0, help="time span covered (default 24)")
    p.add_argument("--payment-failure-rate", type=float, default=0.05)
    p.add_argument("--refund-rate", type=float, default=0.02)
    p.add_argument("--log-types", default=",".join(LOG_TYPES), help="comma separated subset of " + ",".join(LOG_TYPES))
    p.add_argument("--invalid", type=int, default=0, help="add N rows violating RG-03")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--output", "-o", help="output file (default: stdout)")
    p.add_argument("--samples", metavar="DIR", help="(re)build the demo files into DIR and exit")
    p.add_argument("--anomalies", type=int, default=0, metavar="N",
                   help="inject N incidents (" + ", ".join(ANOMALY_TYPES) + ") at random times; "
                        "the ground truth is written next to the output as <output>.incidents.json")
    p.add_argument("--scenario", choices=list(SCENARIOS),
                   help="alert demo: logs dated now that break one alert rule (import within a few minutes)")
    args = p.parse_args(argv)

    if args.scenario:
        records = build_scenario(args.scenario, seed=args.seed)
        out = Path(args.output or f"alert_{args.scenario.replace('-', '_')}.{args.format}")
        (write_csv if args.format == "csv" else write_json)(records, out)
        print(f"{SCENARIOS[args.scenario]}\n{len(records)} lignes -> {out}  (à importer dans les prochaines minutes)",
              file=sys.stderr)
        return 0

    if args.samples:
        for name, n in build_samples(Path(args.samples)).items():
            print(f"{name}: {n} lines")
        return 0

    types = [t.strip() for t in args.log_types.split(",") if t.strip()]
    unknown = set(types) - set(LOG_TYPES)
    if unknown:
        p.error(f"unknown log types: {', '.join(sorted(unknown))}")
    if not 0 <= args.payment_failure_rate <= 1:
        p.error("--payment-failure-rate must be between 0 and 1")

    gen = Generator(seed=args.seed, start=args.start, hours=args.hours,
                    payment_failure_rate=args.payment_failure_rate, refund_rate=args.refund_rate)
    incidents = []
    if args.anomalies:
        try:
            records, incidents = build_anomalous(args.count, args.anomalies, args.seed, args.start, args.hours,
                                                 args.payment_failure_rate)
        except ValueError as exc:
            p.error(str(exc))
    else:
        records = gen.generate(args.count, types)
    if args.invalid:
        records += invalid_rows(gen, args.invalid)
        gen.rng.shuffle(records)

    if args.output:
        out = Path(args.output)
        (write_csv if args.format == "csv" else lambda r, o: write_json(r, o, args.json_array))(records, out)
        print(f"{len(records)} lines written to {out}", file=sys.stderr)
        if incidents:
            truth = out.with_name(out.name + ".incidents.json")
            truth.write_text(json.dumps(incidents, indent=1, ensure_ascii=False), encoding="utf-8")
            counts = {k: sum(i["type"] == k for i in incidents) for k in ANOMALY_TYPES}
            print(f"{len(incidents)} incidents injected {counts} -> {truth}", file=sys.stderr)
    else:
        if args.format == "csv":
            w = csv.DictWriter(sys.stdout, fieldnames=CSV_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(records)
        else:
            for r in records:
                print(json.dumps(r, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
