"""Alert rules (module G): definition, default rules, evaluation against Elasticsearch.

A rule is a plain dict stored in Mongo `alert_rules`:

    name, description, type          threshold | regex | absence
    query                            ES Query DSL selecting the logs (default match_all)
    metric                           count | avg | ratio            (threshold / regex)
    field                            avg -> numeric field ; regex -> text field (default message.raw)
    numerator                        ratio -> ES query for the numerator (percentage of `query`)
    pattern                          regex -> regular expression (case-insensitive)
    group_by                         optional keyword field: the rule fires if ANY group breaches
    window                           5m | 15m | 1h | 24h
    threshold                        threshold / regex: fires when value > threshold
                                     absence: fires when count <= threshold (usually 0)
    min_count                        ratio: ignore windows with fewer documents (avoid 1/1 = 100 %)
    severity                         low | medium | high | critical
    cooldown_min                     minutes without a new alert after a resolution (RG-14)
    channels                         subset of slack, discord, email
    active                           bool
    search_args                      filters of the "see the logs" link in notifications
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

RULE_TYPES = ["threshold", "regex", "absence"]
METRICS = ["count", "avg", "ratio"]
WINDOWS = {"5m": timedelta(minutes=5), "15m": timedelta(minutes=15), "1h": timedelta(hours=1),
           "24h": timedelta(hours=24)}
SEVERITIES = ["low", "medium", "high", "critical"]
CHANNELS = ["slack", "discord", "email"]
DEFAULT_COOLDOWN_MIN = 15
INDEX = "logs-ecommerce-*"
MAX_GROUPS = 10


class RuleError(ValueError):
    pass


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# -- default rules (seed) -------------------------------------------------------------------
DEFAULT_RULES = [
    {
        "name": "Pic d'erreurs de paiement",
        "description": "Plus de 10 % de paiements refusés sur 5 minutes (au moins 5 tentatives).",
        "type": "threshold", "metric": "ratio",
        "query": {"bool": {"filter": [{"term": {"log_type": "transaction"}},
                                      {"terms": {"status": ["success", "failed"]}}]}},
        "numerator": {"term": {"status": "failed"}},
        "window": "5m", "threshold": 10, "min_count": 5, "severity": "critical",
        "search_args": {"log_type": ["transaction"], "level": ["ERROR"], "range": "15m"},
    },
    {
        "name": "Erreurs serveur",
        "description": "Plus de 50 réponses HTTP 5xx sur 5 minutes.",
        "type": "threshold", "metric": "count",
        "query": {"range": {"http_status": {"gte": 500, "lte": 599}}},
        "window": "5m", "threshold": 50, "severity": "high",
        "search_args": {"log_type": ["error"], "range": "15m"},
    },
    {
        "name": "API lente",
        "description": "Temps de réponse moyen de /api/checkout supérieur à 2 000 ms sur 15 minutes.",
        "type": "threshold", "metric": "avg", "field": "response_time_ms",
        "query": {"term": {"endpoint": "/api/checkout"}},
        "window": "15m", "threshold": 2000, "severity": "medium",
        "search_args": {"log_type": ["performance"], "q": "/api/checkout", "range": "15m"},
    },
    {
        "name": "Silence des commandes",
        "description": "Aucun log de transaction pendant 15 minutes.",
        "type": "absence", "metric": "count",
        "query": {"term": {"log_type": "transaction"}},
        "window": "15m", "threshold": 0, "severity": "high",
        "search_args": {"log_type": ["transaction"], "range": "1h"},
    },
    {
        "name": "Suspicion de fraude",
        "description": "Plus de 5 paiements refusés pour une même adresse IP sur 15 minutes.",
        "type": "threshold", "metric": "count", "group_by": "client_ip",
        "query": {"bool": {"filter": [{"term": {"log_type": "transaction"}}, {"term": {"status": "failed"}}]}},
        "window": "15m", "threshold": 5, "severity": "high",
        "search_args": {"log_type": ["transaction"], "q": "declined", "range": "1h"},
    },
    {
        "name": "Produit défectueux",
        "description": "Plus de 20 messages « out of stock » ou « price mismatch » pour un même produit en 1 heure.",
        "type": "regex", "metric": "count", "pattern": "out of stock|price mismatch", "field": "message.raw",
        "group_by": "product_id", "query": {"match_all": {}},
        "window": "1h", "threshold": 20, "severity": "low",
        "search_args": {"log_type": ["error"], "service": ["catalog-service"], "range": "1h"},
    },
]


# -- normalisation / validation ---------------------------------------------------------------
def normalize(data: dict, default_cooldown: int = DEFAULT_COOLDOWN_MIN) -> dict:
    """Return a validated copy of a rule (raises RuleError)."""
    r = copy.deepcopy(data)
    r["name"] = str(r.get("name") or "").strip()
    if not r["name"]:
        raise RuleError("Nom obligatoire")
    r["description"] = str(r.get("description") or "").strip()
    r["type"] = r.get("type") or "threshold"
    if r["type"] not in RULE_TYPES:
        raise RuleError(f"Type inconnu : {r['type']}")
    r["metric"] = "count" if r["type"] in ("regex", "absence") else (r.get("metric") or "count")
    if r["metric"] not in METRICS:
        raise RuleError(f"Métrique inconnue : {r['metric']}")
    r["query"] = r.get("query") or {"match_all": {}}
    if not isinstance(r["query"], dict):
        raise RuleError("La requête ES doit être un objet JSON")
    if r["metric"] == "avg" and not r.get("field"):
        raise RuleError("Champ numérique obligatoire pour une moyenne")
    if r["metric"] == "ratio" and not isinstance(r.get("numerator"), dict):
        raise RuleError("Requête du numérateur obligatoire pour un ratio")
    if r["type"] == "regex":
        if not r.get("pattern"):
            raise RuleError("Expression régulière obligatoire")
        r["field"] = r.get("field") or "message.raw"
    if r.get("window") not in WINDOWS:
        raise RuleError(f"Fenêtre inconnue : {r.get('window')}")
    try:
        r["threshold"] = float(r.get("threshold", 0))
        r["min_count"] = int(r.get("min_count") or 0)
        r["cooldown_min"] = int(r.get("cooldown_min") if r.get("cooldown_min") not in (None, "") else default_cooldown)
    except (TypeError, ValueError) as exc:
        raise RuleError("Seuil, minimum et cooldown doivent être numériques") from exc
    if r["cooldown_min"] < 0:
        raise RuleError("Cooldown négatif")
    r["severity"] = r.get("severity") or "medium"
    if r["severity"] not in SEVERITIES:
        raise RuleError(f"Gravité inconnue : {r['severity']}")
    r["channels"] = [c for c in (r.get("channels") or []) if c in CHANNELS]
    r["group_by"] = (r.get("group_by") or "").strip() or None
    r["active"] = bool(r.get("active", True))
    r["search_args"] = r.get("search_args") or {}
    return r


# -- evaluation ------------------------------------------------------------------------------------
@dataclass
class Evaluation:
    breached: bool
    value: float | None
    count: int
    groups: list = field(default_factory=list)  # [{"key": ..., "value": ...}] worst first
    start: str = ""
    end: str = ""

    def to_dict(self) -> dict:
        return {"breached": self.breached, "value": self.value, "count": self.count,
                "groups": self.groups, "start": self.start, "end": self.end}


def _metric_aggs(rule: dict) -> dict:
    if rule["metric"] == "avg":
        return {"m": {"avg": {"field": rule["field"]}}}
    if rule["metric"] == "ratio":
        return {"num": {"filter": rule["numerator"]}}
    return {}


def build_body(rule: dict, start: datetime, end: datetime) -> dict:
    filters = [rule["query"], {"range": {"@timestamp": {"gte": _iso(start), "lt": _iso(end)}}}]
    if rule["type"] == "regex":
        filters.append({"regexp": {rule["field"]: {"value": f".*({rule['pattern']}).*", "case_insensitive": True}}})
    body = {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": filters}}}
    aggs = _metric_aggs(rule)
    if rule.get("group_by"):
        terms = {"field": rule["group_by"], "size": MAX_GROUPS}
        if rule["metric"] == "avg":
            terms["order"] = {"m": "desc"}
        body["aggs"] = {"groups": {"terms": terms, "aggs": aggs}} if aggs else {"groups": {"terms": terms}}
        if rule["metric"] == "ratio":  # ratio per group cannot be ordered by ES: fetch more, sort in Python
            body["aggs"]["groups"]["terms"]["size"] = 100
    elif aggs:
        body["aggs"] = aggs
    return body


def _value(rule: dict, bucket: dict, count: int) -> float | None:
    if rule["metric"] == "avg":
        v = bucket.get("m", {}).get("value")
        return round(v, 2) if v is not None else None
    if rule["metric"] == "ratio":
        if count == 0 or count < rule.get("min_count", 0):
            return None  # not enough data to judge
        return round(bucket["num"]["doc_count"] * 100.0 / count, 2)
    return float(count)


def _breached(rule: dict, value: float | None) -> bool:
    if value is None:
        return False
    if rule["type"] == "absence":
        return value <= rule["threshold"]
    return value > rule["threshold"]


def interpret(rule: dict, resp: dict, start: datetime, end: datetime) -> Evaluation:
    count = resp["hits"]["total"]["value"]
    aggs = resp.get("aggregations", {})
    if rule.get("group_by") and rule["type"] != "absence":
        groups = []
        for b in aggs.get("groups", {}).get("buckets", []):
            v = _value(rule, b, b["doc_count"])
            if v is not None:
                groups.append({"key": b["key"], "value": v, "count": b["doc_count"]})
        groups.sort(key=lambda g: g["value"], reverse=True)
        worst = groups[0]["value"] if groups else None
        return Evaluation(_breached(rule, worst), worst, count, groups[:5], _iso(start), _iso(end))
    value = _value(rule, aggs, count)
    return Evaluation(_breached(rule, value), value, count, [], _iso(start), _iso(end))


def evaluate(es, rule: dict, now: datetime | None = None, index: str = INDEX) -> Evaluation:
    end = now or datetime.now(timezone.utc)
    start = end - WINDOWS[rule["window"]]
    resp = es.search(index=index, ignore_unavailable=True, allow_no_indices=True, **build_body(rule, start, end))
    return interpret(rule, resp, start, end)


def simulate(es, rule: dict, hours: int = 24, now: datetime | None = None, index: str = INDEX) -> dict:
    """'Tester' button: replay the rule over the last `hours`, one evaluation per window
    (at least every 5 min), in a single msearch. Counts alerts the way the engine would:
    one per breach episode (RG-13), with the cooldown after each episode (RG-14)."""
    now = now or datetime.now(timezone.utc)
    window = WINDOWS[rule["window"]]
    step = max(window, timedelta(minutes=5))
    points = []
    t = now - timedelta(hours=hours) + window
    while t <= now:
        points.append(t)
        t += step
    searches = []
    for end in points:
        searches += [{"index": index, "ignore_unavailable": True, "allow_no_indices": True},
                     build_body(rule, end - window, end)]
    responses = es.msearch(searches=searches)["responses"] if searches else []
    evaluations = [interpret(rule, r, end - window, end) for r, end in zip(responses, points)]
    alerts, open_, cooldown_until, breaches = [], False, None, 0
    for ev, end in zip(evaluations, points):
        if ev.breached:
            breaches += 1
            if not open_ and (cooldown_until is None or end >= cooldown_until):
                alerts.append({"at": _iso(end), "value": ev.value})
                open_ = True
        elif open_:  # simulated resolution when the condition clears
            open_ = False
            cooldown_until = end + timedelta(minutes=rule.get("cooldown_min", DEFAULT_COOLDOWN_MIN))
    return {"evaluations": len(evaluations), "breaches": breaches, "alerts": len(alerts),
            "first_alerts": alerts[:10], "hours": hours, "step_minutes": int(step.total_seconds() // 60)}


def describe(rule: dict, value) -> str:
    """Human readable condition, used in notifications."""
    unit = " %" if rule["metric"] == "ratio" else (" ms" if rule.get("field") == "response_time_ms" else "")
    shown = "—" if value is None else (f"{value:g}{unit}")
    op = "≤" if rule["type"] == "absence" else ">"
    return f"valeur {shown} ({op} {rule['threshold']:g}{unit} sur {rule['window']})"
