"""Alert lifecycle: silencing (RG-13), cooldown (RG-14), snooze (RG-15), escalation (RG-16)."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from . import rules as R
from .store import aware

log = logging.getLogger("alert_worker.engine")

ESCALATION = [(timedelta(minutes=15), 2), (timedelta(hours=1), 3)]  # RG-16
RAISE = {"low": "medium", "medium": "high", "high": "critical", "critical": "critical"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def public_alert(alert: dict) -> dict:
    """JSON-friendly view sent on Redis `alerts:new` and to the browser."""
    out = {k: v for k, v in alert.items() if k not in ("notifications", "comments")}
    out["_id"] = str(alert.get("_id", ""))
    for k, v in list(out.items()):
        if isinstance(v, datetime):
            out[k] = aware(v).isoformat()
    return out


class AlertEngine:
    def __init__(self, es, rule_store, alert_store, notifier=None, publisher=None,
                 index: str = R.INDEX, default_cooldown: int = R.DEFAULT_COOLDOWN_MIN):
        self.es = es
        self.rules = rule_store
        self.alerts = alert_store
        self.notifier = notifier
        self.publisher = publisher  # callable(dict) -> None
        self.index = index
        self.default_cooldown = default_cooldown

    # -- one scheduler tick ----------------------------------------------------------------
    def run_cycle(self, now: datetime | None = None) -> dict:
        now = now or utcnow()
        summary = {"rules": 0, "breached": 0, "new": 0, "silenced": 0, "cooldown": 0, "escalated": 0, "errors": 0}
        for raw in self.rules.active():
            summary["rules"] += 1
            try:
                rule = R.normalize(raw, self.default_cooldown)
                rule["_id"] = str(raw["_id"])
                ev = R.evaluate(self.es, rule, now=now, index=self.index)
            except Exception as exc:  # noqa: BLE001 - one bad rule must not stop the others
                summary["errors"] += 1
                log.error("rule evaluation failed", extra={"context": {"rule": raw.get("name"), "error": str(exc)}})
                continue
            if ev.breached:
                summary["breached"] += 1
            outcome = self.process(rule, ev, now)
            if outcome in summary:
                summary[outcome] += 1
        summary["escalated"] = self.escalate(now)
        return summary

    def process(self, rule: dict, ev: R.Evaluation, now: datetime) -> str | None:
        rule_id = rule["_id"]
        current = self.alerts.find_open(rule_id)
        if current:
            if ev.breached:  # RG-13: one open alert per rule, count the new occurrence
                self.alerts.update(current["_id"], set_fields={"last_value": ev.value, "last_seen_at": now,
                                                                 "groups": ev.groups},
                                   inc={"occurrences": 1})
                return "silenced"
            return None  # condition cleared: the alert stays until a user resolves it
        if not ev.breached:
            return None
        last = self.alerts.last_resolved(rule_id)
        if last and last.get("resolved_at"):
            cooldown = timedelta(minutes=rule.get("cooldown_min", self.default_cooldown))
            if aware(last["resolved_at"]) + cooldown > now:  # RG-14
                return "cooldown"
        alert = {
            "rule_id": rule_id, "rule_name": rule["name"], "description": rule.get("description", ""),
            "severity": rule["severity"], "initial_severity": rule["severity"], "status": "open",
            "escalation_level": 1, "value": ev.value, "last_value": ev.value, "threshold": rule["threshold"],
            "condition": R.describe(rule, ev.value), "groups": ev.groups, "window": rule["window"],
            "occurrences": 1, "created_at": now, "last_seen_at": now, "snoozed_until": None,
            "channels": rule.get("channels", []), "search_args": rule.get("search_args", {}),
            "comments": [], "notifications": [],
        }
        alert["_id"] = self.alerts.insert(alert)
        log.warning("alert opened", extra={"context": {"rule": rule["name"], "severity": rule["severity"],
                                                        "value": ev.value}})
        self._notify(alert, "new", now)
        self._publish(alert, "new")
        return "new"

    def escalate(self, now: datetime) -> int:
        """RG-16: level 2 after 15 min without acknowledgement, level 3 + higher severity after 1 h."""
        count = 0
        for alert in self.alerts.unacknowledged_open():
            age = now - aware(alert["created_at"])
            level = alert.get("escalation_level", 1)
            target = max([lvl for delay, lvl in ESCALATION if age >= delay], default=1)
            if target <= level:
                continue
            fields = {"escalation_level": target, "escalated_at": now}
            if target == 3:
                fields["severity"] = RAISE.get(alert["severity"], alert["severity"])
            self.alerts.update(alert["_id"], set_fields=fields)
            alert.update(fields)
            log.warning("alert escalated", extra={"context": {"rule": alert["rule_name"], "level": target}})
            self._notify(alert, "escalated", now)
            self._publish(alert, "escalated")
            count += 1
        return count

    # -- side effects ----------------------------------------------------------------------
    def _notify(self, alert: dict, event: str, now: datetime) -> None:
        if not self.notifier:
            return
        snoozed = aware(alert.get("snoozed_until"))
        if snoozed and snoozed > now:  # RG-15: no notification while snoozed
            self.alerts.update(alert["_id"], push={"notifications": {
                "event": event, "channel": "*", "ok": False, "skipped": "snoozed", "at": now}})
            return
        for result in self.notifier.send(alert, event):
            result["at"] = now
            self.alerts.update(alert["_id"], push={"notifications": result})

    def _publish(self, alert: dict, event: str) -> None:
        if not self.publisher:
            return
        try:
            self.publisher(json.dumps({"event": event, "alert": public_alert(alert)}, default=str))
        except Exception as exc:  # noqa: BLE001
            log.error("publish failed", extra={"context": {"error": str(exc)}})
