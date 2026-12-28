"""Train the Isolation Forest used on the Kafka stream (ml/output/model_stream.joblib).

Why a second model? The batch model (ml/detect_anomalies.py) is fitted on the historical uploads,
where 2/3 of the windows contain no performance log: its `temps_reponse_moyen` column is almost
constant (IQR = 0), so on live traffic any real response time looks extreme (false positives).
This model is fitted on windows built from the same simulator and with the *same code* as the
online scorer (features.Window), so training and serving features are identical.

    docker compose run --rm --no-deps -v "$PWD/ml/output:/out" stream-ml python train_stream_model.py --out /out

Evaluation: held-out normal windows + windows of each incident type of producer.py (payment at
2x to 13x the normal volume, fraud, slow-api, outage), compared with the business rule
"failure rate > 10 % on >= 5 attempts". The model only ever sees normal traffic during training.
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.metrics import f1_score, precision_score, recall_score
from sklearn.preprocessing import RobustScaler

from features import FEATURES, LOG_FEATURES, Scorer, Window
from producer import INCIDENT_RATE, make_event, poisson
from generate_logs import Generator

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def simulate(gen: Generator, n_windows: int, mean_events: float, incident: str | None,
             fill: tuple[float, float]) -> pd.DataFrame:
    """Windows of `mean_events` events on average (Poisson). Normal windows have at least one event."""
    rows = []
    for _ in range(n_windows):
        w = Window(T0)
        n = poisson(gen.rng, mean_events)
        for _ in range(n if incident else max(1, n)):
            w.add(make_event(gen, 0.05, incident))
        rows.append(w.features(*fill))
    return pd.DataFrame(rows)


def to_matrix(df: pd.DataFrame) -> pd.DataFrame:
    x = df[FEATURES].astype(float).copy()
    for c in LOG_FEATURES:
        x[c] = np.log1p(x[c])
    return x


def scores(bundle: dict, df: pd.DataFrame) -> np.ndarray:
    s = Scorer(bundle)
    return np.array([s.score(r)[1] for r in df.to_dict("records")], dtype=int)


def evaluate(y, pred) -> dict:
    return {"precision": round(float(precision_score(y, pred, zero_division=0)), 3),
            "rappel": round(float(recall_score(y, pred, zero_division=0)), 3),
            "f1": round(float(f1_score(y, pred, zero_division=0)), 3),
            "fenetres_signalees": int(pred.sum())}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/out")
    ap.add_argument("--rate", type=float, default=1.0, help="events/s of the producer")
    ap.add_argument("--window", type=int, default=15, help="seconds")
    ap.add_argument("--train-windows", type=int, default=3000)
    ap.add_argument("--contamination", type=float, default=0.01, help="target false-positive rate")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args(argv)
    out = Path(args.out)
    gen = Generator(seed=args.seed)
    mean = args.rate * args.window

    # 1. fit on normal traffic (fill values first estimated on a pilot sample)
    pilot = simulate(gen, 500, mean, None, (0.0, math.nan))
    fill = (float(pilot["nb_echecs"].sum() / max(pilot["tentatives"].sum(), 1)),
            float(np.nanmedian(pilot["temps_reponse_moyen"])))
    train = simulate(gen, args.train_windows, mean, None, fill)
    x = to_matrix(train)
    scaler = RobustScaler().fit(x)
    model = IsolationForest(n_estimators=300, contamination=args.contamination,
                            random_state=args.seed).fit(scaler.transform(x))
    bundle = {"scaler": scaler, "model": model, "features": FEATURES, "fill_taux_echec": fill[0],
              "fill_temps_reponse": fill[1], "window_seconds": args.window, "rate": args.rate,
              "trained_at": datetime.now(timezone.utc).isoformat(), "source": "simulated stream"}

    # 2. evaluate on held-out windows: normal traffic + each incident type. Payment incidents at several
    #    intensities (a 20 s incident only partly covers the 15 s windows around it).
    normal = simulate(gen, 1000, mean, None, fill)
    parts = [simulate(gen, 20, mean * k, "payment", fill).assign(type="payment") for k in (2, 3, 5, 8, 10, 13)]
    parts += [simulate(gen, 60, mean * INCIDENT_RATE[k], k, fill).assign(type=k) for k in ("fraud", "slow-api", "outage")]
    incidents = pd.concat(parts, ignore_index=True)
    test = pd.concat([normal.assign(y=0, type="normal"), incidents.assign(y=1)], ignore_index=True)
    y = test["y"].to_numpy()
    flux = scores(bundle, test)
    rule = test["alerte_regle"].to_numpy()
    metrics = {
        "fenetre_s": args.window, "debit_evt_s": args.rate, "fenetres_entrainement": len(train),
        "test": test["type"].value_counts().to_dict(),
        "seuil": round(float(-model.offset_), 4),
        "regle_alerte_10pct": evaluate(y, rule),
        "isolation_forest_flux": evaluate(y, flux),
        "rappel_par_type": {t: {"isolation_forest_flux": round(float(flux[test["type"] == t].mean()), 3),
                                "regle_alerte_10pct": round(float(rule[test["type"] == t].mean()), 3)}
                            for t in ["payment", "fraud", "slow-api", "outage"]},
        "faux_positifs_trafic_normal": round(float(flux[test["type"] == "normal"].mean()), 3),
    }
    old = out / "model.joblib"
    if old.exists():
        metrics["isolation_forest_batch"] = evaluate(y, scores(joblib.load(old), test))
    out.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, out / "model_stream.joblib")
    (out / "metrics_stream.json").write_text(json.dumps(metrics, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(metrics, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
