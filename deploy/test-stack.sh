#!/usr/bin/env bash
#
# End-to-end test of the production setup, on any machine with Docker (CI runs it on
# every pull request, on x86 and ARM):
#   deploy.sh (sent over stdin, like CI does) -> requests through the proxy -> CSV upload
#   -> backup.sh -> restore.sh -> a broken release is rolled back automatically.
#
#   deploy/test-stack.sh
#
# Works on a throw-away copy of this checkout (uncommitted changes included) with its own
# compose project, port and data directory; a real deployment on the same machine is left
# alone. Needs sudo (or root) once, to give the data directory to the container's uid.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
PORT="${TEST_HTTP_PORT:-18080}"
BASE="http://127.0.0.1:$PORT"
export COMPOSE_PROJECT_NAME=pt-stack-test

SUDO=""
[ "$(id -u)" -eq 0 ] || SUDO="sudo"

step() { printf '\n### %s\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }

cleanup() {
  local status=$?
  if [ -d "$WORK/app/deploy" ]; then
    if [ "$status" -ne 0 ]; then
      echo "--- containers and their logs (the test failed)" >&2
      docker compose -f "$WORK/app/deploy/compose.yml" ps -a >&2 || true
      docker compose -f "$WORK/app/deploy/compose.yml" logs --no-color --tail 80 >&2 || true
    fi
    docker compose -f "$WORK/app/deploy/compose.yml" down -v --remove-orphans >/dev/null 2>&1 || true
  fi
  $SUDO rm -rf "$WORK"
}
trap cleanup EXIT

git_q() { git -c user.name=test -c user.email=test@example.com "$@"; }
deploy() { APP_DIR="$WORK/app" WAIT_TIMEOUT=240 bash -s -- "$1" < "$WORK/app/deploy/deploy.sh"; }
positions() { curl -fsS "$BASE/api/portfolio" | python3 -c 'import json, sys; print(json.load(sys.stdin)["total_positions"])'; }

step "A fake 'origin' with this checkout as its main branch"
mkdir -p "$WORK/origin"
(cd "$REPO" && git ls-files -z --cached --others --exclude-standard) \
  | (cd "$REPO" && tar --null --ignore-failed-read -T - -cf -) | tar -xf - -C "$WORK/origin"
git_q -C "$WORK/origin" init --quiet -b main
git_q -C "$WORK/origin" add -A
git_q -C "$WORK/origin" commit --quiet -m "v1"
V1="$(git -C "$WORK/origin" rev-parse HEAD)"
git clone --quiet "$WORK/origin" "$WORK/app"

$SUDO install -d -o 10001 -g "$(id -g)" -m 2750 "$WORK/data"
mkdir "$WORK/backups"
cat > "$WORK/app/deploy/.env" <<EOF
COMPOSE_PROJECT_NAME=$COMPOSE_PROJECT_NAME
DATA_DIR=$WORK/data
BACKUP_DIR=$WORK/backups
HTTP_PORT=$PORT
BACKUP_KEEP=30
EOF

step "Deploy v1"
deploy "$V1"
[ "$(cat "$WORK/app/.deployed-sha")" = "$V1" ] || fail ".deployed-sha is not v1"

step "Requests through the proxy"
curl -fsS "$BASE/api/health" | grep -q '"ok"' || fail "/api/health"
curl -fsS "$BASE/healthz" | grep -q '"ok"' || fail "/healthz (frontend -> backend inside compose)"
curl -fsSI "$BASE/" | grep -qi '^x-content-type-options: nosniff' || fail "security headers from the proxy"
tz="$(docker compose -f "$WORK/app/deploy/compose.yml" exec -T frontend \
  node -e 'console.log(Intl.DateTimeFormat().resolvedOptions().timeZone)')"
[ "$tz" = "Europe/Prague" ] || fail "frontend time zone is '$tz'"
curl -fsS "$BASE/api/docs" | grep -q "/api/openapi.json" || fail "/api/docs does not point to /api/openapi.json"
curl -fsS -o /dev/null "$BASE/api/openapi.json" || fail "/api/openapi.json"
[ "$(curl -fsS "$BASE/api/portfolio/accounts")" = "[]" ] || fail "a new install should have no accounts"
ACCOUNT="$(curl -fsS -X POST -H 'Content-Type: application/json' -d '{"broker": "T212", "display_name": "T212 test"}' \
  "$BASE/api/portfolio/accounts" | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')"
[ -n "$ACCOUNT" ] || fail "could not create an account"
[ "$(positions)" = "0" ] || fail "a new database should have no positions"
"$WORK/app/deploy/backup.sh" empty

step "CSV upload through the proxy"
curl -fsS -F "file=@$REPO/backend/test_data/t212_export.csv" \
  "$BASE/api/portfolio/upload/t212?broker_account_id=$ACCOUNT" | tee /dev/stderr | grep -q '"imported_transactions":9' \
  || fail "upload"
echo
[ "$(positions)" = "6" ] || fail "expected 6 positions after the upload"

step "The page is rendered on the server with data from the backend (API_INTERNAL_URL)"
page="$(curl -fsS "$BASE/")"
for ticker in AAPL MSFT VWCE; do
  grep -q "$ticker" <<<"$page" || fail "$ticker missing on the rendered page"
done
grep -q "Could not reach the backend" <<<"$page" && fail "frontend could not reach the backend"
css="$(grep -o '/_next/static/[^"]*\.css' <<<"$page" | head -n1)"
[ -n "$css" ] || fail "no stylesheet linked from the page"
curl -fsS -o /dev/null "$BASE$css" || fail "static assets are not served"

