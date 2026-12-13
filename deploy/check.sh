#!/usr/bin/env bash
#
# Is the server all right? Checks what would otherwise go unnoticed until the app is
# needed: the app answers, the containers run, the nightly backup happened, the disk
# is not filling up. Exit code 1 with a list of problems, 0 when all is fine.
#
#   deploy/check.sh                                   on the server (as the deploy user)
#   ssh deploy@portfolio 'bash -s' < deploy/check.sh  what the daily "Server check"
#                                                     workflow does - its failure is an
#                                                     e-mail from GitHub
#
# A stopped server (Oracle reclaims idle Always Free machines) fails even earlier: the
# workflow cannot reach it at all.
#
# Environment: APP_DIR=/opt/portfolio-tracker, BACKUP_MAX_AGE_HOURS=30, MIN_FREE_MB=2048

set -euo pipefail

main() {
  local self="${BASH_SOURCE[0]:-}"
  if [ -z "${APP_DIR:-}" ] && [ -n "$self" ] && [ -f "$self" ]; then
    APP_DIR="$(cd "$(dirname "$self")/.." && pwd)"
  fi
  APP_DIR="${APP_DIR:-/opt/portfolio-tracker}"
  local env_file="$APP_DIR/deploy/.env"
  if [ ! -f "$env_file" ]; then
    echo "PROBLEM: $env_file is missing - is this the server?"
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  . "$env_file"
  set +a

  local problems=() base="http://127.0.0.1:${HTTP_PORT:-8080}"
  ok() { printf '  ok    %s\n' "$*"; }
  bad() { printf '  FAIL  %s\n' "$*"; problems+=("$*"); }

  echo "Portfolio Tracker on $(hostname) - $(date -u '+%Y-%m-%d %H:%M UTC')"

  # the app, the way the browser reaches it
  local path
  for path in /api/health /healthz /; do
    if curl -fs -o /dev/null --max-time 15 "$base$path"; then ok "GET $path"; else bad "GET $path does not answer"; fi
  done

  # every container running
  local states
  states="$(docker compose -f "$APP_DIR/deploy/compose.yml" ps -a --format '{{.Service}} {{.State}} {{.Health}}' 2>&1 || true)"
  if [ -z "$states" ]; then
    bad "no containers (docker compose ps: nothing)"
  else
    local service state health
    while read -r service state health; do
      if [ "$state" = "running" ] && [ "${health:-healthy}" != "unhealthy" ]; then
        ok "container $service: $state${health:+ ($health)}"
      else
        bad "container $service: $state${health:+ ($health)}"
      fi
    done <<<"$states"
  fi

  # the version that runs
  if [ -f "$APP_DIR/.deployed-sha" ]; then
    ok "deployed $(cut -c1-12 "$APP_DIR/.deployed-sha")"
  fi

  # backups: the newest one is recent
  local newest age_h max_h="${BACKUP_MAX_AGE_HOURS:-30}"
  newest="$(find "${BACKUP_DIR:-/nonexistent}" -maxdepth 1 -name 'portfolio-*.db.gz' -printf '%T@ %p\n' 2>/dev/null | sort -rn | head -n1 || true)"
  if [ -z "$newest" ]; then
    if [ -f "${DATA_DIR:-/nonexistent}/portfolio.db" ]; then bad "no backup in ${BACKUP_DIR:-?}"; else ok "no data yet, no backup needed"; fi
  else
    age_h=$(( ($(date +%s) - ${newest%%.*}) / 3600 ))
    if [ "$age_h" -le "$max_h" ]; then
      ok "newest backup ${age_h} h old: $(basename "${newest#* }")"
    else
      bad "newest backup is ${age_h} h old (more than $max_h h) - is the portfolio-backup.timer running?"
    fi
  fi

  # disk space for the data and for Docker
  local dir free_mb min_mb="${MIN_FREE_MB:-2048}"
  for dir in "${DATA_DIR:-/}" "$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker)"; do
    free_mb="$(df -Pm "$dir" 2>/dev/null | awk 'NR == 2 {print $4}')"
    [ -n "$free_mb" ] || continue
    if [ "$free_mb" -ge "$min_mb" ]; then ok "$free_mb MB free on $dir"; else bad "only $free_mb MB free on $dir"; fi
  done

  if [ "${#problems[@]}" -gt 0 ]; then
    printf '\n%s problem(s):\n' "${#problems[@]}"
    printf ' - %s\n' "${problems[@]}"
    exit 1
  fi
  printf '\nAll fine.\n'
}

main "$@" </dev/null; exit
