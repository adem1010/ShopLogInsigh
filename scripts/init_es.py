#!/usr/bin/env python3
"""Install the ShopLog Insight index templates into Elasticsearch.

Run automatically by the webapp container before Gunicorn starts, and can be
run by hand:  python scripts/init_es.py --es http://localhost:9200

Templates only apply to indices created afterwards. To give existing
logs-ecommerce-* indices the stemming analyzer and the `.stem` sub-fields
(search by root), run once:
    python scripts/init_es.py --upgrade-existing
Each index is closed for a moment to add the analyzer, then its documents are
re-indexed in place (update_by_query) so the new sub-fields are filled.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

TEMPLATES = {
    "logs-ecommerce": "logs-ecommerce-template.json",
    "logs-errors": "logs-errors-template.json",
    "ml-scores": "ml-scores-template.json",
}


def _template_dir() -> Path:
    env = os.environ.get("ES_TEMPLATE_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "elasticsearch"


def install_templates(es, template_dir: Path | None = None) -> list[str]:
    """Put every index template; returns the names installed."""
    template_dir = template_dir or _template_dir()
    installed = []
    for name, filename in TEMPLATES.items():
        body = json.loads((template_dir / filename).read_text(encoding="utf-8"))
        es.indices.put_index_template(
            name=name,
            index_patterns=body["index_patterns"],
            template=body["template"],
            priority=body.get("priority", 500),
            meta=body.get("_meta"),
        )
        installed.append(name)
    return installed


def upgrade_existing(es, template_dir: Path | None = None, pattern: str = "logs-ecommerce-*") -> list[str]:
    """Add the template's analyzers and stemmed sub-fields to indices that already exist."""
    template_dir = template_dir or _template_dir()
    tpl = json.loads((template_dir / TEMPLATES["logs-ecommerce"]).read_text(encoding="utf-8"))["template"]
    analysis = tpl["settings"]["analysis"]
    wanted = {name: spec for name, spec in tpl["mappings"]["properties"].items()
              if "stem" in spec.get("fields", {})}
    upgraded = []
    for index in sorted(es.indices.get(index=pattern, ignore_unavailable=True, allow_no_indices=True)):
        settings = es.indices.get_settings(index=index)[index]["settings"]["index"]
        have = settings.get("analysis", {}).get("analyzer", {})
        if any(a not in have for a in analysis["analyzer"]):
            es.indices.close(index=index)  # analyzers can only be added to a closed index
            try:
                es.indices.put_settings(index=index, settings={"analysis": analysis})
            finally:
                es.indices.open(index=index, wait_for_active_shards="1")
        current = es.indices.get_mapping(index=index)[index]["mappings"].get("properties", {})
        props = {}
        for name, spec in wanted.items():
            cur = current.get(name)
            if cur is None:
                props[name] = spec
            elif "stem" not in cur.get("fields", {}):
                props[name] = {**cur, "fields": {**cur.get("fields", {}), "stem": spec["fields"]["stem"]}}
        if not props:
            continue
        es.indices.put_mapping(index=index, properties=props)
        es.update_by_query(index=index, conflicts="proceed", refresh=True, wait_for_completion=True,
                           slices="auto")
        upgraded.append(index)
    return upgraded


def wait_for_es(es, timeout: int = 120) -> None:
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            es.cluster.health(wait_for_status="yellow", timeout="5s")
            return
        except Exception as exc:  # noqa: BLE001 - we report the last error
            last_err = exc
            time.sleep(2)
    raise RuntimeError(f"Elasticsearch not reachable after {timeout}s: {last_err}")


def main(argv=None) -> int:
    from elasticsearch import Elasticsearch

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--es", default=os.environ.get("ES_HOST", "http://localhost:9200"))
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--upgrade-existing", action="store_true",
                        help="also add the stemming analyzer/sub-fields to existing logs-ecommerce-* indices")
    args = parser.parse_args(argv)

    es = Elasticsearch(args.es, request_timeout=10)
    try:
        wait_for_es(es, args.timeout)
        names = install_templates(es)
        upgraded = upgrade_existing(es) if args.upgrade_existing else []
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"level": "ERROR", "logger": "init_es", "message": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps({"level": "INFO", "logger": "init_es", "message": "index templates installed",
                      "context": {"templates": names, "upgraded": upgraded, "es": args.es}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
