#!/usr/bin/env bash
#
# Deploys one commit of the main branch on this server:
#   git checkout -> backup of the database -> docker build -> start -> health check
# If the new version does not come up healthy, it goes back to the previous one.
#
# On the server (as the deploy user):
#   /opt/portfolio-tracker/deploy/deploy.sh <full commit sha>
#
# From CI (.github/workflows/deploy.yml) the script is sent over SSH from the commit
# being deployed, so a change to this script takes effect in the same deploy:
#   ssh deploy@portfolio 'bash -s' -- <sha> < deploy/deploy.sh
#
# Settings: deploy/.env (DATA_DIR, BACKUP_DIR, HTTP_PORT, ...), see deploy/README.md.
# Environment overrides:
#   APP_DIR=/opt/portfolio-tracker   where the repository is checked out
#   ALLOW_OLDER=1                    allow deploying a commit older than the current one
#                                    (a manual rollback)
#   WAIT_TIMEOUT=300                 seconds to wait for the containers to become healthy

set -euo pipefail

log()  { printf '\n== %s\n' "$*"; }
fail() { echo "ERROR: $*" >&2; exit 1; }

compose() { docker compose -f "$APP_DIR/deploy/compose.yml" "$@"; }

# Waits until the app answers through the proxy, i.e. the same way the browser reaches it:
# the backend (/api/health), the frontend and its own way to the backend (/healthz) and
# the dashboard page itself.
http_ok() { curl -fs -o /dev/null --max-time 10 "http://127.0.0.1:${HTTP_PORT:-8080}$1"; }
check_health() {
  local _
  for _ in $(seq 1 30); do
    if http_ok /api/health && http_ok /healthz && http_ok /; then return 0; fi
    sleep 2
  done
  echo "the app does not answer on http://127.0.0.1:${HTTP_PORT:-8080} (/api/health, /healthz, /)" >&2
  return 1
}

# A full disk breaks the build halfway or, worse, the database. Stop early.
check_disk() {
  local root avail_mb
  root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker)"
  avail_mb="$(df -Pm "$root" 2>/dev/null | awk 'NR == 2 {print $4}')"
  [ -n "$avail_mb" ] || return 0
  if [ "$avail_mb" -lt 1024 ]; then
    fail "only ${avail_mb} MB free for Docker ($root) - free some space first, e.g. 'docker system prune'"
  elif [ "$avail_mb" -lt 3072 ]; then
    echo "WARNING: only ${avail_mb} MB free for Docker ($root)" >&2
  fi
}

load_settings() {
  local env_file="$APP_DIR/deploy/.env"
  [ -f "$env_file" ] || fail "$env_file is missing - run deploy/setup-server.sh first (see deploy/README.md)"
  set -a
  # shellcheck disable=SC1090
  . "$env_file"
  set +a
  : "${DATA_DIR:?DATA_DIR is not set in deploy/.env}"
  [ -d "$DATA_DIR" ] || fail "DATA_DIR $DATA_DIR does not exist - run deploy/setup-server.sh"
  [ "$(stat -c %u "$DATA_DIR")" = "10001" ] \
    || fail "DATA_DIR $DATA_DIR must be owned by uid 10001 (the app's user in the container)"
}

# Builds the version that is checked out right now. A deploy also refreshes the base images
# (security updates of Python/Node/Caddy); a rollback uses what is already here, so it
# works even when Docker Hub is unreachable.
build_images() {
  if [ "${1:-}" = "--pull" ]; then
    compose build --pull && compose pull --quiet --ignore-buildable
  else
    compose build
  fi
}

# Starts what build_images built and checks it. Until this runs, the old containers keep
# serving: a failed build changes nothing that is running.
start_containers() {
  compose up -d --remove-orphans --wait --wait-timeout "${WAIT_TIMEOUT:-300}" \
    && compose exec -T backend python -m app.dev_seed >/dev/null \
    && check_health
}

show_failure() {
  echo "--- containers:" >&2
  compose ps -a >&2 || true
  echo "--- last log lines:" >&2
  compose logs --no-color --tail 40 >&2 || true
}

