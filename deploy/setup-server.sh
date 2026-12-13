#!/usr/bin/env bash
#
# One-time setup of a server for Portfolio Tracker: an Oracle Cloud VM, an old laptop or
# a Raspberry Pi - any 64-bit Ubuntu or Debian (incl. Raspberry Pi OS 64-bit).
#
#   git clone https://github.com/tadeaseq/portfolio-tracker.git
#   sudo portfolio-tracker/deploy/setup-server.sh
#
# What it does (safe to run again - every step is skipped when already done):
#   1. installs Docker (official apt repository), Tailscale, git, curl, python3
#   2. creates the 'deploy' user (CI logs in as this user, it may run docker)
#   3. clones the app to /opt/portfolio-tracker, data in /var/lib/portfolio-tracker,
#      backups in /var/backups/portfolio-tracker, settings in deploy/.env
#   4. nightly backup (systemd timer)
#   5. connects the machine to your tailnet with Tailscale SSH, tag:server
#      (prints a login link the first time) and publishes the app on
#      https://<TS_HOSTNAME>.<your-tailnet>.ts.net - visible only inside your tailnet
#   6. deploys the newest commit of main
#
# Optional settings (environment variables):
#   TS_HOSTNAME=portfolio        machine name in the tailnet (part of the URL)
#   TS_AUTHKEY=tskey-auth-...    log in to Tailscale without the browser link
#   SKIP_TAILSCALE=1             install Tailscale but don't join a tailnet / publish the app
#                                (tests; the app is then only on http://127.0.0.1:8080)
#   DEPLOY_BRANCH=main           branch to deploy (another one only for trying things out)
#   REPO_URL, APP_DIR, DATA_DIR, BACKUP_DIR, HTTP_PORT, DEPLOY_USER
# On a second run, DATA_DIR, BACKUP_DIR, HTTP_PORT and DEPLOY_BRANCH come from the
# existing deploy/.env - that file is the server's configuration.

set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/tadeaseq/portfolio-tracker.git}"
APP_DIR="${APP_DIR:-/opt/portfolio-tracker}"
DATA_DIR="${DATA_DIR:-/var/lib/portfolio-tracker}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/portfolio-tracker}"
HTTP_PORT="${HTTP_PORT:-8080}"
DEPLOY_USER="${DEPLOY_USER:-deploy}"
DEPLOY_BRANCH="${DEPLOY_BRANCH:-main}"
TS_HOSTNAME="${TS_HOSTNAME:-portfolio}"
APP_UID=10001   # the app's user inside the backend container (backend/Dockerfile)

log()  { printf '\n== %s\n' "$*"; }
fail() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "run with sudo: sudo $0"
export DEBIAN_FRONTEND=noninteractive

# --- which system is this --------------------------------------------------------------
[ -r /etc/os-release ] || fail "/etc/os-release not found - only Ubuntu and Debian are supported"
# shellcheck disable=SC1091
. /etc/os-release
case " ${ID:-} ${ID_LIKE:-} " in
  *" ubuntu "*) DISTRO=ubuntu; CODENAME="${UBUNTU_CODENAME:-${VERSION_CODENAME:-}}" ;;
  *" debian "*|*" raspbian "*) DISTRO=debian; CODENAME="${VERSION_CODENAME:-}" ;;
  *) fail "unsupported system '${PRETTY_NAME:-unknown}' - use Ubuntu or Debian (Raspberry Pi OS 64-bit)" ;;
esac
[ -n "$CODENAME" ] || fail "cannot tell the release codename of ${PRETTY_NAME:-this system}"
ARCH="$(dpkg --print-architecture)"
case "$ARCH" in
  amd64|arm64) ;;
  *) fail "architecture $ARCH is not supported - a 64-bit system is needed (on a Raspberry Pi: Raspberry Pi OS 64-bit)" ;;
esac
echo "System: ${PRETTY_NAME:-$DISTRO $CODENAME} ($ARCH)"

# --- packages ----------------------------------------------------------------------------
log "Base packages"
apt-get update -q
apt-get install -y -q ca-certificates curl git gnupg python3 sudo >/dev/null

log "Docker"
if docker compose version >/dev/null 2>&1; then
  echo "already installed: $(docker --version)"
elif command -v docker >/dev/null 2>&1; then
  # e.g. Ubuntu's own docker.io package: Docker's packages conflict with it
  fail "Docker is installed without the compose plugin - install it ('apt-get install docker-compose-v2' on Ubuntu) or remove that Docker ('apt-get remove docker.io') and run this again"
else
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "https://download.docker.com/linux/$DISTRO/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$ARCH signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/$DISTRO $CODENAME stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin >/dev/null
  systemctl enable --now docker
  docker --version
fi

log "Tailscale"
if command -v tailscale >/dev/null 2>&1; then
  echo "already installed: tailscale $(tailscale version | head -n1)"
else
  curl -fsSL "https://pkgs.tailscale.com/stable/$DISTRO/$CODENAME.noarmor.gpg" \
    -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  curl -fsSL "https://pkgs.tailscale.com/stable/$DISTRO/$CODENAME.tailscale-keyring.list" \
    -o /etc/apt/sources.list.d/tailscale.list
  apt-get update -q
  apt-get install -y -q tailscale >/dev/null
  systemctl enable --now tailscaled
fi

# Building the frontend needs more memory than a 1 GB machine has (Oracle's AMD micro
# instance, older Raspberry Pis): add a swap file there.
mem_mb="$(awk '/MemTotal/ {print int($2 / 1024)}' /proc/meminfo)"
if [ "$mem_mb" -lt 3000 ] && [ -z "$(swapon --noheadings)" ]; then
  log "Swap (only ${mem_mb} MB of RAM)"
  if [ ! -f /swapfile ]; then
    fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
  fi
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  echo "2 GB swap file enabled"
fi

