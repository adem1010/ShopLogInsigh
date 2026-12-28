#!/usr/bin/env bash
# Generate fake e-commerce logs with Faker (in a Docker container, nothing to install)
# and optionally import them into ShopLog Insight.
#
# Usage:
#   scripts/faker.sh [--upload] [generate_logs.py options]
#
# Examples:
#   scripts/faker.sh                                   # 1 000 mixed logs, last 24 h, CSV
#   scripts/faker.sh --upload                          # same, then import into the webapp
#   scripts/faker.sh --upload --count 5000 --format json --payment-failure-rate 0.3
#   scripts/faker.sh --count 200 --log-types transaction,fraud --seed 7
#   scripts/faker.sh --samples data/samples            # rebuild the demo files
#
# Output: data/generated/logs-<date>.<csv|json> unless --output is given.
# --upload logs in with HTTP Basic: SHOPLOG_USER / SHOPLOG_PASSWORD, default the demo
# account "analyste" with DEMO_USER_PASSWORD from .env.
# All generate_logs.py options: scripts/faker.sh --help
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WEBAPP_URL="${WEBAPP_URL:-http://localhost:8000}"
IMAGE="python:3.11-slim"
DEPS_VOLUME="shoplog-faker-deps"     # pip cache: Faker is installed once, reused afterwards

upload=false
args=()
for a in "$@"; do
  if [[ "$a" == "--upload" ]]; then upload=true; else args+=("$a"); fi
done

# Default output file (and format) unless the caller chose one.
fmt="csv"
for i in "${!args[@]}"; do
  [[ "${args[$i]}" == "--format" ]] && fmt="${args[$((i + 1))]:-csv}"
done
out=""
if [[ ! " ${args[*]-} " =~ " --output " && ! " ${args[*]-} " =~ " -o " \
      && ! " ${args[*]-} " =~ " --samples " && ! " ${args[*]-} " =~ " --help " && ! " ${args[*]-} " =~ " -h " ]]; then
  out="data/generated/logs-$(date -u +%Y%m%d-%H%M%S).${fmt}"
  args+=(--output "$out")
fi
for i in "${!args[@]}"; do   # --output given by the caller
  [[ "${args[$i]}" == "--output" || "${args[$i]}" == "-o" ]] && out="${args[$((i + 1))]}"
done

mkdir -p "$ROOT/data/generated"
echo "==> Generating logs with Faker..." >&2
docker run --rm \
  -v "$ROOT":/work -w /work \
  -v "$DEPS_VOLUME":/deps \
  -e PYTHONPATH=/deps \
  "$IMAGE" sh -c '
    python -c "import faker" 2>/dev/null || pip install -q --disable-pip-version-check --root-user-action=ignore --target /deps "faker>=25" >&2
    python scripts/generate_logs.py "$@"
    chown -R '"$(id -u):$(id -g)"' data/generated data/samples 2>/dev/null || true
  ' generate "${args[@]}"

if ! $upload; then
  [[ -n "$out" ]] && echo "==> Done: $out  (import it on $WEBAPP_URL/upload, or rerun with --upload)" >&2
  exit 0
fi

[[ -z "$out" ]] && { echo "--upload needs a single output file (not --samples)" >&2; exit 1; }
SHOPLOG_USER="${SHOPLOG_USER:-analyste}"
if [[ -z "${SHOPLOG_PASSWORD:-}" && -f "$ROOT/.env" ]]; then
  SHOPLOG_PASSWORD="$(grep -E '^DEMO_USER_PASSWORD=' "$ROOT/.env" | tail -n1 | cut -d= -f2-)"
fi
[[ -z "${SHOPLOG_PASSWORD:-}" ]] && { echo "Set SHOPLOG_PASSWORD (or DEMO_USER_PASSWORD in .env) for --upload" >&2; exit 1; }
AUTH=(-u "$SHOPLOG_USER:$SHOPLOG_PASSWORD")
json() { python3 -c "import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1]))" "$1"; }

echo "==> Uploading $out to $WEBAPP_URL ..." >&2
resp=$(curl -s "${AUTH[@]}" -w '\n%{http_code}' -F "file=@$ROOT/$out" "$WEBAPP_URL/upload")
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "401" ]]; then
  echo "Login refused for user '$SHOPLOG_USER': check SHOPLOG_USER / SHOPLOG_PASSWORD" >&2; exit 1
elif [[ "$code" != "201" ]]; then
  echo "Upload refused (HTTP $code): $body" >&2; exit 1
fi
id=$(json "d['file']['file_id']" <<<"$body")
echo "    validated: $(json "d['file']['expected_valid']" <<<"$body") valid, $(json "d['file']['expected_invalid']" <<<"$body") invalid rows" >&2

curl -sf "${AUTH[@]}" -X POST -H 'Content-Type: application/json' -d '{"force": true}' "$WEBAPP_URL/upload/$id/confirm" >/dev/null
echo "==> Indexing (file_id $id)..." >&2
for _ in $(seq 1 240); do
  status=$(curl -s "${AUTH[@]}" "$WEBAPP_URL/upload/$id/status")
  st=$(json "d['file']['status']" <<<"$status")
  if [[ "$st" == "done" || "$st" == "error" ]]; then
    echo "==> $st: $(json "d['file']['indexed_count']" <<<"$status") indexed, $(json "d['file']['rejected_count']" <<<"$status") rejected $(json "d['file'].get('error') or ''" <<<"$status")" >&2
    [[ "$st" == "done" ]] && exit 0 || exit 1
  fi
  sleep 1
done
echo "Still processing after 4 min: check $WEBAPP_URL/files" >&2
exit 1
