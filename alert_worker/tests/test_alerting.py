from datetime import datetime, timedelta, timezone

import pytest

from alert_worker import rules as R
from alert_worker.engine import AlertEngine
from alert_worker.notifiers import Notifier, discord_payload, email_html, search_url, slack_payload

T0 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


# -- fakes -------------------------------------------------------------------------------------
class FakeES:
    """search() returns the next canned response (or a function of the body)."""

    def __init__(self, responder):
        self.responder = responder
        self.bodies = []

    def search(self, index=None, **body):
        body.pop("ignore_unavailable", None)
        body.pop("allow_no_indices", None)
        self.bodies.append(body)
        return self.responder(body)

    def msearch(self, searches):
        return {"responses": [self.responder(b) for b in searches[1::2]]}


def resp(total, aggs=None):
    return {"hits": {"total": {"value": total}}, "aggregations": aggs or {}}


class Rules:
    def __init__(self, *rules):
        self.items = [dict(r, _id=f"r{i}") for i, r in enumerate(rules)]

    def active(self):
        return [r for r in self.items if r.get("active", True)]


class Alerts:
    def __init__(self):
        self.items = {}

    def find_open(self, rule_id):
        return next((a for a in self.items.values() if a["rule_id"] == rule_id and a["status"] in ("open", "acknowledged")), None)

    def last_resolved(self, rule_id):
        done = [a for a in self.items.values() if a["rule_id"] == rule_id and a["status"] == "resolved"]
        return max(done, key=lambda a: a["resolved_at"]) if done else None

    def insert(self, alert):
        _id = f"a{len(self.items)}"
        self.items[_id] = dict(alert, _id=_id)
        return _id

    def update(self, alert_id, set_fields=None, inc=None, push=None):
        a = self.items[alert_id]
        a.update(set_fields or {})
        for k, v in (inc or {}).items():
            a[k] = a.get(k, 0) + v
        for k, v in (push or {}).items():
            a.setdefault(k, []).append(v)

    def unacknowledged_open(self):
        return [a for a in self.items.values() if a["status"] == "open"]


class RecordingNotifier:
    def __init__(self):
        self.sent = []

    def send(self, alert, event):
        self.sent.append((alert["rule_name"], event, alert["severity"], alert.get("escalation_level")))
        return [{"event": event, "channel": "slack", "ok": True, "attempts": 1}]


def rule(**kw):
    base = {"name": "Pic paiements", "type": "threshold", "metric": "ratio", "window": "5m", "threshold": 10,
            "min_count": 5, "severity": "critical", "cooldown_min": 15, "channels": ["slack"],
            "query": {"term": {"log_type": "transaction"}}, "numerator": {"term": {"status": "failed"}}}
    base.update(kw)
    return base


def make_engine(es, *rule_defs):
    notifier, published = RecordingNotifier(), []
    eng = AlertEngine(es, Rules(*rule_defs), Alerts(), notifier, published.append)
    return eng, notifier, published


# -- rules: validation & evaluation --------------------------------------------------------------
def test_default_rules_are_valid():
    assert len(R.DEFAULT_RULES) == 6
    for r in R.DEFAULT_RULES:
        n = R.normalize(r)
        assert n["window"] in R.WINDOWS and n["severity"] in R.SEVERITIES


@pytest.mark.parametrize("bad", [{"name": ""}, {"type": "nope"}, {"window": "2m"}, {"severity": "urgent"},
                                 {"metric": "avg", "field": None}, {"metric": "ratio", "numerator": None},
                                 {"type": "regex", "pattern": ""}, {"threshold": "abc"}])
def test_invalid_rules(bad):
    with pytest.raises(R.RuleError):
        R.normalize(rule(**bad))


def test_ratio_threshold_and_min_count():
    r = R.normalize(rule())
    ev = R.interpret(r, resp(100, {"num": {"doc_count": 30}}), T0, T0)
    assert ev.breached and ev.value == 30.0
    assert not R.interpret(r, resp(100, {"num": {"doc_count": 10}}), T0, T0).breached  # 10 % is not > 10 %
    few = R.interpret(r, resp(3, {"num": {"doc_count": 3}}), T0, T0)
    assert not few.breached and few.value is None  # below min_count


def test_count_grouped_fraud_rule():
    r = R.normalize(R.DEFAULT_RULES[4])
    body = R.build_body(r, T0 - timedelta(minutes=15), T0)
    assert body["aggs"]["groups"]["terms"]["field"] == "client_ip"
    buckets = [{"key": "1.2.3.4", "doc_count": 7}, {"key": "5.6.7.8", "doc_count": 2}]
    ev = R.interpret(r, resp(9, {"groups": {"buckets": buckets}}), T0, T0)
    assert ev.breached and ev.value == 7 and ev.groups[0]["key"] == "1.2.3.4"