main() {
  local sha="${1:-}"
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || fail "usage: deploy.sh <full 40-character commit sha>"

  # Run from a file inside a checkout: that checkout. Sent over stdin: APP_DIR or the default.
  local self="${BASH_SOURCE[0]:-}"
  if [ -z "${APP_DIR:-}" ] && [ -n "$self" ] && [ -f "$self" ]; then
    APP_DIR="$(cd "$(dirname "$self")/.." && pwd)"
  fi
  APP_DIR="${APP_DIR:-/opt/portfolio-tracker}"
  [ -d "$APP_DIR/.git" ] || fail "$APP_DIR is not a git checkout - run deploy/setup-server.sh first"
  cd "$APP_DIR"

  # one deploy at a time
  exec 9>"$APP_DIR/.deploy.lock"
  flock -n 9 || fail "another deploy is running"

  load_settings
  local branch="${DEPLOY_BRANCH:-main}"

  log "Fetching $branch"
  git fetch --quiet origin "+refs/heads/$branch:refs/remotes/origin/$branch"
  git cat-file -e "$sha^{commit}" 2>/dev/null || fail "commit $sha not found in origin"
  git merge-base --is-ancestor "$sha" "origin/$branch" \
    || fail "commit $sha is not on the $branch branch - only $branch gets deployed"

  local prev
  prev="$(cat .deployed-sha 2>/dev/null || true)"
  if [ -n "$prev" ] && [ "$prev" != "$sha" ] && git merge-base --is-ancestor "$sha" "$prev" 2>/dev/null \
     && [ "${ALLOW_OLDER:-0}" != "1" ]; then
    fail "$sha is older than the deployed $prev - run with ALLOW_OLDER=1 to roll back on purpose"
  fi
  # Settings belong to deploy/.env, which is not in git. A hand edit of a tracked file would
  # be silently overwritten by the checkout below, so stop and say so instead.
  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    git status --short --untracked-files=no >&2
    fail "tracked files in $APP_DIR were changed by hand (see above); undo it with 'git checkout -- .'"
  fi

  check_disk

  echo "Deploying ${sha:0:12}${prev:+ (currently ${prev:0:12})}: $(git log -1 --format=%s "$sha")"
  local orig_head
  orig_head="$(git rev-parse HEAD)"
  git checkout --quiet --detach "$sha"

  log "Backing up the database"
  if ! deploy/backup.sh "pre-deploy-${sha:0:12}"; then
    git checkout --quiet --detach "$orig_head"
    fail "backup failed - nothing was deployed, the running version is unchanged"
  fi

  log "Building"
  if ! build_images --pull; then
    # Nothing running was touched. Rebuild the old images (from cache) all the same, so
    # the image tags match the running containers again for later `docker compose up`s.
    git checkout --quiet --detach "$orig_head"
    build_images >/dev/null 2>&1 || echo "WARNING: could not rebuild the old images" >&2
    fail "build of ${sha:0:12} failed - nothing was deployed, the running version is unchanged"
  fi

  log "Starting"
  if start_containers; then
    echo "$sha" > .deployed-sha
    docker image prune -f >/dev/null || true
    log "Deployed ${sha:0:12}"
    compose ps
    return 0
  fi

  show_failure
  if [ -z "$prev" ]; then
    fail "deploy of ${sha:0:12} failed and there is no previous version to go back to"
  fi
  log "Deploy of ${sha:0:12} FAILED - going back to ${prev:0:12}"
  git checkout --quiet --detach "$prev"
  if build_images && start_containers; then
    echo "Rolled back: ${prev:0:12} is running again." >&2
  else
    show_failure
    echo "Rollback to ${prev:0:12} failed as well - the app is probably down." >&2
  fi
  exit 1
}

# Everything is inside main, so the whole script has been read before anything runs:
# safe when it arrives over stdin (bash -s) and when git replaces this file mid-deploy.
main "$@" </dev/null; exit
