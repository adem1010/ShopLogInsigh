"""Window features + Isolation Forest scoring, identical to the batch model (ml/detect_anomalies.py).

Kept free of Kafka / Mongo imports so that it can be unit-tested on its own.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pandas as pd

# Same constants as ml/detect_anomalies.py
FEATURES = ["nb_logs", "nb_transactions", "taux_echec", "nb_erreurs", "taux_erreur",
            "temps_reponse_moyen", "nb_fraudes", "utilisateurs"]
LOG_FEATURES = ["nb_logs", "nb_transactions", "nb_erreurs", "nb_fraudes", "utilisateurs"]
MIN_ATTEMPTS = 5
RULE_RATE = 0.10
NAMES = {"nb_logs": "volume", "nb_transactions": "transactions", "taux_echec": "taux d'échec",
         "nb_erreurs": "erreurs", "taux_erreur": "taux d'erreur", "temps_reponse_moyen": "temps de réponse",
         "nb_fraudes": "fraudes", "utilisateurs": "utilisateurs"}


def parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class Window:
    """Running aggregates of one tumbling window (O(1) memory per event, except the user set)."""
    start: datetime
    nb_logs: int = 0
    nb_transactions: int = 0
    nb_echecs: int = 0
    tentatives: int = 0
    nb_erreurs: int = 0
    nb_fraudes: int = 0
    rt_sum: float = 0.0
    rt_count: int = 0
    users: set = field(default_factory=set)

    def add(self, ev: dict) -> None:
        self.nb_logs += 1
        log_type = ev.get("log_type")
        if log_type == "transaction":
            self.nb_transactions += 1
            status = ev.get("status")
            if status in ("success", "failed"):        # RG-09: refunds are not attempts
                self.tentatives += 1
                self.nb_echecs += status == "failed"
        elif log_type == "fraud":
            self.nb_fraudes += 1
        if str(ev.get("level", "")).upper() in ("ERROR", "CRITICAL"):
            self.nb_erreurs += 1
        rt = ev.get("response_time_ms")
        if isinstance(rt, (int, float)) and not math.isnan(rt):
            self.rt_sum += rt
            self.rt_count += 1
        if ev.get("user_id"):
            self.users.add(ev["user_id"])

    def features(self, fill_failure_rate: float, fill_response_time: float) -> dict:
        enough = self.tentatives >= MIN_ATTEMPTS
        rate = self.nb_echecs / max(self.tentatives, 1)
        return {
            "nb_logs": self.nb_logs,
            "nb_transactions": self.nb_transactions,
            "taux_echec": rate if enough else fill_failure_rate,
            "nb_erreurs": self.nb_erreurs,
            "taux_erreur": self.nb_erreurs / self.nb_logs if self.nb_logs else 0.0,
            "temps_reponse_moyen": self.rt_sum / self.rt_count if self.rt_count else fill_response_time,
            "nb_fraudes": self.nb_fraudes,
            "utilisateurs": len(self.users),
            # context (not model inputs)
            "nb_echecs": self.nb_echecs,
            "tentatives": self.tentatives,
            "alerte_regle": int(enough and rate > RULE_RATE),
        }


class Scorer:
    """Wraps the fitted scaler + IsolationForest saved by ml/detect_anomalies.py (model.joblib)."""

    def __init__(self, bundle: dict):
        self.scaler = bundle["scaler"]
        self.model = bundle["model"]
        self.features = list(bundle.get("features", FEATURES))
        center = dict(zip(self.features, self.scaler.center_))
        # Training replaced missing values by the overall failure rate / median response time;
        # the scaler's center (median of the training column) is the closest value we have.
        self.fill_failure_rate = float(bundle.get("fill_taux_echec", center["taux_echec"]))
        self.fill_response_time = float(bundle.get("fill_temps_reponse", center["temps_reponse_moyen"]))
        self.threshold = float(-self.model.offset_)   # score above it = anomaly (same as predict == -1)

    @classmethod
    def load(cls, path: str) -> "Scorer":
        import joblib
        return cls(joblib.load(path))

    def score(self, feats: dict) -> tuple[float, bool, str]:
        row = [math.log1p(feats[f]) if f in LOG_FEATURES else float(feats[f]) for f in self.features]
        xs = self.scaler.transform(pd.DataFrame([row], columns=self.features))  # fitted on a DataFrame
        s = float(-self.model.score_samples(xs)[0])
        return s, s > self.threshold, explain(dict(zip(self.features, xs[0])))


def explain(z: dict, top: int = 2) -> str:
    best = sorted(z, key=lambda k: abs(z[k]), reverse=True)[:top]
    return ", ".join(f"{NAMES[k]} {'élevé' if z[k] > 0 else 'faible'}" for k in best)
