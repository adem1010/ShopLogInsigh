"""Upload validation (RG-01 to RG-04, RG-06) and normalisation for Logstash.

Everything here is pure Python working on local files, so it is fully
unit-testable without Elasticsearch / MongoDB.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterator

ALLOWED_EXTENSIONS = {"csv", "json", "txt"}
REQUIRED_FIELDS = ("timestamp", "level", "service")  # "@timestamp" is renamed to "timestamp"
PREVIEW_ROWS = 10
MAX_INVALID_SAMPLES = 20

# Column order of the normalised CSV read by logstash/pipeline/csv.conf (keep in sync!).
CANONICAL_FIELDS = [
    "row", "timestamp", "level", "service", "log_type", "message", "trace_id",
    "order_id", "user_id", "amount", "payment_method", "status",
    "http_status", "endpoint", "product_id", "error_code",
    "session_id", "event", "client_ip",
    "response_time_ms", "db_latency_ms",
    "reason", "risk_score",
]

# "<timestamp> <LEVEL> <service> <message>"  e.g. 2026-11-25T13:02:05Z ERROR payment-service Payment declined
TXT_LINE = re.compile(r"^(?P<timestamp>\S+)\s+(?P<level>[A-Za-z]+)\s+(?P<service>\S+)\s+(?P<message>.*)$")


class ValidationError(Exception):
    """The whole file is refused (nothing is indexed)."""

    def __init__(self, message: str, details: str | None = None):
        super().__init__(message)
        self.message = message
        self.details = details


@dataclass
class ValidationReport:
    ext: str
    columns: list[str] = field(default_factory=list)
    total_rows: int = 0
    valid_rows: int = 0
    invalid_rows: int = 0
    invalid_samples: list[dict] = field(default_factory=list)
    preview: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ext": self.ext, "columns": self.columns, "total_rows": self.total_rows,
            "valid_rows": self.valid_rows, "invalid_rows": self.invalid_rows,
            "invalid_samples": self.invalid_samples, "preview": self.preview,
        }


# -- simple checks --------------------------------------------------------------
def check_extension(filename: str) -> str:
    """RG-01: only csv / json / txt."""
    if not filename or "." not in filename:
        raise ValidationError("Extension manquante", "Formats acceptés : CSV, JSON, TXT")
    ext = filename.rsplit(".", 1)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValidationError(f"Extension .{ext} non autorisée", "Formats acceptés : CSV, JSON, TXT")
    return ext


def check_size(size: int, max_bytes: int) -> None:
    """RG-02: refused before any processing."""
    if size <= 0:
        raise ValidationError("Fichier vide")
    if size > max_bytes:
        raise ValidationError(
            f"Fichier trop volumineux ({size / 1024 / 1024:.1f} Mo)",
            f"Taille maximale : {max_bytes / 1024 / 1024:.0f} Mo",
        )


def sha256_file(path: str | os.PathLike, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def parse_timestamp(value) -> datetime | None:
    """Same formats as the Logstash `date` filter: ISO8601, 'yyyy-MM-dd HH:mm:ss', UNIX, UNIX_MS."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(seconds)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d{9,13}(\.\d+)?", text):
        return parse_timestamp(float(text))
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def validate_row(row: dict) -> str | None:
    """RG-03: returns the rejection reason, or None when the row is valid."""
    ts = row.get("timestamp")
    if ts is None or (isinstance(ts, str) and not ts.strip()):
        return "@timestamp manquant"
    if parse_timestamp(ts) is None:
        return "@timestamp invalide"
    for name in ("level", "service"):
        value = row.get(name)
        if value is None or not str(value).strip():
            return f"{name} manquant"
    return None


def normalise_keys(row: dict) -> dict:
    out = {}
    for key, value in row.items():
        if key is None:
            continue
        k = str(key).strip()
        if k.lower() in ("@timestamp", "timestamp"):
            # "@timestamp" wins over "timestamp" when both are present
            if k.startswith("@") or "timestamp" not in out:
                out["timestamp"] = value
            continue
        out[k.lower() if k.lower() in CANONICAL_FIELDS else k] = value
    if isinstance(out.get("level"), str):
        out["level"] = out["level"].strip().upper()
    return out


# -- row readers ----------------------------------------------------------------
def _open_text(path) -> str:
    raw = Path(path).read_bytes()
    if b"\x00" in raw[:4096]:
        raise ValidationError("Fichier binaire refusé", "Le contenu ne correspond pas à l'extension")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError("Encodage non UTF-8", str(exc)) from exc