def test_avg_rule():
    r = R.normalize(R.DEFAULT_RULES[2])
    assert R.build_body(r, T0, T0)["aggs"] == {"m": {"avg": {"field": "response_time_ms"}}}
    assert R.interpret(r, resp(10, {"m": {"value": 2500.0}}), T0, T0).breached
    assert not R.interpret(r, resp(0, {"m": {"value": None}}), T0, T0).breached


def test_regex_rule_body():
    r = R.normalize(R.DEFAULT_RULES[5])
    regexp = R.build_body(r, T0, T0)["query"]["bool"]["filter"][-1]["regexp"]["message.raw"]
    assert regexp == {"value": ".*(out of stock|price mismatch).*", "case_insensitive": True}


def test_absence_rule():
    r = R.normalize(R.DEFAULT_RULES[3])
    assert R.interpret(r, resp(0), T0, T0).breached
    assert not R.interpret(r, resp(4), T0, T0).breached


def test_time_window_in_query():
    r = R.normalize(rule(window="15m"))
    rng = R.build_body(r, T0 - R.WINDOWS["15m"], T0)["query"]["bool"]["filter"][1]["range"]["@timestamp"]
    assert rng == {"gte": "2026-11-30T11:45:00Z", "lt": "2026-11-30T12:00:00Z"}


# -- engine: lifecycle -------------------------------------------------------------------------
def breaching(body):
    return resp(100, {"num": {"doc_count": 30}})


def calm(body):
    return resp(100, {"num": {"doc_count": 2}})


def test_t09_new_alert_notifies_and_publishes():
    eng, notifier, published = make_engine(FakeES(breaching), rule())
    summary = eng.run_cycle(T0)
    assert summary["new"] == 1
    alert = next(iter(eng.alerts.items.values()))
    assert (alert["status"], alert["severity"], alert["escalation_level"]) == ("open", "critical", 1)
    assert notifier.sent == [("Pic paiements", "new", "critical", 1)]
    assert '"event": "new"' in published[0] and "Pic paiements" in published[0]


def test_t10_sustained_breach_one_alert_no_duplicate_rg13():
    eng, notifier, published = make_engine(FakeES(breaching), rule())
    eng.alerts.unacknowledged_open = lambda: []  # isolate silencing from escalation
    for minute in range(0, 21):  # 20 minutes, one cycle per minute
        eng.run_cycle(T0 + timedelta(minutes=minute))
    assert len(eng.alerts.items) == 1
    assert next(iter(eng.alerts.items.values()))["occurrences"] == 21
    assert len(notifier.sent) == 1 and len(published) == 1


def test_cooldown_after_resolution_rg14():
    eng, notifier, _ = make_engine(FakeES(breaching), rule(cooldown_min=15))
    eng.run_cycle(T0)
    a = next(iter(eng.alerts.items.values()))
    a.update(status="resolved", resolved_at=T0 + timedelta(minutes=1))
    eng.run_cycle(T0 + timedelta(minutes=10))  # still in cooldown
    assert len(eng.alerts.items) == 1
    eng.run_cycle(T0 + timedelta(minutes=17))  # cooldown over
    assert len(eng.alerts.items) == 2 and len(notifier.sent) == 2


def test_condition_cleared_keeps_alert_open():
    state = {"fn": breaching}
    eng, _, _ = make_engine(FakeES(lambda b: state["fn"](b)), rule())
    eng.run_cycle(T0)
    state["fn"] = calm
    eng.run_cycle(T0 + timedelta(minutes=1))
    assert next(iter(eng.alerts.items.values()))["status"] == "open"


def test_escalation_rg16_with_mocked_clock():
    eng, notifier, published = make_engine(FakeES(breaching), rule(severity="high"))
    eng.run_cycle(T0)
    eng.run_cycle(T0 + timedelta(minutes=14))
    a = next(iter(eng.alerts.items.values()))
    assert a["escalation_level"] == 1
    eng.run_cycle(T0 + timedelta(minutes=15))
    assert a["escalation_level"] == 2 and a["severity"] == "high"
    eng.run_cycle(T0 + timedelta(minutes=30))
    assert a["escalation_level"] == 2  # no repeat between levels
    eng.run_cycle(T0 + timedelta(hours=1))
    assert a["escalation_level"] == 3 and a["severity"] == "critical"
    assert [s[1] for s in notifier.sent] == ["new", "escalated", "escalated"]
    assert len(published) == 3