step "/healthz notices when the frontend cannot reach the backend"
docker compose -f "$WORK/app/deploy/compose.yml" stop backend >/dev/null
code="$(curl -s -o /dev/null -w '%{http_code}' "$BASE/healthz")"
docker compose -f "$WORK/app/deploy/compose.yml" start backend >/dev/null
[ "$code" = "503" ] || fail "/healthz with the backend stopped answered $code, expected 503"
for _ in $(seq 1 30); do curl -fs -o /dev/null "$BASE/healthz" && break; sleep 2; done
curl -fsS -o /dev/null "$BASE/healthz" || fail "/healthz after the backend came back"

step "Backup"
curl -fsS -o "$WORK/download.db" "$BASE/api/portfolio/backup" || fail "backup download through the proxy"
python3 - "$WORK/download.db" <<'PY' || fail "downloaded backup"
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
assert db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 9
PY
"$WORK/app/deploy/backup.sh" full
full="$(find "$WORK/backups" -name 'portfolio-*-full.db.gz' | head -n1)"
empty="$(find "$WORK/backups" -name 'portfolio-*-empty.db.gz' | head -n1)"
[ -n "$full" ] && [ -n "$empty" ] || fail "backup files missing"
gzip -dc "$full" > "$WORK/check.db"
python3 - "$WORK/check.db" <<'PY' || fail "backup content"
import sqlite3, sys
n = sqlite3.connect(sys.argv[1]).execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
assert n == 9, n
PY

step "Restore the backup taken before the upload, then the newer one"
"$WORK/app/deploy/restore.sh" "$empty"
[ "$(positions)" = "0" ] || fail "restore of the empty backup"
ls "$WORK"/backups/portfolio-*-pre-restore.db.gz >/dev/null || fail "no pre-restore backup"
"$WORK/app/deploy/restore.sh" "$full"
[ "$(positions)" = "6" ] || fail "restore of the full backup"
"$WORK/app/deploy/restore.sh" "$WORK/check.db"   # a plain (not gzipped) .db file works too
[ "$(positions)" = "6" ] || fail "restore of a plain .db file"
echo "garbage" > "$WORK/garbage.db"
if "$WORK/app/deploy/restore.sh" "$WORK/garbage.db" 2>/dev/null; then fail "restore accepted a broken file"; fi
[ "$(positions)" = "6" ] || fail "a refused restore must not touch the data"

