#!/usr/bin/env bash
#
# Runs deploy/setup-server.sh for real on this machine and checks the result: packages,
# the deploy user, directories and their owners, the systemd backup timer (and one
# backup run through systemd), the first deploy, a second run of the setup (must change
# nothing) and a deploy of a newer commit the way CI sends it.
#
# It installs packages and creates users, so it refuses to run outside CI - it is meant
# for a throw-away machine (CI runs it on fresh GitHub runners, x86 and ARM).
# Tailscale gets installed but does not join a tailnet (SKIP_TAILSCALE=1).
#
#   CI=true sudo -E deploy/test-setup.sh

set -euo pipefail

[ "${CI:-}" = "true" ] || { echo "refusing to run outside CI (it changes the system) - see the header" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo -E)" >&2; exit 1; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ORIGIN=/srv/pt-origin
APP_DIR=/opt/portfolio-tracker
DATA_DIR=/var/lib/portfolio-tracker
BACKUP_DIR=/var/backups/portfolio-tracker

step() { printf '\n### %s\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
git_q() { git -c user.name=test -c user.email=test@example.com "$@"; }

step "A local 'origin' with this checkout as main (the server clones from it)"
mkdir -p "$ORIGIN"
(cd "$REPO" && git ls-files -z --cached --others --exclude-standard) \
  | (cd "$REPO" && tar --null --ignore-failed-read -T - -cf -) | tar -xf - -C "$ORIGIN"
git_q -C "$ORIGIN" init --quiet -b main
git_q -C "$ORIGIN" add -A
git_q -C "$ORIGIN" commit --quiet -m "v1"
V1="$(git -C "$ORIGIN" rev-parse HEAD)"
# the origin belongs to root, the clone to the deploy user: let git read it
git config --system --add safe.directory "$ORIGIN"
git config --system --add safe.directory "$ORIGIN/.git"

step "setup-server.sh (first run)"
REPO_URL="$ORIGIN" SKIP_TAILSCALE=1 "$REPO/deploy/setup-server.sh"

step "Result"
command -v tailscale >/dev/null || fail "tailscale is not installed"
systemctl is-active --quiet tailscaled || fail "tailscaled is not running"
id -nG deploy | tr ' ' '\n' | grep -qx docker || fail "deploy is not in the docker group"
[ "$(stat -c '%u %G %a' "$DATA_DIR")" = "10001 deploy 2750" ] || fail "data dir: $(stat -c '%u %G %a' "$DATA_DIR")"
[ "$(stat -c '%U %a' "$BACKUP_DIR")" = "deploy 750" ] || fail "backup dir: $(stat -c '%U %a' "$BACKUP_DIR")"
[ "$(stat -c '%U %a' "$APP_DIR/deploy/.env")" = "deploy 600" ] || fail "deploy/.env owner/mode"
[ "$(cat "$APP_DIR/.deployed-sha")" = "$V1" ] || fail "v1 was not deployed"
[ -f "$DATA_DIR/portfolio.db" ] || fail "no database in $DATA_DIR"
curl -fsS http://127.0.0.1:8080/api/health | grep -q '"ok"' || fail "/api/health"
curl -fsS -o /dev/null http://127.0.0.1:8080/healthz || fail "/healthz"
curl -fsS -o /dev/null http://127.0.0.1:8080/ || fail "/"
systemctl is-enabled --quiet portfolio-backup.timer || fail "backup timer not enabled"
systemctl is-active --quiet portfolio-backup.timer || fail "backup timer not active"

step "The nightly backup, run through systemd"
systemctl start portfolio-backup.service
backup="$(find "$BACKUP_DIR" -name 'portfolio-*-daily.db.gz' | head -n1)"
[ -n "$backup" ] || { journalctl -u portfolio-backup.service --no-pager | tail -20; fail "no daily backup"; }
[ "$(stat -c %U "$backup")" = "deploy" ] || fail "backup is not owned by deploy"

step "check.sh as the deploy user, like the daily workflow"
# shellcheck disable=SC2024  # on purpose: the script arrives on stdin, as over SSH
sudo -u deploy -H bash -s < "$APP_DIR/deploy/check.sh" || fail "check.sh on a fresh server"

step "A second run changes nothing it should not"
echo "BACKUP_KEEP=7" | sudo -u deploy tee -a "$APP_DIR/deploy/.env" >/dev/null
REPO_URL="$ORIGIN" SKIP_TAILSCALE=1 HTTP_PORT=9999 "$REPO/deploy/setup-server.sh"
grep -q '^BACKUP_KEEP=7$' "$APP_DIR/deploy/.env" || fail "deploy/.env was overwritten"
curl -fsS -o /dev/null http://127.0.0.1:8080/api/health || fail "HTTP_PORT from .env must win over the environment"

step "Deploy of a newer commit, sent over stdin like CI does"
echo "<!-- v2 -->" >> "$ORIGIN/README.md"
git_q -C "$ORIGIN" commit --quiet -am "v2"
V2="$(git -C "$ORIGIN" rev-parse HEAD)"
# shellcheck disable=SC2024  # on purpose: the script arrives on stdin, as over SSH
sudo -u deploy -H bash -s -- "$V2" < "$APP_DIR/deploy/deploy.sh"
[ "$(cat "$APP_DIR/.deployed-sha")" = "$V2" ] || fail "v2 was not deployed"
[ "$(find "$BACKUP_DIR" -name "portfolio-*-pre-deploy-${V2:0:12}.db.gz" | wc -l)" = "1" ] || fail "no pre-deploy backup"

step "Logs are rotated"
cid="$(sudo -u deploy docker compose -f "$APP_DIR/deploy/compose.yml" ps -q backend)"
[ "$(docker inspect -f '{{.HostConfig.LogConfig.Config}}' "$cid")" = "map[max-file:3 max-size:10m]" ] \
  || fail "log rotation: $(docker inspect -f '{{.HostConfig.LogConfig}}' "$cid")"

printf '\nSERVER SETUP TEST PASSED\n'
