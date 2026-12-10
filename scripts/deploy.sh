#!/usr/bin/env bash
set -euo pipefail

PROJECT="gdrive-mcp-492818"
REGION="us-central1"
SERVICE="gdrive-mcp"
IMAGE="us-central1-docker.pkg.dev/$PROJECT/cloud-run-source-deploy/$SERVICE:latest"

cd "$(dirname "$0")/.."

# Check gcloud auth, re-auth if expired
if ! gcloud auth print-access-token --project="$PROJECT" &>/dev/null; then
  echo "gcloud auth expired, logging in..."
  gcloud auth login --project="$PROJECT"
fi

echo "==> Building image via Cloud Build..."
gcloud builds submit \
  --tag "$IMAGE" \
  --project="$PROJECT" --quiet

echo "==> Deploying to Cloud Run..."
gcloud run deploy "$SERVICE" \
  --image="$IMAGE" \
  --region="$REGION" \
  --project="$PROJECT" \
  --quiet

echo "==> Deployed. Running smoke test..."
# The server has one door, /mcp-oauth, and no API key. Without a token we can
# still prove the door is up and points clients at sign-in, and that the old
# /mcp door is gone. The tool count is covered by tests/test_oauth_app.py.
BASE="https://gdrive-mcp-1055579418514.us-central1.run.app"
FAIL=0

check_status() {  # label, expected status, curl args...
  local label="$1" want="$2"; shift 2
  local got
  got=$(curl -s -o /dev/null -w '%{http_code}' "$@")
  if [ "$got" = "$want" ]; then
    echo "  ok   $label ($got)"
  else
    echo "  FAIL $label: expected $want, got $got"
    FAIL=1
  fi
}

MCP_ARGS=(-X POST -H "Content-Type: application/json"
  -H "Accept: application/json, text/event-stream"
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}')

check_status "/mcp-oauth with no token" 401 "${MCP_ARGS[@]}" "$BASE/mcp-oauth"
check_status "old /mcp door is gone" 404 "${MCP_ARGS[@]}" "$BASE/mcp"
check_status "protected-resource metadata" 200 "$BASE/.well-known/oauth-protected-resource/mcp-oauth"
check_status "authorization-server metadata" 200 "$BASE/.well-known/oauth-authorization-server/oauth"

CHALLENGE=$(curl -s -o /dev/null -D - "${MCP_ARGS[@]}" "$BASE/mcp-oauth" \
  | tr -d '\r' | grep -i '^www-authenticate:' || true)
WANT="resource_metadata=\"$BASE/.well-known/oauth-protected-resource/mcp-oauth\""
if [[ "$CHALLENGE" == *"Bearer "*"$WANT"* ]]; then
  echo "  ok   WWW-Authenticate points at the metadata"
else
  echo "  FAIL WWW-Authenticate: got '$CHALLENGE'"
  FAIL=1
fi

if [ "$FAIL" = "0" ]; then
  echo "Smoke test passed."
else
  echo "WARNING: smoke test failed."
  exit 1
fi