step "check.sh: all fine, then a missing backup is a problem"
APP_DIR="$WORK/app" bash -s < "$WORK/app/deploy/check.sh" || fail "check.sh on a healthy stack"
mkdir "$WORK/no-backups"
sed -i "s|^BACKUP_DIR=.*|BACKUP_DIR=$WORK/no-backups|" "$WORK/app/deploy/.env"
if APP_DIR="$WORK/app" bash -s < "$WORK/app/deploy/check.sh" >/dev/null; then fail "check.sh missed that there is no backup"; fi
sed -i "s|^BACKUP_DIR=.*|BACKUP_DIR=$WORK/backups|" "$WORK/app/deploy/.env"

step "Deploy refuses commits that are not on main"
git_q -C "$WORK/origin" checkout --quiet -b feature
echo "# feature" >> "$WORK/origin/README.md"
git_q -C "$WORK/origin" commit --quiet -am "feature"
FEATURE="$(git -C "$WORK/origin" rev-parse HEAD)"
git_q -C "$WORK/origin" checkout --quiet main
if deploy "$FEATURE" 2>/dev/null; then fail "deployed a commit that is not on main"; fi

step "A release that does not build changes nothing that runs"
echo "this is not a Dockerfile instruction" >> "$WORK/origin/backend/Dockerfile"
git_q -C "$WORK/origin" commit --quiet -am "v1.5 (does not build)"
V15="$(git -C "$WORK/origin" rev-parse HEAD)"
backend_before="$(docker compose -f "$WORK/app/deploy/compose.yml" ps -q backend)"
if deploy "$V15"; then fail "a release that does not build was reported as deployed"; fi
[ "$(cat "$WORK/app/.deployed-sha")" = "$V1" ] || fail ".deployed-sha should still be v1"
[ "$(git -C "$WORK/app" rev-parse HEAD)" = "$V1" ] || fail "checkout should be back on v1"
[ "$(docker compose -f "$WORK/app/deploy/compose.yml" ps -q backend)" = "$backend_before" ] \
  || fail "the running backend container was replaced"
[ "$(positions)" = "6" ] || fail "app not serving after a failed build"
git_q -C "$WORK/origin" revert --quiet --no-edit HEAD >/dev/null

step "A broken release (backend never healthy) is rolled back to v1"
python3 - "$WORK/origin/deploy/compose.yml" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = "  backend:\n    build: ../backend\n"
assert s.count(old) == 1
s = s.replace(old, old + '    healthcheck:\n      test: ["CMD", "false"]\n'
                   '      interval: 2s\n      retries: 2\n      start_period: 0s\n      start_interval: 1s\n')
open(p, "w").write(s)
PY
git_q -C "$WORK/origin" commit --quiet -am "v2 (broken)"
V2="$(git -C "$WORK/origin" rev-parse HEAD)"
if deploy "$V2"; then fail "the broken release was reported as deployed"; fi
[ "$(cat "$WORK/app/.deployed-sha")" = "$V1" ] || fail ".deployed-sha should still be v1"
[ "$(git -C "$WORK/app" rev-parse HEAD)" = "$V1" ] || fail "checkout should be back on v1"
curl -fsS "$BASE/api/health" | grep -q '"ok"' || fail "app is not healthy after the rollback"
[ "$(positions)" = "6" ] || fail "data changed by the failed deploy"
ls "$WORK"/backups/portfolio-*-pre-deploy-"${V2:0:12}".db.gz >/dev/null || fail "no backup before the deploy"

step "Going back to an older commit needs ALLOW_OLDER=1"
git_q -C "$WORK/origin" revert --quiet --no-edit HEAD >/dev/null
V3="$(git -C "$WORK/origin" rev-parse HEAD)"
deploy "$V3"
if deploy "$V1" 2>/dev/null; then fail "deployed an older commit without ALLOW_OLDER"; fi
APP_DIR="$WORK/app" ALLOW_OLDER=1 WAIT_TIMEOUT=240 bash -s -- "$V1" < "$WORK/app/deploy/deploy.sh"
[ "$(cat "$WORK/app/.deployed-sha")" = "$V1" ] || fail "manual rollback to v1"

printf '\nALL STACK TESTS PASSED\n'
