#!/usr/bin/env bash
#
# Loads sample data into a running local stack:
#   - uploads test_data/t212_export.csv to the T212 broker account
#   - adds an XTB account with a few positions (XTB isn't wired to an upload
#     endpoint yet, see README "Not yet built" list)
#
# Assumes start.sh is already running (backend on :8000 and the test user /
# broker account it seeds). Works with the default SQLite file and with
# Postgres (it uses the same DATABASE_URL as the backend).
#
# Usage:
#   chmod +x seed_data.sh
#   ./seed_data.sh

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CSV_FILE="$ROOT_DIR/test_data/t212_export.csv"
T212_ACCOUNT_ID="22222222-2222-2222-2222-222222222222"
UV_BIN="${UV_BIN:-uv}"
export DATABASE_URL="${DATABASE_URL:-sqlite:///${ROOT_DIR}/data/portfolio.db}"

echo "== Checking backend is up =="
curl -sf http://localhost:8000/health >/dev/null || {
  echo "Backend not reachable on :8000 — start the stack first with ./start.sh"
  exit 1
}

echo "== Uploading T212 sample CSV =="
[ -f "$CSV_FILE" ] || { echo "Missing $CSV_FILE"; exit 1; }
curl -sf -X POST \
  "http://localhost:8000/portfolio/upload/t212?broker_account_id=${T212_ACCOUNT_ID}" \
  -F "file=@${CSV_FILE}" | python3 -m json.tool

echo ""
echo "== Adding an XTB broker account + sample positions =="
"$UV_BIN" --directory "$ROOT_DIR" run python -m app.dev_seed --xtb

echo ""
echo "Done. Check http://localhost:3000 or GET http://localhost:8000/portfolio"