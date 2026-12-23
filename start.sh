#!/usr/bin/env bash
#
# Spins up the whole Portfolio Tracker stack locally:
#   1. Backend (FastAPI via `uv`) with its database: one SQLite file,
#      backend/data/portfolio.db - no database server, no Docker
#   2. A test user + T212 broker account (only in a new, empty database)
#   3. Frontend (Next.js via npm)
#
# Usage:
#   chmod +x start.sh
#   ./start.sh
#
# Ctrl+C stops backend + frontend. The data stays in backend/data/portfolio.db
# (back it up by copying it while the app is stopped).
#
# Postgres instead (optional): start it yourself and pass its URL, e.g.
#   DATABASE_URL=postgresql://postgres:password@localhost:5432/portfolio_tracker ./start.sh

set -euo pipefail
[ "${DEBUG:-0}" = "1" ] && set -x || true   # DEBUG=1 ./start.sh  -> trace every command

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"

DB_FILE="$BACKEND_DIR/data/portfolio.db"
# Passed to the backend explicitly, so it wins over an old DATABASE_URL in backend/.env
export DATABASE_URL="${DATABASE_URL:-sqlite:///${DB_FILE}}"

BACKEND_LOG="$ROOT_DIR/backend.dev.log"
FRONTEND_LOG="$ROOT_DIR/frontend.dev.log"

# ---------------------------------------------------------------------------
# PATH fix: this script runs in a fresh bash, which does NOT load your
# ~/.zshrc / ~/.bashrc. Tools installed into user directories (uv, or node
# via nvm) therefore work in your terminal but are invisible in here.
# ---------------------------------------------------------------------------
#
# Works with `sudo ./start.sh` too: under sudo, $HOME is root's home, so we
# look for uv / node in the home of the user who ran sudo instead.
TOOLS_HOME="$HOME"
if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ]; then
  TOOLS_HOME="$(getent passwd "$SUDO_USER" 2>/dev/null | cut -d: -f6 || true)"
  [ -n "$TOOLS_HOME" ] || TOOLS_HOME="$(eval echo "~$SUDO_USER")"
fi
export PATH="$TOOLS_HOME/.local/bin:$TOOLS_HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v npm >/dev/null 2>&1 && [ -s "$TOOLS_HOME/.nvm/nvm.sh" ]; then
  set +u
  # shellcheck disable=SC1091
  . "$TOOLS_HOME/.nvm/nvm.sh" >/dev/null 2>&1 || true
  set -u
fi

# Default is plain `uv`. If your shell finds uv but this script does not, run:
#   UV_BIN="$(command -v uv)" ./start.sh
UV_BIN="${UV_BIN:-uv}"

STARTED=0
PIDS=()
cleanup() {
  # Only say anything if we actually got as far as starting the servers.
  if [ "$STARTED" -eq 1 ]; then
    echo ""
    echo "Stopping backend + frontend..."
    for pid in "${PIDS[@]:-}"; do
      [ -n "$pid" ] && kill "$pid" 2>/dev/null || true
    done
    case "$DATABASE_URL" in
      sqlite*) echo "Your data stays in ${DB_FILE}." ;;
    esac
  fi
  # Run via sudo? Hand everything we created (.env, .venv, node_modules, logs)
  # back to your normal user so it isn't left owned by root.
  if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ]; then
    chown -R "$SUDO_USER" "$BACKEND_DIR" "$FRONTEND_DIR" "$BACKEND_LOG" "$FRONTEND_LOG" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

fail() { echo "ERROR: $*" >&2; exit 1; }

# Runs the tool for real (instead of only looking it up with `command -v`),
# so a failure shows the actual reason instead of a generic "not found".
check_tool() {
  local name="$1"; shift
  local out
  if ! out="$("$name" "$@" 2>&1)"; then
    echo "ERROR: '$name' could not be run from inside start.sh." >&2
    echo "  Output of '$name $*':" >&2
    echo "$out" | sed 's/^/    /' >&2
    echo "  PATH inside the script: $PATH" >&2
    exit 1
  fi
}

echo "== 1/3 Checking required tools =="
check_tool "$UV_BIN" --version
check_tool npm --version
check_tool curl --version

case "$DATABASE_URL" in
  sqlite*) echo "Database: SQLite file ${DB_FILE}" ;;
  *)       echo "Database: ${DATABASE_URL%%://*} from DATABASE_URL (must already be running)" ;;
esac
if [ -f "$BACKEND_DIR/.env" ] && grep -q '^DATABASE_URL=postgres' "$BACKEND_DIR/.env"; then
  echo "NOTE: backend/.env still has a Postgres DATABASE_URL from the old start.sh."
  echo "      start.sh overrides it, but 'uv run uvicorn ...' started by hand would use it -"
  echo "      delete that line to use SQLite everywhere. Data from Postgres is not copied:"
  echo "      upload your CSV exports again (nothing gets duplicated)."
fi

echo "== 2/3 Backend =="
# NOTE: no `cd` anywhere in this script. If PATH contains a relative entry,
# a tool that is found from the repo root would stop being found after cd-ing
# into backend/ or frontend/ ("uv: command not found" even though it works in
# your terminal). uv --directory / npm --prefix do the cd for us instead.
"$UV_BIN" --directory "$BACKEND_DIR" sync

echo "Starting backend (uvicorn)..."
"$UV_BIN" --directory "$BACKEND_DIR" run uvicorn app.main:app --reload --port 8000 > "$BACKEND_LOG" 2>&1 &
BACKEND_PID=$!
PIDS+=("$BACKEND_PID")
STARTED=1

echo -n "Waiting for backend on :8000"
for _ in $(seq 1 90); do
  curl -sf http://localhost:8000/health >/dev/null 2>&1 && break
  kill -0 "$BACKEND_PID" 2>/dev/null || { echo ""; tail -n 30 "$BACKEND_LOG"; fail "Backend process died - see log above (${BACKEND_LOG})"; }
  echo -n "."
  sleep 1
done
curl -sf http://localhost:8000/health >/dev/null 2>&1 || { echo ""; tail -n 30 "$BACKEND_LOG"; fail "Backend not healthy after 90s (log: ${BACKEND_LOG})"; }
echo " ready."

echo "Seeding test user + T212 broker account (only on the first start)..."
"$UV_BIN" --directory "$BACKEND_DIR" run python -m app.dev_seed

echo "== 3/3 Frontend =="
[ -d "$FRONTEND_DIR/node_modules" ] || npm --prefix "$FRONTEND_DIR" install

echo "Starting frontend (npm run dev)..."
npm --prefix "$FRONTEND_DIR" run dev > "$FRONTEND_LOG" 2>&1 &
PIDS+=($!)

echo ""
echo "-------------------------------------------------"
echo " Backend:   http://localhost:8000/docs"
echo " Frontend:  http://localhost:3000"
echo " Logs:      ${BACKEND_LOG} / ${FRONTEND_LOG}"
echo " Database:  ${DATABASE_URL}"
echo "-------------------------------------------------"
echo "Press Ctrl+C to stop backend + frontend."
echo ""

wait