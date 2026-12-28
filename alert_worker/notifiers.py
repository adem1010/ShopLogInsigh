"""Slack / Discord webhooks and SMTP e-mail, 3 attempts with increasing delay."""
from __future__ import annotations

import json
import logging
import smtplib
import time
import urllib.error
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from typing import Callable
from urllib.parse import urlencode

log = logging.getLogger("alert_worker.notifiers")

COLORS = {"low": 0x2D9CDB, "medium": 0xF2A600, "high": 0xF47230, "critical": 0xDC3C3D}
EMOJI = {"low": "🔵", "medium": "🟡", "high": "🟠", "critical": "🔴"}
RETRY_DELAYS = [1, 2, 4]  # seconds before attempts 2 and 3 (and a final wait never used)


def search_url(base: str, args: dict) -> str:
    return f"{base.rstrip('/')}/results?{urlencode(args or {}, doseq=True)}"


def _title(alert: dict, event: str) -> str:
    prefix = "Escalade niveau %s — " % alert.get("escalation_level") if event == "escalated" else ""
    return f"{EMOJI.get(alert['severity'], '')} [{alert['severity'].upper()}] {prefix}{alert['rule_name']}"


def slack_payload(alert: dict, event: str, link: str) -> dict:
    text = f"*{_title(alert, event)}*\n{alert.get('description', '')}\n{alert['condition']}"
    return {"text": _title(alert, event),
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}},
                       {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Voir les logs"},
                                                         "url": link}]}]}


def discord_payload(alert: dict, event: str, link: str) -> dict:
    return {"content": _title(alert, event),
            "embeds": [{"title": alert["rule_name"], "description": f"{alert.get('description', '')}\n{alert['condition']}",
                        "url": link, "color": COLORS.get(alert["severity"], 0x666666),
                        "fields": [{"name": "Gravité", "value": alert["severity"], "inline": True},
                                   {"name": "Niveau d'escalade", "value": str(alert.get("escalation_level", 1)), "inline": True}]}]}


def email_html(alert: dict, event: str, link: str) -> str:
    color = "#%06x" % COLORS.get(alert["severity"], 0x666666)
    groups = "".join(f"<li>{escape(str(g['key']))} : {g['value']:g}</li>" for g in alert.get("groups", []))
    return f"""<!doctype html><html><body style="font-family:Arial,sans-serif;color:#191919">
<div style="border-left:6px solid {color};padding:12px 16px;max-width:560px">
  <h2 style="margin:0 0 8px">{escape(_title(alert, event))}</h2>
  <p>{escape(alert.get('description', ''))}</p>
  <p><strong>Condition :</strong> {escape(alert['condition'])}</p>
  {f'<p><strong>Groupes en dépassement :</strong></p><ul>{groups}</ul>' if groups else ''}
  <p><a href="{escape(link)}" style="background:{color};color:#fff;padding:8px 14px;border-radius:4px;text-decoration:none">Voir les logs filtrés</a></p>
  <p style="color:#666;font-size:12px">ShopLog Insight — alerte {escape(str(alert.get('_id', '')))}</p>
</div></body></html>"""


class Notifier:
    def __init__(self, config: dict, sleep: Callable = time.sleep, http_post: Callable | None = None,
                 smtp_factory: Callable | None = None):
        self.cfg = config
        self.sleep = sleep
        self.http_post = http_post or self._http_post
        self.smtp_factory = smtp_factory or (lambda host, port: smtplib.SMTP(host, port, timeout=10))

    # -- transport -----------------------------------------------------------------------------
    @staticmethod
    def _http_post(url: str, payload: dict) -> None:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "ShopLogInsight/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"HTTP {resp.status}")

    def _send_email(self, alert: dict, event: str, link: str) -> None:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = _title(alert, event)
        msg["From"] = self.cfg.get("smtp_from") or self.cfg.get("smtp_user") or "shoplog@localhost"
        msg["To"] = self.cfg["email_to"]
        msg.attach(MIMEText(f"{alert['rule_name']}\n{alert['condition']}\n{link}", "plain", "utf-8"))
        msg.attach(MIMEText(email_html(alert, event, link), "html", "utf-8"))
        with self.smtp_factory(self.cfg["smtp_host"], int(self.cfg.get("smtp_port") or 587)) as smtp:
            if int(self.cfg.get("smtp_port") or 587) == 587:
                smtp.starttls()
            if self.cfg.get("smtp_user"):
                smtp.login(self.cfg["smtp_user"], self.cfg.get("smtp_password", ""))
            smtp.sendmail(msg["From"], [a.strip() for a in msg["To"].split(",")], msg.as_string())

    def _configured(self, channel: str) -> bool:
        if channel == "slack":
            return bool(self.cfg.get("slack_webhook"))
        if channel == "discord":
            return bool(self.cfg.get("discord_webhook"))
        if channel == "email":
            return bool(self.cfg.get("smtp_host") and self.cfg.get("email_to"))
        return False

    def _with_retry(self, fn) -> tuple[bool, int, str | None]:
        error = None
        for attempt in range(1, len(RETRY_DELAYS) + 1):
            try:
                fn()
                return True, attempt, None
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
                if attempt < len(RETRY_DELAYS):
                    self.sleep(RETRY_DELAYS[attempt - 1])
        return False, len(RETRY_DELAYS), error

    # -- public --------------------------------------------------------------------------------
    def send(self, alert: dict, event: str) -> list[dict]:
        link = search_url(self.cfg.get("app_url", "http://localhost:8000"), alert.get("search_args"))
        results = []
        for channel in alert.get("channels", []):
            if not self._configured(channel):
                results.append({"event": event, "channel": channel, "ok": False, "skipped": "not configured"})
                continue
            if channel == "slack":
                fn = lambda: self.http_post(self.cfg["slack_webhook"], slack_payload(alert, event, link))  # noqa: E731
            elif channel == "discord":
                fn = lambda: self.http_post(self.cfg["discord_webhook"], discord_payload(alert, event, link))  # noqa: E731
            else:
                fn = lambda: self._send_email(alert, event, link)  # noqa: E731
            ok, attempts, error = self._with_retry(fn)
            (log.info if ok else log.error)("notification", extra={"context": {
                "channel": channel, "event": event, "ok": ok, "attempts": attempts, "error": error}})
            results.append({"event": event, "channel": channel, "ok": ok, "attempts": attempts, "error": error})
        return results
