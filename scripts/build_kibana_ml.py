#!/usr/bin/env python3
"""Kibana saved objects of the real-time ML dashboard (index ml-scores-*, written by streaming/stream_ml.py).

Writes kibana/ml-stream.ndjson (imported by the kibana-init service):
  python3 scripts/build_kibana_ml.py
  curl -X POST "localhost:5601/api/saved_objects/_import?overwrite=true" -H "kbn-xsrf: true" \
       --form file=@kibana/ml-stream.ndjson
"""
import json
from pathlib import Path

DATA_VIEW = "ml-scores"
OUT = Path(__file__).resolve().parent.parent / "kibana" / "ml-stream.ndjson"
REF = [{"name": "kibanaSavedObjectMeta.searchSourceJSON.index", "type": "index-pattern", "id": DATA_VIEW}]


def search_source(kuery=""):
    return json.dumps({"query": {"query": kuery, "language": "kuery"}, "filter": [],
                       "indexRefName": "kibanaSavedObjectMeta.searchSourceJSON.index"})


def date_histogram(agg_id="9"):
    return {"id": agg_id, "enabled": True, "type": "date_histogram", "schema": "segment",
            "params": {"field": "@timestamp", "interval": "auto", "min_doc_count": 1, "extended_bounds": {},
                       "useNormalizedEsInterval": True, "scaleMetricValues": False, "drop_partials": False}}


def metric(agg_id, agg, field, label):
    return {"id": agg_id, "enabled": True, "type": agg, "schema": "metric",
            "params": {"field": field, "customLabel": label}}


def xy_params(kind, series, value_title, color_threshold=None):
    """kind: line | histogram; series: [(agg_id, label, chart_type)]."""
    params = {
        "type": kind, "grid": {"categoryLines": False, "valueAxis": "ValueAxis-1"},
        "categoryAxes": [{"id": "CategoryAxis-1", "type": "category", "position": "bottom", "show": True, "style": {},
                          "scale": {"type": "linear"}, "labels": {"show": True, "filter": True, "truncate": 100},
                          "title": {}}],
        "valueAxes": [{"id": "ValueAxis-1", "name": "LeftAxis-1", "type": "value", "position": "left", "show": True,
                       "style": {}, "scale": {"type": "linear", "mode": "normal"},
                       "labels": {"show": True, "rotate": 0, "filter": False, "truncate": 100},
                       "title": {"text": value_title}}],
        "seriesParams": [{"show": True, "type": t, "mode": "normal", "data": {"label": label, "id": agg_id},
                          "valueAxis": "ValueAxis-1", "drawLinesBetweenPoints": True, "lineWidth": 2,
                          "interpolate": "linear", "showCircles": t == "line"} for agg_id, label, t in series],
        "addTooltip": True, "addLegend": len(series) > 1, "legendPosition": "top", "times": [],
        "addTimeMarker": False, "labels": {"show": False}, "detailedTooltip": True,
        "palette": {"type": "palette", "name": "default"}, "isVislibVis": True, "fittingFunction": "linear",
        "radiusRatio": 9,
        "thresholdLine": {"show": False, "value": 0, "width": 1, "style": "dashed", "color": "#E7664C"},
    }
    return params


def visualization(vid, title, vis_type, aggs, params, kuery="", description=""):
    vis_state = {"title": title, "type": vis_type, "aggs": aggs, "params": params}
    return {"type": "visualization", "id": vid, "attributes": {
        "title": title, "description": description, "version": 1, "uiStateJSON": "{}",
        "visState": json.dumps(vis_state), "kibanaSavedObjectMeta": {"searchSourceJSON": search_source(kuery)}},
        "references": REF}