def _iter_csv(text: str) -> tuple[list[str], Iterator[tuple[int, dict, str | None]]]:
    first_line = text.split("\n", 1)[0]
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    columns = [c.strip() for c in (reader.fieldnames or []) if c is not None]
    lowered = {c.lower() for c in columns}
    missing = [name for name, alts in (("@timestamp", {"@timestamp", "timestamp"}),
                                       ("level", {"level"}), ("service", {"service"}))
               if not lowered & alts]
    if not columns or missing:
        raise ValidationError(
            "Structure CSV invalide : colonnes obligatoires manquantes",
            "Colonnes manquantes : " + ", ".join(missing or ["@timestamp", "level", "service"]),
        )

    def rows():
        for n, rec in enumerate(reader, start=1):
            if None in rec:  # more values than columns
                yield n, normalise_keys(rec), "nombre de colonnes incorrect"
                continue
            clean = {k: (v.strip() if isinstance(v, str) else v) for k, v in rec.items()}
            clean = {k: v for k, v in clean.items() if v not in (None, "")}
            yield n, normalise_keys(clean), None

    return columns, rows()


def _iter_json(text: str) -> tuple[list[str], Iterator[tuple[int, dict, str | None]]]:
    stripped = text.strip()
    if not stripped:
        raise ValidationError("Fichier JSON vide")
    objects: list
    if stripped.startswith("["):
        try:
            objects = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValidationError("JSON malformé", f"ligne {exc.lineno}, colonne {exc.colno} : {exc.msg}") from exc
    else:  # JSON lines
        objects = []
        for lineno, line in enumerate(stripped.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                objects.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValidationError("JSON malformé", f"ligne {lineno}, colonne {exc.colno} : {exc.msg}") from exc
    if not isinstance(objects, list) or not all(isinstance(o, dict) for o in objects):
        raise ValidationError("Structure JSON invalide", "Attendu : un tableau d'objets ou un objet JSON par ligne")
    columns: list[str] = []
    for o in objects[:PREVIEW_ROWS]:
        for k in o:
            if k not in columns:
                columns.append(k)

    def rows():
        for n, obj in enumerate(objects, start=1):
            clean = {k: v for k, v in obj.items() if v is not None and v != ""}
            yield n, normalise_keys(clean), None

    return columns, rows()


def _iter_txt(text: str) -> tuple[list[str], Iterator[tuple[int, dict, str | None]]]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ValidationError("Fichier texte vide")
    if not any(TXT_LINE.match(ln.strip()) for ln in lines[:200]):
        raise ValidationError(
            "Format texte non reconnu",
            "Attendu : '<timestamp> <LEVEL> <service> <message>' sur chaque ligne",
        )

    def rows():
        for n, line in enumerate(lines, start=1):
            m = TXT_LINE.match(line.strip())
            if not m:
                yield n, {"message": line.strip()}, "ligne non conforme au format texte"
            else:
                yield n, normalise_keys(m.groupdict()), None

    return ["@timestamp", "level", "service", "message"], rows()


def iter_rows(path, ext: str):
    text = _open_text(path)
    return {"csv": _iter_csv, "json": _iter_json, "txt": _iter_txt}[ext](text)


def _display(row: dict) -> dict:
    return {("@timestamp" if k == "timestamp" else k): v for k, v in row.items()}


def analyze(path, ext: str) -> ValidationReport:
    """Validate structure (whole-file refusal) and count valid / invalid rows (RG-04)."""
    columns, rows = iter_rows(path, ext)
    report = ValidationReport(ext=ext, columns=columns)
    for n, row, parse_error in rows:
        report.total_rows += 1
        reason = parse_error or validate_row(row)
        if reason:
            report.invalid_rows += 1
            if len(report.invalid_samples) < MAX_INVALID_SAMPLES:
                report.invalid_samples.append({"row": n, "reason": reason})
        else:
            report.valid_rows += 1
        if len(report.preview) < PREVIEW_ROWS:
            report.preview.append({**_display(row), "_row": n, "_error": reason})
    if report.total_rows == 0:
        raise ValidationError("Aucune ligne de log dans le fichier")
    return report


# -- normalisation for Logstash --------------------------------------------------
def _flat(value) -> str:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return str(value).replace("\r", " ").replace("\n", " ")


def normalise(path, ext: str, dest_dir: str | os.PathLike, file_id: str) -> Path:
    """Write the canonical file read by Logstash and move it atomically into dest_dir.

    CSV  -> <file_id>.csv  (CANONICAL_FIELDS order, header included)
    JSON / TXT -> <file_id>.json  (JSON lines)
    Every row (valid or not) is written: Logstash routes invalid rows to the
    `logs-errors` index so that counts can be verified in ES (RG-05).
    """
    dest_dir = Path(dest_dir)
    staging = dest_dir / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    out_ext = "csv" if ext == "csv" else "json"
    tmp = staging / f"{file_id}.{out_ext}.part"
    final = dest_dir / f"{file_id}.{out_ext}"

    _, rows = iter_rows(path, ext)
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        if out_ext == "csv":
            writer = csv.writer(fh, lineterminator="\n")
            writer.writerow(CANONICAL_FIELDS)
            for n, row, _ in rows:
                row["row"] = n
                writer.writerow([_flat(row[c]) if c in row else "" for c in CANONICAL_FIELDS])
        else:
            for n, row, _ in rows:
                row["row"] = n
                fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    os.replace(tmp, final)
    return final
