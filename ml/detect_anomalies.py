"""ShopLog Insight - unsupervised detection of abnormal 15-minute windows (CRISP-DM).

Business question: flag the periods where the e-commerce platform behaves abnormally
(payment incident, error burst, traffic spike, fraud wave) without hand-tuned thresholds.

    docker build -t shoplog-ml ml
    docker run --rm -v "$PWD/data/powerbi:/data:ro" -v "$PWD/ml/output:/out" shoplog-ml

Input : /data/logs.csv   (export of Elasticsearch by scripts/export_powerbi.py, duplicates removed)
Output: /out/anomalies_15min.csv  one row per non-empty window: features, score, anomaly flag
        /out/metrics.json         comparison with the reference alert rule
        /out/anomalies.png        time series with the detected anomalies
        /out/model.joblib         fitted scaler + Isolation Forest
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import joblib
import matplotlib
import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.metrics import precision_score, recall_score, f1_score
from sklearn.preprocessing import RobustScaler

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

WINDOW = "15min"
MIN_ATTEMPTS = 5          # same idea as the alert rule's min_count: ignore 1/1 = 100 %
RULE_RATE = 0.10          # alert rule "Pic d'erreurs de paiement": failed / attempts > 10 %
INCIDENT_RATE = 0.25      # major incident (ground truth): >= 25 % failures ...
INCIDENT_ATTEMPTS = 20    # ... on at least 20 payment attempts in the window
CONTAMINATION = 0.03      # expected share of abnormal windows
SEED = 42

FEATURES = ["nb_logs", "nb_transactions", "taux_echec", "nb_erreurs", "taux_erreur",
            "temps_reponse_moyen", "nb_fraudes", "utilisateurs"]


# -- 2. data understanding / 3. data preparation --------------------------------------
def load(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, encoding="utf-8-sig", low_memory=False)
    df["ts"] = pd.to_datetime(df["@timestamp"], errors="coerce")
    return df.dropna(subset=["ts"])


def build_windows(df: pd.DataFrame) -> pd.DataFrame:
    g = df.set_index("ts")
    tx = g[g["log_type"] == "transaction"]
    win = pd.DataFrame({
        "nb_logs": g.resample(WINDOW).size(),
        "nb_transactions": tx.resample(WINDOW).size(),
        "nb_echecs": tx["status"].eq("failed").resample(WINDOW).sum(),
        "tentatives": tx["status"].isin(["success", "failed"]).resample(WINDOW).sum(),  # RG-09
        "nb_erreurs": g["level"].isin(["ERROR", "CRITICAL"]).resample(WINDOW).sum(),
        "temps_reponse_moyen": g["response_time_ms"].resample(WINDOW).mean(),
        "nb_fraudes": g["log_type"].eq("fraud").resample(WINDOW).sum(),
        "utilisateurs": g["user_id"].resample(WINDOW).nunique(),
    }).fillna({"nb_transactions": 0, "nb_echecs": 0, "tentatives": 0})
    win = win[win["nb_logs"] > 0].copy()

    # failure rate only where it is meaningful (>= MIN_ATTEMPTS attempts), else the overall rate
    overall = win["nb_echecs"].sum() / max(win["tentatives"].sum(), 1)
    enough = win["tentatives"] >= MIN_ATTEMPTS
    win["taux_echec"] = np.where(enough, win["nb_echecs"] / win["tentatives"].clip(lower=1), overall)
    win["taux_erreur"] = win["nb_erreurs"] / win["nb_logs"]
    # Windows without any performance log have no response time. Filling them all with the median
    # creates an artificial spike (2/3 of the windows on one value): every real value then lies in a
    # sparse region and is easy to isolate. Draw the missing values from the observed ones instead.
    win["rt_observe"] = win["temps_reponse_moyen"].notna()
    observed = win.loc[win["rt_observe"], "temps_reponse_moyen"].to_numpy()
    missing = ~win["rt_observe"]
    if len(observed):
        win.loc[missing, "temps_reponse_moyen"] = np.random.default_rng(SEED).choice(observed, missing.sum())

    rate = win["nb_echecs"] / win["tentatives"].clip(lower=1)
    # the business alert rule applied to each window (what the alert-worker would raise)
    win["alerte_regle"] = (enough & (rate > RULE_RATE)).astype(int)
    # ground truth: the major payment incidents (scenario T-09, 30 % of refused payments)
    win["incident_majeur"] = ((win["tentatives"] >= INCIDENT_ATTEMPTS) & (rate >= INCIDENT_RATE)).astype(int)
    return win


# -- 4. modelling ------------------------------------------------------------------------
def observed_values(win: pd.DataFrame, col: str, transformed: pd.Series) -> np.ndarray:
    """Values of `col` that were measured, not filled (windows with at least one response time)."""
    if col == "temps_reponse_moyen" and "rt_observe" in win:
        return transformed[win["rt_observe"]].to_numpy()
    return transformed.to_numpy()


def fit(win: pd.DataFrame):
    x = win[FEATURES].astype(float).copy()
    for c in ["nb_logs", "nb_transactions", "nb_erreurs", "nb_fraudes", "utilisateurs"]:
        x[c] = np.log1p(x[c])                     # counts are heavy-tailed
    scaler = RobustScaler().fit(x)
    # A column whose IQR is 0 keeps scale 1 in RobustScaler (not scaled at all). The Isolation Forest
    # is scale-invariant, but the explanation (largest |z|) is not: use the spread of the observed values.
    for i, col in enumerate(FEATURES):
        q1, q3 = np.nanpercentile(x[col], [25, 75])
        if q3 - q1 == 0:
            observed = observed_values(win, col, x[col])
            iqr = np.subtract(*np.nanpercentile(observed, [75, 25])) if len(observed) else 0
            scaler.scale_[i] = iqr if iqr > 0 else (float(np.nanstd(observed)) or 1.0)
    xs = scaler.transform(x)
    model = IsolationForest(n_estimators=300, contamination=CONTAMINATION, random_state=SEED).fit(xs)
    score = -model.score_samples(xs)              # higher = more abnormal
    flag = (model.predict(xs) == -1).astype(int)
    z = pd.DataFrame(xs, index=win.index, columns=FEATURES)
    return scaler, model, score, flag, z


def baseline_zscore(win: pd.DataFrame, k: float = 3.0) -> np.ndarray:
    """Naive baseline: a window is abnormal if one feature is more than k std away."""
    x = win[FEATURES].astype(float)
    z = (x - x.mean()) / x.std(ddof=0).replace(0, 1)
    return (z.abs() > k).any(axis=1).astype(int).to_numpy()


def explain(z_row: pd.Series, top: int = 2) -> str:
    names = {"nb_logs": "volume", "nb_transactions": "transactions", "taux_echec": "taux d'échec",
             "nb_erreurs": "erreurs", "taux_erreur": "taux d'erreur", "temps_reponse_moyen": "temps de réponse",
             "nb_fraudes": "fraudes", "utilisateurs": "utilisateurs"}
    best = z_row.abs().sort_values(ascending=False).head(top)
    return ", ".join(f"{names[k]} {'élevé' if z_row[k] > 0 else 'faible'}" for k in best.index)


# -- 5. evaluation -------------------------------------------------------------------------
def evaluate(y_ref, y_pred) -> dict:
    return {"precision": round(float(precision_score(y_ref, y_pred, zero_division=0)), 3),
            "rappel": round(float(recall_score(y_ref, y_pred, zero_division=0)), 3),
            "f1": round(float(f1_score(y_ref, y_pred, zero_division=0)), 3),
            "fenetres_signalees": int(np.sum(y_pred))}


def plot(win: pd.DataFrame, out: Path) -> None:
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(11, 5.5), sharex=True)
    a1.bar(win.index, win["nb_logs"], width=0.008, color="#94A3B8", label="logs par fenêtre de 15 min")
    an = win[win["anomalie"] == 1]
    a1.scatter(an.index, an["nb_logs"], color="#DC2626", zorder=3, label="anomalie détectée")
    a1.set_ylabel("Logs"); a1.legend(loc="upper left", frameon=False)
    ok = win[win["tentatives"] >= MIN_ATTEMPTS]
    a2.scatter(ok.index, ok["taux_echec"] * 100, s=8, color="#2563EB",
               label=f"taux d'échec (fenêtres d'au moins {MIN_ATTEMPTS} paiements)")
    a2.axhline(RULE_RATE * 100, color="#F59E0B", ls="--", lw=1, label="seuil de la règle (10 %)")
    an_ok = an[an["tentatives"] >= MIN_ATTEMPTS]
    a2.scatter(an_ok.index, an_ok["taux_echec"] * 100, color="#DC2626", zorder=3)
    a2.set_ylabel("Échec (%)"); a2.legend(loc="upper left", frameon=False)
    for a in (a1, a2):
        a.spines[["top", "right"]].set_visible(False)
    fig.suptitle("Fenêtres anormales détectées par Isolation Forest", x=0.01, ha="left", fontsize=12)
    fig.tight_layout()
    fig.savefig(out, dpi=150)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="/data/logs.csv")
    ap.add_argument("--out", default="/out")
    args = ap.parse_args(argv)
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)

    df = load(Path(args.input))
    win = build_windows(df)
    scaler, model, score, flag, z = fit(win)
    win["score_anomalie"] = np.round(score, 4)
    win["anomalie"] = flag
    win["explication"] = [explain(z.loc[i]) if f else "" for i, f in zip(win.index, flag)]

    y = win["incident_majeur"].to_numpy()
    metrics = {
        "logs": int(len(df)), "fenetres": int(len(win)), "fenetre": WINDOW,
        "incidents_majeurs": int(y.sum()),
        "regle_alerte_10pct": evaluate(y, win["alerte_regle"].to_numpy()),
        "baseline_zscore": evaluate(y, baseline_zscore(win)),
        "isolation_forest": evaluate(y, flag),
        "anomalies": [{"debut": i.strftime("%Y-%m-%d %H:%M"), "score": float(r.score_anomalie),
                       "nb_logs": int(r.nb_logs), "taux_echec": round(float(r.taux_echec), 3),
                       "alerte_regle": int(r.alerte_regle), "incident_majeur": int(r.incident_majeur),
                       "explication": r.explication}
                      for i, r in win[win["anomalie"] == 1].sort_values("score_anomalie", ascending=False).iterrows()],
    }
    win.reset_index().rename(columns={"ts": "debut_fenetre"}).to_csv(out / "anomalies_15min.csv", index=False)
    (out / "metrics.json").write_text(json.dumps(metrics, indent=2, ensure_ascii=False), encoding="utf-8")
    joblib.dump({"scaler": scaler, "model": model, "features": FEATURES}, out / "model.joblib")
    plot(win, out / "anomalies.png")
    print(json.dumps({k: v for k, v in metrics.items() if k != "anomalies"}, indent=2, ensure_ascii=False))
    for a in metrics["anomalies"]:
        print(a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
