#!/usr/bin/env bash
#
# Backs up the SQLite database: a consistent copy (safe while the app is running),
# checked with PRAGMA integrity_check and gzipped into BACKUP_DIR.
#
#   deploy/backup.sh [label]       e.g. deploy/backup.sh before-upgrade
#
# Runs every night from a systemd timer (setup-server.sh installs it) and before every
# deploy. Keeps the newest BACKUP_KEEP backups (default 30). If RCLONE_REMOTE is set in
# deploy/.env, each backup is also copied there - keep a copy off this server.
# Restore: deploy/restore.sh <backup file>.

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
: "${BACKUP_DIR:?BACKUP_DIR is not set in deploy/.env}"
KEEP="${BACKUP_KEEP:-30}"
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || fail "BACKUP_KEEP must be a positive number, got '$KEEP'"

label="${1:-manual}"
[[ "$label" =~ ^[A-Za-z0-9._-]+$ ]] || fail "label may only contain letters, digits, '.', '_' and '-'"

DB="$DATA_DIR/portfolio.db"
if [ ! -f "$DB" ]; then
  echo "No database yet ($DB) - nothing to back up."
  exit 0
fi

mkdir -p "$BACKUP_DIR"
out="$BACKUP_DIR/portfolio-$(date -u +%Y%m%dT%H%M%SZ)-$label.db"
tmp="$out.tmp"
trap 'rm -f "$tmp" "$tmp.gz"' EXIT

# SQLite's online backup API: a consistent snapshot even while the app writes.
# The database is opened read-only, this never changes it.
python3 - "$DB" "$tmp" <<'PY'
import pathlib
import sqlite3
import sys

src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(pathlib.Path(src_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
dst = sqlite3.connect(dst_path)
with dst:
    src.backup(dst)
result = dst.execute("PRAGMA integrity_check").fetchone()[0]
counts = {t: dst.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
          for t in ("transactions", "broker_accounts")
          if dst.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()}
dst.close()
src.close()
if result != "ok":
    sys.exit(f"integrity_check of the copy failed: {result}")
print("  " + ", ".join(f"{n} {t}" for t, n in counts.items()))
PY

gzip -9 "$tmp"
mv "$tmp.gz" "$out.gz"
chmod 600 "$out.gz"
echo "Backup: $out.gz ($(du -h "$out.gz" | cut -f1))"

# keep the newest $KEEP backups
find "$BACKUP_DIR" -maxdepth 1 -name 'portfolio-*.db.gz' -printf '%T@ %p\n' \
  | sort -rn | tail -n +"$((KEEP + 1))" | cut -d' ' -f2- \
  | while IFS= read -r old; do rm -f -- "$old"; done

if [ -n "${RCLONE_REMOTE:-}" ]; then
  command -v rclone >/dev/null || fail "RCLONE_REMOTE is set but rclone is not installed"
  rclone copy "$out.gz" "$RCLONE_REMOTE"
  echo "Copied to $RCLONE_REMOTE"
fi
