#!/usr/bin/env python3
"""Source of the Kibana saved objects (data view + 3 visualizations + dashboard).

Writes kibana/generated.ndjson. The committed kibana/export.ndjson is the export
made by Kibana itself after importing this file (see README, "Kibana"):
  python3 scripts/build_kibana_export.py
  curl -X POST "localhost:5601/api/saved_objects/_import?overwrite=true" -H "kbn-xsrf: true" \
       --form file=@kibana/generated.ndjson
"""
import json
from pathlib import Path

DATA_VIEW = "logs-ecommerce"
OUT = Path(__file__).resolve().parent.parent / "kibana" / "generated.ndjson"


def axis_params(kind, value_title, horizontal=False):
    cat_pos, val_pos = ("left", "bottom") if horizontal else ("bottom", "left")
    return {
        "type": kind, "grid": {"categoryLines": False, "valueAxis": "ValueAxis-1"},
        "categoryAxes": [{"id": "CategoryAxis-1", "type": "category", "position": cat_pos, "show": True, "style": {},
                          "scale": {"type": "linear"}, "labels": {"show": True, "filter": True, "truncate": 100},
                          "title": {}}],
        "valueAxes": [{"id": "ValueAxis-1", "name": "LeftAxis-1", "type": "value", "position": val_pos, "show": True,
                       "style": {}, "scale": {"type": "linear", "mode": "normal"},
                       "labels": {"show": True, "rotate": 0, "filter": False, "truncate": 100},
                       "title": {"text": value_title}}],
        "seriesParams": [{"show": True, "type": "line" if kind == "line" else "histogram", "mode": "normal",
                          "data": {"label": value_title, "id": "1"}, "valueAxis": "ValueAxis-1",
                          "drawLinesBetweenPoints": True, "lineWidth": 2, "interpolate": "linear",
                          "showCircles": True}],
        "addTooltip": True, "addLegend": False, "legendPosition": "right", "times": [], "addTimeMarker": False,
        "thresholdLine": {"show": False, "value": 10, "width": 1, "style": "full", "color": "#E7664C"},
        "labels": {"show": False}, "detailedTooltip": True, "palette": {"type": "palette", "name": "default"},
        "isVislibVis": True, "fittingFunction": "zero", "radiusRatio": 9,
    }


def visualization(vid, title, vis_type, aggs, params, kuery):
    vis_state = {"title": title, "type": vis_type, "aggs": aggs, "params": params}
    search = {"query": {"query": kuery, "language": "kuery"}, "filter": [],
              "indexRefName": "kibanaSavedObjectMeta.searchSourceJSON.index"}
    return {"type": "visualization", "id": vid, "attributes": {
        "title": title, "description": "", "version": 1, "uiStateJSON": "{}",
        "visState": json.dumps(vis_state), "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps(search)}},
        "references": [{"name": "kibanaSavedObjectMeta.searchSourceJSON.index", "type": "index-pattern", "id": DATA_VIEW}]}


COUNT = {"id": "1", "enabled": True, "type": "count", "schema": "metric", "params": {}}

objects = [
    {"type": "index-pattern", "id": DATA_VIEW,
     "attributes": {"title": "logs-ecommerce-*", "timeFieldName": "@timestamp", "name": "ShopLog — logs e-commerce"},
     "references": []},
    visualization(
        "shoplog-tx-per-hour", "Transactions par heure", "line",
        [COUNT, {"id": "2", "enabled": True, "type": "date_histogram", "schema": "segment",
                 "params": {"field": "@timestamp", "interval": "h", "min_doc_count": 1, "extended_bounds": {},
                            "useNormalizedEsInterval": True, "scaleMetricValues": False, "drop_partials": False}}],
        axis_params("line", "Transactions"), "log_type : \"transaction\""),
    visualization(
        "shoplog-errors-by-type", "Erreurs par type", "pie",
        [COUNT, {"id": "2", "enabled": True, "type": "terms", "schema": "segment",
                 "params": {"field": "error_code", "size": 10, "order": "desc", "orderBy": "1",
                            "otherBucket": True, "otherBucketLabel": "Autres", "missingBucket": False}}],
        {"type": "pie", "addTooltip": True, "addLegend": True, "legendPosition": "right", "isDonut": True,
         "labels": {"show": True, "values": True, "last_level": True, "truncate": 100},
         "palette": {"type": "palette", "name": "default"}, "distinctColors": True,
         "legendDisplay": "show", "legendSize": "auto"},
        "log_type : \"error\""),
    visualization(
        "shoplog-top-products-errors", "Top 10 des produits en erreur", "horizontal_bar",
        [COUNT, {"id": "2", "enabled": True, "type": "terms", "schema": "segment",
                 "params": {"field": "product_id", "size": 10, "order": "desc", "orderBy": "1",
                            "otherBucket": False, "missingBucket": False}}],
        axis_params("histogram", "Erreurs", horizontal=True), "log_type : \"error\" and product_id : *"),
]

panels, refs = [], []
layout = [("shoplog-tx-per-hour", 0, 0, 48, 14), ("shoplog-errors-by-type", 0, 14, 20, 16),
          ("shoplog-top-products-errors", 20, 14, 28, 16)]
for i, (vid, x, y, w, h) in enumerate(layout, start=1):
    panels.append({"version": "8.15.3", "type": "visualization", "gridData": {"x": x, "y": y, "w": w, "h": h, "i": str(i)},
                   "panelIndex": str(i), "embeddableConfig": {}, "panelRefName": f"panel_{i}"})
    refs.append({"name": f"panel_{i}", "type": "visualization", "id": vid})

objects.append({"type": "dashboard", "id": "shoplog-dashboard", "attributes": {
    "title": "ShopLog Insight — vue d'ensemble", "description": "Transactions, erreurs par type, produits en erreur",
    "panelsJSON": json.dumps(panels), "optionsJSON": json.dumps({"useMargins": True, "syncColors": False, "hidePanelTitles": False}),
    "version": 1, "timeRestore": True, "timeFrom": "now-24h", "timeTo": "now",
    "refreshInterval": {"pause": False, "value": 30000},
    "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps({"query": {"query": "", "language": "kuery"}, "filter": []})}},
    "references": refs})

OUT.write_text("".join(json.dumps(o, ensure_ascii=False) + "\n" for o in objects), encoding="utf-8")
print(f"{len(objects)} saved objects -> {OUT}")