def test_acknowledged_alert_is_not_escalated():
    eng, notifier, _ = make_engine(FakeES(breaching), rule())
    eng.run_cycle(T0)
    next(iter(eng.alerts.items.values()))["status"] = "acknowledged"
    eng.run_cycle(T0 + timedelta(hours=2))
    assert [s[1] for s in notifier.sent] == ["new"]


def test_snooze_suppresses_notifications_rg15():
    eng, notifier, _ = make_engine(FakeES(breaching), rule())
    eng.run_cycle(T0)
    a = next(iter(eng.alerts.items.values()))
    a["snoozed_until"] = T0 + timedelta(minutes=30)
    eng.run_cycle(T0 + timedelta(minutes=16))  # escalation happens but is not notified
    assert a["escalation_level"] == 2
    assert [s[1] for s in notifier.sent] == ["new"]
    assert a["notifications"][-1]["skipped"] == "snoozed"
    eng.run_cycle(T0 + timedelta(hours=1, minutes=1))  # snooze over -> level 3 notified
    assert [s[1] for s in notifier.sent] == ["new", "escalated"]


def test_inactive_rules_and_rule_errors_are_isolated():
    def boom(body):
        raise ConnectionError("es down")
    eng, _, _ = make_engine(FakeES(boom), rule(), rule(name="off", active=False))
    summary = eng.run_cycle(T0)
    assert summary["rules"] == 1 and summary["errors"] == 1


# -- simulation ("Tester") ---------------------------------------------------------------------
def test_simulate_counts_episodes_with_cooldown():
    r = R.normalize(rule(window="15m", cooldown_min=15))
    # breach during two separate periods of the last 24 h
    def responder(body):
        end = datetime.fromisoformat(body["query"]["bool"]["filter"][1]["range"]["@timestamp"]["lt"].replace("Z", "+00:00"))
        hours_ago = (T0 - end).total_seconds() / 3600
        return breaching(body) if 2 <= hours_ago <= 3 or 10 <= hours_ago <= 11 else calm(body)
    out = R.simulate(FakeES(responder), r, now=T0)
    assert out["evaluations"] == 96 and out["step_minutes"] == 15
    assert out["alerts"] == 2 and out["breaches"] == 10


# -- notifications ---------------------------------------------------------------------------
ALERT = {"_id": "a1", "rule_name": "Pic paiements", "description": "d", "severity": "critical",
         "condition": "valeur 30 % (> 10 % sur 5m)", "escalation_level": 1, "channels": ["slack", "discord", "email"],
         "search_args": {"log_type": ["transaction"], "range": "15m"}, "groups": [{"key": "1.2.3.4", "value": 7}]}


def test_payloads_and_link():
    link = search_url("http://app:8000/", ALERT["search_args"])
    assert link == "http://app:8000/results?log_type=transaction&range=15m"
    assert "CRITICAL" in slack_payload(ALERT, "new", link)["text"]
    assert discord_payload(ALERT, "escalated", link)["embeds"][0]["url"] == link
    html = email_html(ALERT, "new", link)
    assert link.replace("&", "&amp;") in html and "1.2.3.4" in html


def test_retry_three_times_with_increasing_delay():
    sleeps, calls = [], []

    def flaky(url, payload):
        calls.append(url)
        if len(calls) < 3:
            raise ConnectionError("timeout")

    n = Notifier({"slack_webhook": "https://hooks/x"}, sleep=sleeps.append, http_post=flaky)
    res = n.send(dict(ALERT, channels=["slack"]), "new")
    assert res[0]["ok"] and res[0]["attempts"] == 3 and sleeps == [1, 2]


def test_failure_after_three_attempts_and_unconfigured_channels():
    def down(url, payload):
        raise ConnectionError("down")

    n = Notifier({"discord_webhook": "https://d"}, sleep=lambda s: None, http_post=down)
    res = {r["channel"]: r for r in n.send(ALERT, "new")}
    assert res["discord"]["ok"] is False and res["discord"]["attempts"] == 3
    assert res["slack"]["skipped"] == "not configured" and res["email"]["skipped"] == "not configured"


def test_email_via_smtp():
    sent = {}

    class SMTP:
        def __init__(self, host, port):
            sent["host"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            sent["tls"] = True

        def login(self, u, p):
            sent["login"] = u

        def sendmail(self, frm, to, msg):
            sent["to"] = to
            sent["msg"] = msg

    n = Notifier({"smtp_host": "smtp.x", "smtp_port": "587", "smtp_user": "u", "smtp_password": "p",
                  "email_to": "ops@x.io, oncall@x.io"}, smtp_factory=SMTP)
    res = n.send(dict(ALERT, channels=["email"]), "new")
    assert res[0]["ok"] and sent["tls"] and sent["to"] == ["ops@x.io", "oncall@x.io"]
    assert "text/html" in sent["msg"]
