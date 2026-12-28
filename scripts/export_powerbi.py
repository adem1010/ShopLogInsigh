#!/usr/bin/env python3
"""Export every log from Elasticsearch to a CSV file for Power BI.

Uses the Elasticsearch SQL API with cursor pagination, so it is not limited to
10 000 rows. Standard library only (no pip install needed).

    python scripts/export_powerbi.py                      # -> data/powerbi/logs.csv + errors.csv
    python scripts/export_powerbi.py --es http://localhost:9200 --out data/powerbi

    python scripts/export_powerbi.py --open                # + opens Power BI already connected

Rows are cleaned for Power BI: timestamps as "YYYY-MM-DD HH:MM:SS" (UTC, auto-detected
as Date/Time) and duplicates (same log imported twice under another file_id) removed.
A ShopLog.pbids file is written next to the CSV: double-click it (or use --open) and
Power BI Desktop opens with the CSV connection ready, just click "Charger".
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

LOG_COLUMNS = [
    "@timestamp", "level", "service", "log_type", "message", "trace_id",
    "order_id", "user_id", "amount", "payment_method", "status",
    "http_status", "endpoint", "product_id", "error_code",
    "session_id", "event", "client_ip", "response_time_ms", "db_latency_ms",
    "reason", "risk_score", "file_id",
    "geo.country_name", "geo.city_name", "geo.latitude", "geo.longitude",
]

EXPORTS = {
    # file name -> (index pattern, columns or None for "all columns of the index")
    "logs.csv": ("logs-ecommerce-*", LOG_COLUMNS),
    "errors.csv": ("logs-errors", None),
}

PAGE_SIZE = 1000


def _post(es: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(
        es.rstrip("/") + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"Erreur Elasticsearch {exc.code} : {exc.read().decode(errors='replace')[:500]}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Elasticsearch injoignable sur {es} : {exc.reason}") from exc


def _index_columns(es: str, index: str) -> list[str]:
    """Scalar columns of an index (objects / geo shapes / multi-field sub-keys skipped)."""
    res = _post(es, "/_sql?format=json", {"query": f'DESCRIBE "{index}"'})
    cols = []
    for name, sql_type, mapping in res["rows"]:
        if sql_type in ("STRUCT", "GEOMETRY", "NESTED") or name.endswith((".keyword", ".raw")):
            continue
        cols.append(name)
    return cols


def _clean(value):
    if value is None:
        return ""
    if isinstance(value, str) and len(value) >= 19 and value[10:11] == "T" and value[4:5] == "-":
        return value[:19].replace("T", " ")  # 2026-11-25T13:02:05.238Z -> 2026-11-25 13:02:05
    return value


def export(es: str, index: str, columns: list[str] | None, dest: Path, dedupe: bool = True) -> int:
    columns = columns or _index_columns(es, index)
    if not columns:
        print(f"  {index} : aucune colonne, ignoré")
        return 0
    select = ", ".join(f'"{c}"' for c in columns)
    order = ' ORDER BY "@timestamp"' if "@timestamp" in columns else ""
    res = _post(es, "/_sql?format=json",
                {"query": f'SELECT {select} FROM "{index}"{order}', "fetch_size": PAGE_SIZE})
    names = [c["name"] for c in res["columns"]]
    key_idx = [i for i, n in enumerate(names) if n != "file_id"]
    seen: set = set()
    count = 0
    with dest.open("w", newline="", encoding="utf-8-sig") as fh:  # BOM: accents OK in Power BI / Excel
        writer = csv.writer(fh)
        writer.writerow(names)
        while True:
            for row in res.get("rows", []):
                row = [_clean(v) for v in row]
                if dedupe:
                    key = tuple(str(row[i]) for i in key_idx)
                    if key in seen:
                        continue
                    seen.add(key)
                writer.writerow(row)
                count += 1
            cursor = res.get("cursor")
            if not cursor:
                break
            res = _post(es, "/_sql?format=json", {"cursor": cursor})
    return count


def _windows_path(path: Path) -> str:
    """Path as Windows sees it (WSL -> \\\\wsl.localhost\\...), or unchanged elsewhere."""
    if shutil.which("wslpath"):
        return subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True, check=True).stdout.strip()
    return str(path)


def write_pbids(csv_path: Path, dest: Path) -> None:
    pbids = {"version": "0.1", "connections": [{
        "details": {"protocol": "file", "address": {"path": _windows_path(csv_path.resolve())}},
        "options": {}, "mode": None,
    }]}
    dest.write_text(json.dumps(pbids, indent=2), encoding="utf-8")


def open_in_windows(path: Path) -> None:
    target = _windows_path(path.resolve())
    if shutil.which("powershell.exe"):
        subprocess.run(["powershell.exe", "-NoProfile", "-Command", f"Start-Process -FilePath '{target}'"], check=False)
    elif sys.platform == "win32":
        os.startfile(target)  # type: ignore[attr-defined]
    else:
        print(f"Ouvrez {target} sous Windows pour lancer Power BI.")


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--es", default=os.environ.get("ES_EXPORT_HOST", "http://localhost:9200"))
    parser.add_argument("--out", default=str(root / "data" / "powerbi"))
    parser.add_argument("--keep-duplicates", action="store_true", help="ne pas supprimer les doublons")
    parser.add_argument("--open", action="store_true", help="ouvrir Power BI Desktop sur logs.csv")
    args = parser.parse_args(argv)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for filename, (index, columns) in EXPORTS.items():
        dest = out / filename
        n = export(args.es, index, columns, dest, dedupe=not args.keep_duplicates)
        print(f"  {index:<18} -> {dest}  ({n} lignes)")
    pbids = out / "ShopLog.pbids"
    write_pbids(out / "logs.csv", pbids)
    print(f"  Power BI           -> {pbids}")
    if args.open:
        open_in_windows(pbids)
    return 0


if __name__ == "__main__":
    sys.exit(main())
