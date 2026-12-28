"""MongoDB persistence for `alert_rules` and `alerts` (shared by the worker and the webapp)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from bson import ObjectId
from bson.errors import InvalidId

from . import rules as R

OPEN_STATUSES = ["open", "acknowledged"]
SNOOZE_CHOICES = {"30m": 30, "1h": 60, "4h": 240}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def oid(value):
    if isinstance(value, ObjectId):
        return value
    try:
        return ObjectId(str(value))
    except (InvalidId, TypeError):
        return None


class RuleStore:
    def __init__(self, collection):
        self.col = collection

    def ensure_indexes(self) -> None:
        self.col.create_index("name", unique=True)

    def seed_defaults(self, default_cooldown: int = R.DEFAULT_COOLDOWN_MIN) -> int:
        """Insert the default rules once (when the collection is empty)."""
        if self.col.estimated_document_count():
            return 0
        now = utcnow()
        docs = []
        for rule in R.DEFAULT_RULES:
            r = R.normalize({**rule, "channels": ["slack", "discord", "email"]}, default_cooldown)
            docs.append({**r, "created_at": now, "updated_at": now, "created_by": "seed"})
        self.col.insert_many(docs)
        return len(docs)

    def active(self) -> list[dict]:
        return list(self.col.find({"active": True}))

    def all(self) -> list[dict]:
        return list(self.col.find().sort("name", 1))

    def get(self, rule_id) -> dict | None:
        _id = oid(rule_id)
        return self.col.find_one({"_id": _id}) if _id else None

    def create(self, data: dict, user: str) -> str:
        now = utcnow()
        res = self.col.insert_one({**data, "created_at": now, "updated_at": now, "created_by": user})
        return str(res.inserted_id)

    def update(self, rule_id, data: dict, user: str) -> None:
        self.col.update_one({"_id": oid(rule_id)}, {"$set": {**data, "updated_at": utcnow(), "updated_by": user}})

    def set_active(self, rule_id, active: bool, user: str) -> None:
        self.update(rule_id, {"active": bool(active)}, user)

    def delete(self, rule_id) -> None:
        self.col.delete_one({"_id": oid(rule_id)})


class AlertStore:
    def __init__(self, collection):
        self.col = collection

    def ensure_indexes(self) -> None:
        self.col.create_index([("rule_id", 1), ("status", 1)])
        self.col.create_index([("created_at", -1)])

    # -- used by the engine ---------------------------------------------------------------
    def find_open(self, rule_id: str) -> dict | None:
        return self.col.find_one({"rule_id": rule_id, "status": {"$in": OPEN_STATUSES}})

    def last_resolved(self, rule_id: str) -> dict | None:
        return self.col.find_one({"rule_id": rule_id, "status": "resolved"}, sort=[("resolved_at", -1)])

    def insert(self, alert: dict) -> str:
        return str(self.col.insert_one(alert).inserted_id)

    def update(self, alert_id, set_fields: dict | None = None, inc: dict | None = None,
               push: dict | None = None) -> None:
        op = {}
        if set_fields:
            op["$set"] = set_fields
        if inc:
            op["$inc"] = inc
        if push:
            op["$push"] = push
        if op:
            self.col.update_one({"_id": oid(alert_id)}, op)

    def unacknowledged_open(self) -> list[dict]:
        return list(self.col.find({"status": "open"}))

    def get(self, alert_id) -> dict | None:
        _id = oid(alert_id)
        return self.col.find_one({"_id": _id}) if _id else None

    # -- user actions (RG-15, RG-17: every logged-in user may act on alerts) -------------------
    def acknowledge(self, alert_id, user: str) -> bool:
        res = self.col.update_one({"_id": oid(alert_id), "status": "open"},
                                  {"$set": {"status": "acknowledged", "acknowledged_at": utcnow(),
                                            "acknowledged_by": user}})
        return res.modified_count == 1

    def resolve(self, alert_id, user: str) -> bool:
        res = self.col.update_one({"_id": oid(alert_id), "status": {"$in": OPEN_STATUSES}},
                                  {"$set": {"status": "resolved", "resolved_at": utcnow(), "resolved_by": user}})
        return res.modified_count == 1

    def snooze(self, alert_id, duration: str, user: str) -> bool:
        minutes = SNOOZE_CHOICES.get(duration)
        if not minutes:
            return False
        until = utcnow() + timedelta(minutes=minutes)
        res = self.col.update_one({"_id": oid(alert_id), "status": {"$in": OPEN_STATUSES}},
                                  {"$set": {"snoozed_until": until, "snoozed_by": user}})
        return res.modified_count == 1

    def comment(self, alert_id, user: str, text: str) -> bool:
        text = (text or "").strip()[:2000]
        if not text:
            return False
        res = self.col.update_one({"_id": oid(alert_id)},
                                  {"$push": {"comments": {"user": user, "text": text, "at": utcnow()}}})
        return res.modified_count == 1

    # -- dashboard ----------------------------------------------------------------------------
    def active(self) -> list[dict]:
        order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        items = list(self.col.find({"status": {"$in": OPEN_STATUSES}}).sort("created_at", -1))
        return sorted(items, key=lambda a: order.get(a.get("severity"), 9))

    def history(self, page: int = 1, per_page: int = 20) -> tuple[list[dict], int]:
        total = self.col.count_documents({})
        items = list(self.col.find().sort("created_at", -1).skip((page - 1) * per_page).limit(per_page))
        return items, total

    def open_count(self) -> int:
        return self.col.count_documents({"status": {"$in": OPEN_STATUSES}})

    def stats(self, days: int = 14, now: datetime | None = None) -> dict:
        now = now or utcnow()
        since = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        per_day = {(since + timedelta(days=i)).strftime("%Y-%m-%d"): 0 for i in range(days)}
        for row in self.col.aggregate([
                {"$match": {"created_at": {"$gte": since}}},
                {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at"}}, "n": {"$sum": 1}}}]):
            if row["_id"] in per_day:
                per_day[row["_id"]] = row["n"]
        top = [{"rule": r["_id"], "count": r["n"]} for r in self.col.aggregate([
            {"$group": {"_id": "$rule_name", "n": {"$sum": 1}}}, {"$sort": {"n": -1}}, {"$limit": 10}])]
        mttr = list(self.col.aggregate([
            {"$match": {"status": "resolved", "resolved_at": {"$ne": None}}},
            {"$group": {"_id": None, "ms": {"$avg": {"$subtract": ["$resolved_at", "$created_at"]}}, "n": {"$sum": 1}}}]))
        by_status = {r["_id"]: r["n"] for r in self.col.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}
        return {
            "per_day": [{"day": d, "count": n} for d, n in per_day.items()],
            "top_rules": top,
            "mttr_minutes": round(mttr[0]["ms"] / 60000, 1) if mttr and mttr[0]["ms"] is not None else None,
            "resolved": mttr[0]["n"] if mttr else 0,
            "by_status": by_status,
        }
