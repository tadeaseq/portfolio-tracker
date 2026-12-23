#!/usr/bin/env bash
#
# Restores the database from a backup made by backup.sh (or from any portfolio.db copy,
# e.g. one brought over from another machine).
#
#   deploy/restore.sh /var/backups/portfolio-tracker/portfolio-20261208T033000Z-daily.db.gz
#
# The current database is backed up first (label pre-restore), so a restore can be undone.
# The app is unavailable for a few seconds while the file is swapped.

set -euo pipefail

fail() { echo "ERROR: $*" >&2; exit 1; }

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$APP_DIR/deploy/.env"
[ -f "$ENV_FILE" ] || fail "$ENV_FILE is missing - run deploy/setup-server.sh first"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
: "${DATA_DIR:?DATA_DIR is not set in deploy/.env}"

src="${1:-}"
[ -n "$src" ] && [ -f "$src" ] || fail "usage: restore.sh <backup file (.db.gz or .db)>"

compose() { docker compose -f "$APP_DIR/deploy/compose.yml" "$@"; }

# not while a deploy is running (deploy.sh holds the same lock)
exec 9>"$APP_DIR/.deploy.lock"
flock -n 9 || fail "a deploy is running - try again when it has finished"

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
case "$src" in
  *.gz) gzip -dc -- "$src" > "$tmp" ;;
  *)    cat -- "$src" > "$tmp" ;;
esac

# refuse anything that is not a healthy Portfolio Tracker database
python3 - "$tmp" <<'PY'
import sqlite3
import sys

db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
try:
    result = db.execute("PRAGMA integrity_check").fetchone()[0]
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
except sqlite3.DatabaseError as e:
    sys.exit(f"not a SQLite database: {e}")
if result != "ok":
    sys.exit(f"integrity_check failed: {result}")
if not {"users", "broker_accounts", "transactions"} <= tables:
    sys.exit("this does not look like a Portfolio Tracker database (tables are missing)")
n = db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
print(f"Backup is OK: {n} transactions")
PY

"$APP_DIR/deploy/backup.sh" pre-restore

echo "Stopping the app..."
compose stop frontend backend
# Written by the container's own user (uid 10001), so the file gets the right owner without
# sudo. The old journal goes too: it belongs to the old file.
restored=1
compose run --rm --no-deps -T backend sh -c \
  'cat > /data/portfolio.db.restore && mv /data/portfolio.db.restore /data/portfolio.db && rm -f /data/portfolio.db-journal \
     || { rm -f /data/portfolio.db.restore; exit 1; }' \
  < "$tmp" || restored=0   # e.g. a full disk: the old file is still in place, so go on with it
echo "Starting the app..."
compose up -d --wait --wait-timeout "${WAIT_TIMEOUT:-300}"
[ "$restored" = "1" ] || fail "the backup could not be written - the app runs with the data it had before"
echo "Restored from $src"
