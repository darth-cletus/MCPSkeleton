#!/usr/bin/env bash
# Smoke-test a built mcptemplate image the way Kubernetes will run it:
# k8s profile, non-root, read-only root filesystem, token supplied at runtime.
#
#   scripts/smoke_test.sh mcptemplate:ci
set -euo pipefail

IMAGE="${1:?usage: $0 <image>}"
PORT="${PORT:-18765}"
METRICS_PORT="${METRICS_PORT:-19464}"
NAME="mcptemplate-smoke-$$"
TOKEN="smoke-$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"

cleanup() {
  if [[ "${KEEP_LOGS:-}" != "" || $? -ne 0 ]]; then
    echo "--- container logs ---"; docker logs "$NAME" 2>&1 | tail -50 || true
  fi
  docker rm -f "$NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "Starting $IMAGE on :$PORT"
docker run -d --name "$NAME" -p "127.0.0.1:${PORT}:8765" -p "127.0.0.1:${METRICS_PORT}:9464" \
  --read-only --tmpfs /data:uid=10001 --tmpfs /tmp \
  --cap-drop ALL --security-opt no-new-privileges \
  -e MCPTEMPLATE_AUTH__TOKENS="[{\"name\":\"smoke\",\"token\":\"${TOKEN}\",\"scopes\":[\"read\",\"write\"]}]" \
  "$IMAGE" --profile k8s >/dev/null

base="http://127.0.0.1:${PORT}"
for i in $(seq 1 30); do
  curl -fsS "$base/healthz" >/dev/null 2>&1 && break
  [[ $i -eq 30 ]] && { echo "FAIL: server never became healthy"; exit 1; }
  sleep 1
done
echo "ok   /healthz"

ready=$(curl -fsS "$base/readyz")
grep -q '"ready":true' <<<"$ready" || { echo "FAIL: /readyz -> $ready"; exit 1; }
echo "ok   /readyz $ready"

code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$base/mcp" -H 'Content-Type: application/json' -d '{}')
[[ "$code" == "401" ]] || { echo "FAIL: unauthenticated /mcp returned $code, expected 401"; exit 1; }
echo "ok   /mcp rejects missing token (401)"

init='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}'
resp=$(curl -sS -X POST "$base/mcp" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2025-06-18' \
  -d "$init")
grep -q '"serverInfo"' <<<"$resp" || { echo "FAIL: initialize -> $resp"; exit 1; }
echo "ok   MCP initialize with token"

metrics=$(curl -fsS "http://127.0.0.1:${METRICS_PORT}/metrics")
grep -q '^mcp_server_operation_duration_seconds_count{.*mcp_client_principal="smoke"' <<<"$metrics" \
  || { echo "FAIL: MCP metrics missing on :9464"; exit 1; }
grep -q '^target_info{.*service_name="mcptemplate"' <<<"$metrics" || { echo "FAIL: target_info missing"; exit 1; }
echo "ok   Prometheus metrics on separate port 9464"

code=$(curl -s -o /dev/null -w '%{http_code}' "$base/metrics")
[[ "$code" == "404" ]] || { echo "FAIL: /metrics exposed on the main port ($code)"; exit 1; }
echo "ok   /metrics not exposed on the main (Ingress-facing) port"

uid=$(docker exec "$NAME" id -u)
[[ "$uid" == "10001" ]] || { echo "FAIL: running as uid $uid"; exit 1; }
echo "ok   runs as non-root (uid $uid)"

echo "Smoke test passed."
