#!/usr/bin/env bash
set -Eeuo pipefail

# Populate the Rust analyze cache before daily_workflow_scheduler.py runs.
# Usage:
#   RUST_ANALYZE_BASE_URL=http://127.0.0.1:8002 \
#     /path/to/prewarm_rust_analyze.sh

BASE_URL="${RUST_ANALYZE_BASE_URL:-http://127.0.0.1:8002}"
TIMEOUT="${RUST_ANALYZE_TIMEOUT:-900}"
PAUSE="${RUST_ANALYZE_PAUSE_SECONDS:-0.2}"

symbols=(
  AAPL TSLA NVDA COIN PLTR 
  HOOD OKLO SOXL AMD MU AVGO 
  ORCL MRNA YINN YANG QQQ SPY
)
levels=(3m 15m 30m 1h 2h 4h 1d)

total=$((${#symbols[@]} * ${#levels[@]}))
completed=0
failed=0

echo "Starting Rust analyze prewarm: ${#symbols[@]} symbols x ${#levels[@]} levels = ${total} requests"
echo "Endpoint: ${BASE_URL%/}/api/chan/analyze"

for symbol in "${symbols[@]}"; do
  for level in "${levels[@]}"; do
    completed=$((completed + 1))
    payload=$(printf '{"code":"%s","level":"%s"}' "$symbol" "$level")
    echo "[$completed/$total] ${symbol} ${level}"

    if ! curl --fail --silent --show-error \
      --max-time "$TIMEOUT" \
      -X POST "${BASE_URL%/}/api/chan/analyze" \
      -H 'Content-Type: application/json' \
      --data "$payload" \
      -o /dev/null; then
      echo "ERROR: analyze request failed for ${symbol} ${level}" >&2
      failed=$((failed + 1))
    fi

    sleep "$PAUSE"
  done
done

echo "Finished: ${total} requests, ${failed} failed"
if ((failed > 0)); then
  exit 1
fi