# --- user, directories, settings ---------------------------------------------------------
log "User '$DEPLOY_USER'"
if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash "$DEPLOY_USER"
  echo "created"
fi
usermod -aG docker "$DEPLOY_USER"   # docker access = deploys without sudo
DEPLOY_GROUP="$(id -gn "$DEPLOY_USER")"

as_deploy() { sudo -u "$DEPLOY_USER" -H "$@"; }

log "Repository"
install -d -o "$DEPLOY_USER" -g "$DEPLOY_GROUP" -m 0755 "$APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
  echo "already cloned: $APP_DIR"
else
  as_deploy git clone --quiet --branch "$DEPLOY_BRANCH" "$REPO_URL" "$APP_DIR"
  echo "cloned to $APP_DIR"
fi

ENV_FILE="$APP_DIR/deploy/.env"
if [ ! -f "$ENV_FILE" ]; then
  as_deploy tee "$ENV_FILE" >/dev/null <<EOF
# Portfolio Tracker - settings of this server (not in git, deploy/*.sh and compose read it)
DATA_DIR=$DATA_DIR
BACKUP_DIR=$BACKUP_DIR
# the app listens on 127.0.0.1:HTTP_PORT; tailscale serve publishes it in the tailnet
HTTP_PORT=$HTTP_PORT
# how many backups to keep in BACKUP_DIR
BACKUP_KEEP=30
# branch that gets deployed (CI deploys main)
DEPLOY_BRANCH=$DEPLOY_BRANCH
# Off-site copy of every backup, e.g. to Google Drive / OneDrive / B2 (see deploy/README.md):
# RCLONE_REMOTE=gdrive:portfolio-backups
EOF
  chmod 600 "$ENV_FILE"
  echo "created $ENV_FILE"
else
  echo "keeping existing $ENV_FILE"
fi
# the file wins over the defaults above (a second run must not undo a change made there)
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

log "Directories"
# Data: owned by the container's user; group = deploy user's group with setgid, so the
# database stays readable for backup.sh (which runs as the deploy user).
install -d -o "$APP_UID" -g "$DEPLOY_GROUP" -m 2750 "$DATA_DIR"
install -d -o "$DEPLOY_USER" -g "$DEPLOY_GROUP" -m 0750 "$BACKUP_DIR"
echo "data $DATA_DIR, backups $BACKUP_DIR"

# --- nightly backup ----------------------------------------------------------------------
log "Nightly backup (systemd timer)"
cat > /etc/systemd/system/portfolio-backup.service <<EOF
[Unit]
Description=Portfolio Tracker database backup

[Service]
Type=oneshot
User=$DEPLOY_USER
ExecStart=$APP_DIR/deploy/backup.sh daily
EOF
cat > /etc/systemd/system/portfolio-backup.timer <<'EOF'
[Unit]
Description=Nightly Portfolio Tracker database backup

[Timer]
OnCalendar=*-*-* 03:30:00
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now portfolio-backup.timer >/dev/null
systemctl list-timers portfolio-backup.timer --no-pager | head -n 2

# --- Tailscale ---------------------------------------------------------------------------
APP_URL="http://127.0.0.1:$HTTP_PORT (on this machine only)"
TS_NAME=""
if [ "${SKIP_TAILSCALE:-0}" = "1" ]; then
  log "Tailscale: skipped (SKIP_TAILSCALE=1)"
else
  log "Joining the tailnet"
  if tailscale status >/dev/null 2>&1; then
    echo "already connected"
    tailscale set --ssh
  else
    echo "Log in with the link below. Your tailnet's access policy must allow tag:server"
    echo "(tagOwners), see deploy/README.md - otherwise this step fails."
    up_args=(--ssh --hostname="$TS_HOSTNAME" --advertise-tags=tag:server)
    [ -n "${TS_AUTHKEY:-}" ] && up_args+=(--auth-key="$TS_AUTHKEY")
    tailscale up "${up_args[@]}"
  fi
  # HTTPS on https://<machine>.<tailnet>.ts.net -> the app. Only devices in your tailnet
  # can reach it (this is 'serve', not 'funnel'). The first time, it may print a link to
  # enable HTTPS certificates for the tailnet.
  tailscale serve --bg "$HTTP_PORT"
  TS_NAME="$(tailscale status --json | python3 -c 'import json, sys; print(json.load(sys.stdin)["Self"].get("DNSName", "").rstrip("."))')"
  if [ -n "$TS_NAME" ]; then
    APP_URL="https://$TS_NAME"
  else
    TS_NAME="$(tailscale ip -4 | head -n1)"
    APP_URL="http://$TS_NAME (MagicDNS is off in your tailnet - turn it on for HTTPS and a name)"
  fi
fi

# --- first deploy ------------------------------------------------------------------------
log "First deploy"
as_deploy git -C "$APP_DIR" fetch --quiet origin "+refs/heads/$DEPLOY_BRANCH:refs/remotes/origin/$DEPLOY_BRANCH"
SHA="$(as_deploy git -C "$APP_DIR" rev-parse "origin/$DEPLOY_BRANCH")"
as_deploy env APP_DIR="$APP_DIR" "$APP_DIR/deploy/deploy.sh" "$SHA"

cat <<EOF

=====================================================================
 Portfolio Tracker is running:  $APP_URL
 (open it on any device logged in to your Tailscale)

 For deploys from GitHub Actions set in the repository:
   variable DEPLOY_HOST = ${TS_NAME:-<the Tailscale name of this machine>}
 (+ the Tailscale secrets, see deploy/README.md)

 Backups: $BACKUP_DIR (nightly), restore: $APP_DIR/deploy/restore.sh <file>
=====================================================================
EOF