objects = [
    {"type": "index-pattern", "id": DATA_VIEW,
     "attributes": {"title": "ml-scores-*", "timeFieldName": "@timestamp",
                    "name": "ShopLog — scores ML du flux"}, "references": []},

    visualization(
        "ml-score-vs-threshold", "Score d'anomalie et seuil du modèle", "line",
        [metric("1", "max", "score_anomalie", "Score d'anomalie"), metric("2", "max", "seuil", "Seuil"), date_histogram()],
        xy_params("line", [("1", "Score d'anomalie", "line"), ("2", "Seuil", "line")], "Score"),
        description="Une fenêtre est anormale quand le score dépasse le seuil (Isolation Forest)"),

    visualization(
        "ml-anomalous-windows", "Fenêtres anormales", "histogram",
        [metric("1", "sum", "anomalie", "Fenêtres anormales (ML)"),
         metric("2", "sum", "alerte_regle", "Fenêtres en alerte (règle 10 %)"), date_histogram()],
        xy_params("histogram", [("1", "Fenêtres anormales (ML)", "histogram"),
                                ("2", "Fenêtres en alerte (règle 10 %)", "histogram")], "Fenêtres")),

    visualization(
        "ml-traffic", "Trafic par fenêtre de 15 s", "line",
        [metric("1", "avg", "nb_logs", "Logs par fenêtre"), metric("2", "avg", "nb_erreurs", "Erreurs par fenêtre"),
         date_histogram()],
        xy_params("line", [("1", "Logs par fenêtre", "line"), ("2", "Erreurs par fenêtre", "line")], "Évènements")),

    visualization(
        "ml-failure-rate", "Taux d'échec de paiement (0 à 1)", "line",
        [{"id": "1", "enabled": True, "type": "max", "schema": "metric",
          "params": {"field": "taux_echec", "customLabel": "Taux d'échec max"}}, date_histogram()],
        xy_params("line", [("1", "Taux d'échec max", "line")], "Taux d'échec")),

    visualization(
        "ml-latency", "Temps de réponse moyen (ms)", "line",
        [metric("1", "max", "temps_reponse_moyen", "Temps de réponse"), date_histogram()],
        xy_params("line", [("1", "Temps de réponse", "line")], "ms")),

    visualization(
        "ml-anomaly-count", "Anomalies détectées", "metric",
        [{"id": "1", "enabled": True, "type": "count", "schema": "metric", "params": {"customLabel": "Fenêtres anormales"}}],
        {"addTooltip": True, "addLegend": False, "type": "metric",
         "metric": {"percentageMode": False, "useRanges": False, "colorSchema": "Green to Red",
                    "metricColorMode": "None", "colorsRange": [{"from": 0, "to": 10000}],
                    "labels": {"show": True}, "invertColors": False,
                    "style": {"bgFill": "#000", "bgColor": False, "labelColor": False, "subText": "", "fontSize": 48}}},
        kuery="anomalie : 1"),

    {"type": "search", "id": "ml-anomaly-list", "attributes": {
        "title": "Fenêtres anormales — détail", "description": "", "hits": 0,
        "columns": ["score_anomalie", "explication", "nb_logs", "taux_echec", "nb_erreurs", "temps_reponse_moyen",
                    "nb_fraudes", "alerte_regle"],
        "sort": [["@timestamp", "desc"]], "version": 1,
        "kibanaSavedObjectMeta": {"searchSourceJSON": search_source("anomalie : 1")}},
     "references": REF},
]

layout = [("visualization", "ml-anomaly-count", 0, 0, 10, 12), ("visualization", "ml-score-vs-threshold", 10, 0, 38, 12),
          ("visualization", "ml-anomalous-windows", 0, 12, 24, 12), ("visualization", "ml-traffic", 24, 12, 24, 12),
          ("visualization", "ml-failure-rate", 0, 24, 24, 12), ("visualization", "ml-latency", 24, 24, 24, 12),
          ("search", "ml-anomaly-list", 0, 36, 48, 16)]
panels, refs = [], []
for i, (kind, oid, x, y, w, h) in enumerate(layout, start=1):
    panels.append({"version": "8.15.3", "type": kind, "gridData": {"x": x, "y": y, "w": w, "h": h, "i": str(i)},
                   "panelIndex": str(i), "embeddableConfig": {}, "panelRefName": f"panel_{i}"})
    refs.append({"name": f"panel_{i}", "type": kind, "id": oid})

objects.append({"type": "dashboard", "id": "shoplog-ml-stream", "attributes": {
    "title": "ShopLog Insight — ML temps réel (Kafka)",
    "description": "Isolation Forest appliqué aux fenêtres de 15 s du flux Kafka ecommerce-logs",
    "panelsJSON": json.dumps(panels),
    "optionsJSON": json.dumps({"useMargins": True, "syncColors": False, "hidePanelTitles": False}),
    "version": 1, "timeRestore": True, "timeFrom": "now-30m", "timeTo": "now",
    "refreshInterval": {"pause": False, "value": 10000},
    "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps({"query": {"query": "", "language": "kuery"}, "filter": []})}},
    "references": refs})

OUT.write_text("".join(json.dumps(o, ensure_ascii=False) + "\n" for o in objects), encoding="utf-8")
print(f"{len(objects)} saved objects -> {OUT}")
