import csv
import hashlib
import json

import pytest

from app.services import validation as v


# -- extension / size (RG-01, RG-02) -------------------------------------------
@pytest.mark.parametrize("name,ext", [("a.csv", "csv"), ("B.JSON", "json"), ("logs.v2.txt", "txt")])
def test_extension_ok(name, ext):
    assert v.check_extension(name) == ext


@pytest.mark.parametrize("name", ["a.exe", "a.xlsx", "noext", "", "a.csv.zip"])
def test_extension_refused(name):
    with pytest.raises(v.ValidationError):
        v.check_extension(name)


def test_size_limits():
    v.check_size(10, 100)
    with pytest.raises(v.ValidationError, match="volumineux"):
        v.check_size(101, 100)
    with pytest.raises(v.ValidationError, match="vide"):
        v.check_size(0, 100)


def test_sha256_matches_hashlib(tmp_path):
    p = tmp_path / "f.csv"
    data = b"x" * (3 * 1024 * 1024 + 17)  # several chunks
    p.write_bytes(data)
    assert v.sha256_file(p) == hashlib.sha256(data).hexdigest()


def test_sha256_differs_on_one_byte(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"hello")
    b.write_bytes(b"hellp")
    assert v.sha256_file(a) != v.sha256_file(b)


# -- timestamps / rows (RG-03) ---------------------------------------------------
@pytest.mark.parametrize("value", ["2026-11-25T13:02:05.238Z", "2026-11-25 13:02:05", "2026-11-25T13:02:05+01:00",
                                   1764075725, "1764075725000"])
def test_parse_timestamp_ok(value):
    assert v.parse_timestamp(value) is not None


@pytest.mark.parametrize("value", [None, "", "not-a-date", "25/11/2026"])
def test_parse_timestamp_ko(value):
    assert v.parse_timestamp(value) is None


def test_validate_row():
    ok = {"timestamp": "2026-11-25T13:02:05Z", "level": "INFO", "service": "frontend"}
    assert v.validate_row(ok) is None
    assert "timestamp" in v.validate_row({**ok, "timestamp": ""})
    assert "invalide" in v.validate_row({**ok, "timestamp": "nope"})
    assert "level" in v.validate_row({k: x for k, x in ok.items() if k != "level"})
    assert "service" in v.validate_row({**ok, "service": "  "})


def test_normalise_keys_renames_timestamp_and_uppercases_level():
    row = v.normalise_keys({"@timestamp": "t", "Level": "error", "Service": "x", "custom": 1})
    assert row == {"timestamp": "t", "level": "ERROR", "service": "x", "custom": 1}


# -- CSV ---------------------------------------------------------------------------
def test_csv_missing_required_columns(tmp_path):
    p = tmp_path / "bad.csv"
    p.write_text("date,lvl,message\n2026-01-01,INFO,hi\n")
    with pytest.raises(v.ValidationError) as exc:
        v.analyze(p, "csv")
    assert "@timestamp" in exc.value.details and "service" in exc.value.details


def test_csv_json_content_with_csv_extension_is_refused(tmp_path):
    p = tmp_path / "fake.csv"
    p.write_text('{"@timestamp": "2026-01-01T00:00:00Z", "level": "INFO"}\n')
    with pytest.raises(v.ValidationError):
        v.analyze(p, "csv")


def test_binary_refused(tmp_path):
    p = tmp_path / "bin.csv"
    p.write_bytes(b"\x00\x01\x02PK\x03\x04")
    with pytest.raises(v.ValidationError, match="binaire"):
        v.analyze(p, "csv")


def test_csv_semicolon_delimiter(tmp_path):
    p = tmp_path / "semi.csv"
    p.write_text("@timestamp;level;service;message\n2026-01-01T00:00:00Z;info;frontend;hello\n")
    r = v.analyze(p, "csv")
    assert (r.total_rows, r.valid_rows) == (1, 1)
    assert r.preview[0]["level"] == "INFO"


def test_mixed_95_5(samples):
    r = v.analyze(samples / "mixed_95_5.csv", "csv")
    assert (r.total_rows, r.valid_rows, r.invalid_rows) == (100, 95, 5)
    assert len(r.preview) == 10
    assert {s["reason"] for s in r.invalid_samples} >= {"level manquant", "service manquant", "@timestamp manquant",
                                                        "@timestamp invalide"}


