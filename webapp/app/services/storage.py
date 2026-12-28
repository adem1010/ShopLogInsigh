"""Storage overview: what Elasticsearch and MongoDB each keep, and how much (page /storage).

Elasticsearch holds the data (the logs themselves, rejected lines, ML scores);
MongoDB holds the metadata and the management state (imported files, searches,
users, alert rules and alerts). Each backend is read on its own: if one is down
its panel shows an error and the other one still renders.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

log = logging.getLogger("shoplog.storage")

DAYS = 14
LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
KAFKA_FILE_ID = "kafka-stream"   # set by logstash/pipeline/kafka-logs.conf
FILE_STATUSES = ["received", "validated", "processing", "done", "error"]
SEVERITIES = ["critical", "high", "medium", "low"]
ALERT_STATUSES = ["open", "acknowledged", "resolved"]

# ES index families: (pattern prefix, label, what it holds)
INDEX_FAMILIES = [
    ("logs-ecommerce-", "logs-ecommerce-*", "Logs de la boutique, un index par jour"),
    ("logs-errors", "logs-errors", "Lignes rejetées par Logstash (champ manquant, date invalide…)"),
    ("ml-scores-", "ml-scores-*", "Scores d'anomalie du modèle ML temps réel (Kafka)"),
]
COLLECTION_ROLES = {
    "files": "Fiche de chaque fichier importé : statut, lignes acceptées / rejetées",
    "searches": "Historique des recherches (critères, nombre de résultats, durée)",
    "users": "Comptes et rôles (mots de passe hachés bcrypt)",
    "alert_rules": "Règles d'alerte (seuils, fenêtres, cooldown)",
    "alerts": "Alertes déclenchées et leur suivi (acquittée, résolue, commentaires)",
}


def share(part: int, total: int) -> float | None:
    return round(part * 100.0 / total, 1) if total else None


def bars(counts: dict, order: list | None = None, labels: dict | None = None) -> list[dict]:
    """Rows for a horizontal bar list: known keys in `order` first, then the others by count."""
    keys = [k for k in (order or []) if k in counts] + sorted((k for k in counts if k not in (order or [])),
                                                             key=lambda k: -counts[k])
    total = sum(counts.values())
    top = max(counts.values(), default=0)
    return [{"key": k, "label": (labels or {}).get(k, k), "count": counts[k], "pct": share(counts[k], total),
             "width": round(counts[k] * 100.0 / top, 1) if top else 0} for k in keys]


def day_series(counts: dict, today: datetime, days: int = DAYS) -> list[dict]:
    """One entry per day (oldest first) for the last `days` days, 0 where nothing happened."""
    out = []
    first = (today - timedelta(days=days - 1)).date()
    top = max((counts.get((first + timedelta(days=i)).isoformat(), 0) for i in range(days)), default=0)
    for i in range(days):
        d = first + timedelta(days=i)
        n = counts.get(d.isoformat(), 0)
        out.append({"day": d.isoformat(), "label": d.strftime("%d/%m"), "count": n,
                    "height": round(n * 100.0 / top, 1) if top else 0})
    return out


class StorageService:
    def __init__(self, es, db, logs_pattern: str = "logs-ecommerce-*", errors_index: str = "logs-errors",
                 ml_pattern: str = "ml-scores-*"):
        self.es = es
        self.db = db
        self.logs = logs_pattern
        self.errors = errors_index
        self.ml = ml_pattern

    def overview(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        out = {}
        for name, fn in (("es", self.elasticsearch), ("mongo", self.mongodb)):
            try:
                out[name] = fn(now)
            except Exception as exc:  # noqa: BLE001 - one backend down must not hide the other
                log.exception("storage overview failed", extra={"context": {"backend": name}})
                out[name] = {"error": f"{type(exc).__name__}: indisponible"}
        return out

    # -- Elasticsearch -------------------------------------------------------------------
    def elasticsearch(self, now: datetime) -> dict:
        rows = self.es.cat.indices(index=f"{self.logs},{self.errors},{self.ml}", format="json", bytes="b",
                                   h="index,docs.count,store.size", expand_wildcards="open")
        families = []
        for prefix, name, role in INDEX_FAMILIES:
            mine = [r for r in rows if r["index"].startswith(prefix)]
            families.append({"name": name, "role": role, "indices": len(mine),
                             "docs": sum(int(r.get("docs.count") or 0) for r in mine),
                             "bytes": sum(int(r.get("store.size") or 0) for r in mine)})
        by_name = {f["name"]: f for f in families}

        start = (now - timedelta(days=DAYS - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        resp = self.es.search(
            index=self.logs, size=0, track_total_hits=True, ignore_unavailable=True, allow_no_indices=True,
            aggs={
                "levels": {"terms": {"field": "level", "size": 20}},
                "sources": {"filters": {"filters": {
                    "kafka": {"term": {"file_id": KAFKA_FILE_ID}},
                    "files": {"bool": {"filter": [{"exists": {"field": "file_id"}}],
                                       "must_not": [{"term": {"file_id": KAFKA_FILE_ID}}]}},
                }, "other_bucket_key": "other"}},
                "recent": {"filter": {"range": {"@timestamp": {"gte": start.isoformat()}}},
                           "aggs": {"days": {"date_histogram": {"field": "@timestamp", "calendar_interval": "day",
                                                                "format": "yyyy-MM-dd", "min_doc_count": 0}}}},
            })
        a = resp.get("aggregations", {})
        total = resp["hits"]["total"]["value"]
        levels = {b["key"]: b["doc_count"] for b in a.get("levels", {}).get("buckets", [])}
        src = {k: v["doc_count"] for k, v in a.get("sources", {}).get("buckets", {}).items() if v["doc_count"]}
        days = {b["key_as_string"]: b["doc_count"]
                for b in a.get("recent", {}).get("days", {}).get("buckets", [])}
        return {
            "logs": total,
            "bytes": sum(f["bytes"] for f in families),
            "rejected": by_name["logs-errors"]["docs"],
            "ml_scores": by_name["ml-scores-*"]["docs"],
            "per_day": day_series(days, now),
            "levels": bars(levels, LEVELS),
            "sources": bars(src, ["files", "kafka", "other"],
                            {"files": "Fichiers importés", "kafka": "Flux temps réel (Kafka)", "other": "Autre"}),
            "families": families,
        }

    # -- MongoDB ----------------------------------------------------------------------------
    def _coll_size(self, name: str) -> int | None:
        try:
            return int(self.db.command("collStats", name).get("size", 0))
        except Exception:  # noqa: BLE001 - needs a privilege some deployments do not grant
            return None

    def mongodb(self, now: datetime) -> dict:
        names = sorted(self.db.list_collection_names(), key=lambda n: (n not in COLLECTION_ROLES, n))
        collections = [{"name": n, "role": COLLECTION_ROLES.get(n, ""), "docs": self.db[n].estimated_document_count(),
                        "bytes": self._coll_size(n)} for n in names if not n.startswith("system.")]

        files = self.db["files"]
        totals = next(iter(files.aggregate([{"$group": {
            "_id": None, "n": {"$sum": 1}, "bytes": {"$sum": {"$ifNull": ["$size_bytes", 0]}},
            "indexed": {"$sum": {"$ifNull": ["$indexed_count", 0]}},
            "rejected": {"$sum": {"$ifNull": ["$rejected_count", 0]}}}}])), {})
        status = {d["_id"]: d["n"] for d in files.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}
        start = (now - timedelta(days=DAYS - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        per_day = {d["_id"]: d["n"] for d in files.aggregate([
            {"$match": {"uploaded_at": {"$gte": start}}},
            {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$uploaded_at"}}, "n": {"$sum": 1}}}])}

        alerts = self.db["alerts"]
        severity = {d["_id"]: d["n"] for d in alerts.aggregate([{"$group": {"_id": "$severity", "n": {"$sum": 1}}}])}
        alert_status = {d["_id"]: d["n"] for d in alerts.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}

        indexed, rejected = totals.get("indexed", 0), totals.get("rejected", 0)
        return {
            "documents": sum(c["docs"] for c in collections),
            "files": totals.get("n", 0),
            "file_bytes": totals.get("bytes", 0),
            "per_day": day_series(per_day, now),
            "statuses": bars(status, FILE_STATUSES, {"received": "Reçu", "validated": "Validé (à confirmer)",
                                                     "processing": "En cours", "done": "Terminé", "error": "Erreur"}),
            "rows": {"indexed": indexed, "rejected": rejected, "total": indexed + rejected,
                     "indexed_pct": share(indexed, indexed + rejected), "rejected_pct": share(rejected, indexed + rejected)},
            "severities": bars(severity, SEVERITIES, {"critical": "Critique", "high": "Haute", "medium": "Moyenne",
                                                      "low": "Basse"}),
            "alert_statuses": {k: alert_status.get(k, 0) for k in ALERT_STATUSES},
            "collections": collections,
        }