def test_orders_valid(samples):
    r = v.analyze(samples / "orders_valid.csv", "csv")
    assert (r.total_rows, r.valid_rows, r.invalid_rows) == (1000, 1000, 0)


# -- JSON ------------------------------------------------------------------------
def test_malformed_json_refused(samples):
    with pytest.raises(v.ValidationError) as exc:
        v.analyze(samples / "malformed.json", "json")
    assert exc.value.message == "JSON malformé"
    assert "ligne 2" in exc.value.details


def test_json_lines_payments(samples):
    r = v.analyze(samples / "payments_180_18.json", "json")
    assert (r.total_rows, r.valid_rows) == (180, 180)
    rows = [json.loads(l) for l in (samples / "payments_180_18.json").read_text().splitlines()]
    assert sum(x["status"] == "failed" for x in rows) == 18


def test_json_array(tmp_path):
    p = tmp_path / "a.json"
    p.write_text(json.dumps([{"@timestamp": "2026-01-01T00:00:00Z", "level": "INFO", "service": "s"},
                             {"level": "INFO", "service": "s"}]))
    r = v.analyze(p, "json")
    assert (r.total_rows, r.valid_rows, r.invalid_rows) == (2, 1, 1)


@pytest.mark.parametrize("content", ['{"a": 1}\n[1, 2]\n', '"just a string"', "[1, 2, 3]", "   "])
def test_json_wrong_structure(tmp_path, content):
    p = tmp_path / "w.json"
    p.write_text(content)
    with pytest.raises(v.ValidationError):
        v.analyze(p, "json")


# -- TXT ---------------------------------------------------------------------------
def test_txt_lines(tmp_path):
    p = tmp_path / "app.txt"
    p.write_text("2026-11-25T13:02:05Z ERROR payment-service Payment declined for order 1\n"
                 "garbage line\n"
                 "2026-11-25T13:03:00Z info frontend user viewed product\n")
    r = v.analyze(p, "txt")
    assert (r.total_rows, r.valid_rows, r.invalid_rows) == (3, 2, 1)


def test_txt_unrecognised(tmp_path):
    p = tmp_path / "x.txt"
    p.write_text("hello\nworld\n")
    with pytest.raises(v.ValidationError, match="non reconnu"):
        v.analyze(p, "txt")


# -- normalisation for Logstash ----------------------------------------------------------
def test_normalise_csv_canonical(samples, tmp_path):
    out = v.normalise(samples / "mixed_95_5.csv", "csv", tmp_path, "abc123")
    assert out == tmp_path / "abc123.csv"
    assert not list((tmp_path / ".staging").iterdir())  # temp file moved atomically
    with out.open() as fh:
        reader = csv.reader(fh)
        header = next(reader)
        rows = list(reader)
    assert header == v.CANONICAL_FIELDS
    assert len(rows) == 100
    assert [r[0] for r in rows[:3]] == ["1", "2", "3"]
    assert all(len(r) == len(header) for r in rows)


def test_normalise_json_and_txt_to_json_lines(samples, tmp_path):
    out = v.normalise(samples / "payments_180_18.json", "json", tmp_path, "pay")
    lines = [json.loads(l) for l in out.read_text().splitlines()]
    assert len(lines) == 180 and "timestamp" in lines[0] and "@timestamp" not in lines[0]
    assert lines[-1]["row"] == 180

    txt = tmp_path / "a.txt"
    txt.write_text("2026-11-25T13:02:05Z ERROR svc boom\n")
    out = v.normalise(txt, "txt", tmp_path, "t1")
    assert out.suffix == ".json"
    assert json.loads(out.read_text())["service"] == "svc"


def test_normalise_flattens_newlines(tmp_path):
    p = tmp_path / "n.csv"
    p.write_text('@timestamp,level,service,message\n2026-01-01T00:00:00Z,INFO,s,"two\nlines"\n')
    out = v.normalise(p, "csv", tmp_path, "nl")
    assert len(out.read_text().strip().splitlines()) == 2  # header + 1 row
