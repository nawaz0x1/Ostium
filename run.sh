#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# Ostium one-command local boot script
#
# Starts BOTH processes of Ostium against the shared SQLite WAL database:
#   1. ostium-gateway — Rust data-plane API (OpenAI + Anthropic compatible), :3000
#   2. ostium-web     — Python FastAPI control plane / dashboard / admin, :3001
#
# Usage:
#   ./run.sh [start]   Start both services (background, waits for /health), default
#   ./run.sh stop      Stop services tracked in data/*.pid
#   ./run.sh restart   Restart both services
#   ./run.sh restart-web    Restart only ostium-web (gateway stays up)
#   ./run.sh stop-web / start-web   Control only ostium-web
#   ./run.sh status    Show PID + health status for both services
#   ./run.sh logs      Tail recent logs for both services
#
# Environment overrides (all optional; sensible local defaults):
#   OSTIUM_DATA_DIR        default: ./data
#   OSTIUM_DATABASE_URL    default: sqlite://$OSTIUM_DATA_DIR/ostium.db
#   OSTIUM_ENCRYPTION_KEY  default: read from $OSTIUM_DATA_DIR/.enc_key (auto-created if missing)
#   OSTIUM_GATEWAY_BIND    default: 127.0.0.1:3000
#   OSTIUM_WEB_BIND        default: 127.0.0.1:3001
#   OSTIUM_ADMIN_EMAIL     default: admin@ostium.local (first-boot admin seed)
#   OSTIUM_ADMIN_PASSWORD  REQUIRED (no default; supply a strong value via .env)
#   OSTIUM_GATEWAY_BIN     default: ./target/release/ostium-gateway (or ./ostium-gateway in archive)
#   OSTIUM_WEB_PYTHON      default: ./.venv/bin/python if present, else python3
#
# Optional local environment file: ./.env (sourced before defaults; keep it git-ignored).
# Python dependencies: install once with
#   python3 -m venv .venv && source .venv/bin/activate && pip install -r webapp/requirements.txt
# Or run with an existing PYTHONPATH pointing at installed deps (script preserves PYTHONPATH).
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

DATA_DIR="${OSTIUM_DATA_DIR:-$ROOT/data}"
LOG_DIR="${OSTIUM_LOG_DIR:-$DATA_DIR/logs}"
PID_DIR="${OSTIUM_PID_DIR:-$DATA_DIR}"
WEB_PID_FILE="$PID_DIR/ostium-web.pid"
GW_PID_FILE="$PID_DIR/ostium-gateway.pid"
WEB_LOG="$LOG_DIR/ostium-web.log"
GW_LOG="$LOG_DIR/ostium-gateway.log"

# Load optional local env file before applying defaults (so explicit env/.env wins).
if [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env"
  set +a
fi

mkdir -p "$DATA_DIR" "$LOG_DIR" "$PID_DIR"
chmod 700 "$DATA_DIR" 2>/dev/null || true

# ── Shared secrets / database defaults ──────────────────────────────────────
if [[ -z "${OSTIUM_ENCRYPTION_KEY:-}" ]]; then
  if [[ ! -s "$DATA_DIR/.enc_key" ]]; then
    if command -v openssl >/dev/null 2>&1; then
      openssl rand -hex 32 > "$DATA_DIR/.enc_key"
    else
      python3 -c 'import secrets; print(secrets.token_hex(32))' > "$DATA_DIR/.enc_key"
    fi
    chmod 600 "$DATA_DIR/.enc_key"
    echo "Created new master encryption key: $DATA_DIR/.enc_key"
  fi
  OSTIUM_ENCRYPTION_KEY="$(cat "$DATA_DIR/.enc_key")"
fi
export OSTIUM_ENCRYPTION_KEY
export OSTIUM_DATABASE_URL="${OSTIUM_DATABASE_URL:-sqlite://$DATA_DIR/ostium.db}"
export OSTIUM_GATEWAY_BIND="${OSTIUM_GATEWAY_BIND:-127.0.0.1:3000}"
export OSTIUM_WEB_BIND="${OSTIUM_WEB_BIND:-127.0.0.1:3001}"
export OSTIUM_ADMIN_EMAIL="${OSTIUM_ADMIN_EMAIL:-admin@ostium.local}"
export OSTIUM_ADMIN_PASSWORD="${OSTIUM_ADMIN_PASSWORD:-}"
export RUST_LOG="${RUST_LOG:-info}"

WEB_PORT="${OSTIUM_WEB_BIND##*:}"
GW_PORT="${OSTIUM_GATEWAY_BIND##*:}"
WEB_HEALTH="http://127.0.0.1:${WEB_PORT}/health"
GW_HEALTH="http://127.0.0.1:${GW_PORT}/health"

# ── Executable resolution ───────────────────────────────────────────────────
find_gateway_binary() {
  if [[ -n "${OSTIUM_GATEWAY_BIN:-}" && -x "$OSTIUM_GATEWAY_BIN" ]]; then
    echo "$OSTIUM_GATEWAY_BIN"; return 0
  fi
  if [[ -x "$ROOT/target/release/ostium-gateway" ]]; then
    echo "$ROOT/target/release/ostium-gateway"; return 0
  fi
  if [[ -x "$ROOT/ostium-gateway" ]]; then
    echo "$ROOT/ostium-gateway"; return 0
  fi
  if command -v cargo >/dev/null 2>&1; then
    echo "Building ostium-gateway (release)..." >&2
    cargo build --release -p ostium-gateway >&2
    if [[ -x "$ROOT/target/release/ostium-gateway" ]]; then
      echo "$ROOT/target/release/ostium-gateway"; return 0
    fi
  fi
  echo "ERROR: ostium-gateway binary not found and cargo build failed." >&2
  echo "       Build it with: cargo build --release -p ostium-gateway" >&2
  return 1
}

find_web_python() {
  if [[ -n "${OSTIUM_WEB_PYTHON:-}" && -x "$OSTIUM_WEB_PYTHON" ]]; then
    echo "$OSTIUM_WEB_PYTHON"; return 0
  fi
  if [[ -x "$ROOT/.venv/bin/python" ]]; then
    echo "$ROOT/.venv/bin/python"; return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    echo "python3"; return 0
  fi
  echo "ERROR: python3 not found." >&2
  return 1
}

check_web_deps() {
  local py="$1"
  local web_path="$ROOT/webapp${PYTHONPATH:+:$PYTHONPATH}"
  if ! PYTHONPATH="$web_path" "$py" -c 'import fastapi, uvicorn, jinja2, cryptography, argon2, requests' >/dev/null 2>&1; then
    echo "ERROR: Python webapp dependencies are missing." >&2
    echo "Install them with:" >&2
    echo "  python3 -m venv .venv && source .venv/bin/activate && pip install -r webapp/requirements.txt" >&2
    return 1
  fi
}

# ── Process helpers ─────────────────────────────────────────────────────────
pid_alive() {
  local file="$1"
  [[ -f "$file" ]] || return 1
  local pid
  pid="$(cat "$file" 2>/dev/null || true)"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

wait_health() {
  local name="$1" url="$2" pid_file="$3" log_file="$4"
  for _ in $(seq 1 40); do
    if curl -sf --max-time 1 "$url" >/dev/null 2>&1; then
      return 0
    fi
    if ! pid_alive "$pid_file"; then
      echo "ERROR: $name exited before becoming healthy. Recent log:" >&2
      tail -n 30 "$log_file" >&2 || true
      return 1
    fi
    sleep 0.25
  done
  echo "ERROR: $name did not become healthy at $url. Recent log:" >&2
  tail -n 30 "$log_file" >&2 || true
  return 1
}

db_has_active_admin() {
  local py="$1" web_py_path="$2"
  PYTHONPATH="$web_py_path" "$py" - <<'PY' >/dev/null 2>&1
import os, sqlite3, sys
from ostium_web.config import resolve_sqlite_path
path = resolve_sqlite_path(os.environ.get("OSTIUM_DATABASE_URL", ""))
if not path or path == ":memory:" or not os.path.exists(path):
    sys.exit(1)
try:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    row = conn.execute("SELECT 1 FROM users WHERE role = 'admin' AND status = 'active' LIMIT 1").fetchone()
    conn.close()
except Exception:
    sys.exit(1)
sys.exit(0 if row else 1)
PY
}

check_admin_seed() {
  local py="$1" web_py_path="$2"
  if [[ -z "${OSTIUM_ADMIN_PASSWORD:-}" ]]; then
    if db_has_active_admin "$py" "$web_py_path"; then
      echo "Note: OSTIUM_ADMIN_PASSWORD not set; existing active admin found in database, skipping initial admin seed."
    else
      echo "ERROR: OSTIUM_ADMIN_PASSWORD must be set (e.g. in .env); refusing to seed a new admin with a default password." >&2
      exit 1
    fi
  elif [[ "${OSTIUM_ADMIN_PASSWORD}" == "ChangeMeStrongPassword123!" ]]; then
    echo "WARNING: OSTIUM_ADMIN_PASSWORD is the publicly documented default; change it before exposing this instance." >&2
  fi
}

start_services() {
  local gw_bin py web_py_path
  gw_bin="$(find_gateway_binary)"
  py="$(find_web_python)"
  check_web_deps "$py"
  web_py_path="$ROOT/webapp${PYTHONPATH:+:$PYTHONPATH}"
  check_admin_seed "$py" "$web_py_path"

  if pid_alive "$GW_PID_FILE"; then
    echo "ostium-gateway already running (pid $(cat "$GW_PID_FILE"))"
  else
    rm -f "$GW_PID_FILE"
    echo "Starting ostium-gateway on $OSTIUM_GATEWAY_BIND ..."
    nohup "$gw_bin" >>"$GW_LOG" 2>&1 &
    echo $! > "$GW_PID_FILE"
  fi
  if pid_alive "$WEB_PID_FILE"; then
    echo "ostium-web already running (pid $(cat "$WEB_PID_FILE"))"
  else
    rm -f "$WEB_PID_FILE"
    echo "Starting ostium-web on $OSTIUM_WEB_BIND ..."
    nohup env PYTHONPATH="$web_py_path" PYTHONUNBUFFERED=1 "$py" -m ostium_web >>"$WEB_LOG" 2>&1 &
    echo $! > "$WEB_PID_FILE"
  fi

  wait_health "ostium-gateway" "$GW_HEALTH" "$GW_PID_FILE" "$GW_LOG"
  wait_health "ostium-web" "$WEB_HEALTH" "$WEB_PID_FILE" "$WEB_LOG"

  echo
  echo "Ostium is running:"
  echo "  Gateway (OpenAI + Anthropic API) : http://${OSTIUM_GATEWAY_BIND}"
  echo "  Web control plane / dashboard    : http://${OSTIUM_WEB_BIND}"
  echo "  Docs & setup guide               : http://${OSTIUM_WEB_BIND}/docs"
  echo "  Admin console                    : http://${OSTIUM_WEB_BIND}/admin"
  echo "  Admin login                      : ${OSTIUM_ADMIN_EMAIL} (password from OSTIUM_ADMIN_PASSWORD)"
  echo "  Database                         : ${OSTIUM_DATABASE_URL}"
  echo "  Logs                             : $GW_LOG · $WEB_LOG"
  echo
  echo "Stop with: ./run.sh stop    Status: ./run.sh status    Logs: ./run.sh logs"
}

stop_services() {
  local stopped=0
  for pair in "ostium-web:$WEB_PID_FILE" "ostium-gateway:$GW_PID_FILE"; do
    local name file
    name="${pair%%:*}"
    file="${pair#*:}"
    if pid_alive "$file"; then
      local pid; pid="$(cat "$file")"
      echo "Stopping $name (pid $pid) ..."
      kill "$pid" 2>/dev/null || true
      for _ in $(seq 1 20); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.1
      done
      if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
      fi
      stopped=1
    fi
    rm -f "$file"
  done
  if [[ "$stopped" -eq 0 ]]; then
    echo "No running Ostium services found (no live pid files)."
  else
    echo "Stopped."
  fi
}

stop_web_service() {
  if pid_alive "$WEB_PID_FILE"; then
    local pid; pid="$(cat "$WEB_PID_FILE")"
    echo "Stopping ostium-web (pid $pid) ..."
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.1
    done
    if kill -0 "$pid" 2>/dev/null; then kill -9 "$pid" 2>/dev/null || true; fi
    rm -f "$WEB_PID_FILE"
    echo "Stopped ostium-web."
  else
    rm -f "$WEB_PID_FILE"
    echo "ostium-web is not running."
  fi
}

start_web_service() {
  local py web_py_path
  py="$(find_web_python)"
  check_web_deps "$py"
  web_py_path="$ROOT/webapp${PYTHONPATH:+:$PYTHONPATH}"
  check_admin_seed "$py" "$web_py_path"
  if pid_alive "$WEB_PID_FILE"; then
    echo "ostium-web already running (pid $(cat "$WEB_PID_FILE"))"
  else
    rm -f "$WEB_PID_FILE"
    echo "Starting ostium-web on $OSTIUM_WEB_BIND ..."
    nohup env PYTHONPATH="$web_py_path" PYTHONUNBUFFERED=1 "$py" -m ostium_web >>"$WEB_LOG" 2>&1 &
    echo $! > "$WEB_PID_FILE"
  fi
  wait_health "ostium-web" "$WEB_HEALTH" "$WEB_PID_FILE" "$WEB_LOG"
  echo "ostium-web is running at http://${OSTIUM_WEB_BIND} (gateway untouched)"
}

status_services() {
  for pair in "ostium-web:$WEB_PID_FILE:$WEB_HEALTH" "ostium-gateway:$GW_PID_FILE:$GW_HEALTH"; do
    local name rest file url
    name="${pair%%:*}"
    rest="${pair#*:}"
    file="${rest%%:*}"
    url="${rest#*:}"
    if pid_alive "$file"; then
      local health="unhealthy"
      curl -sf --max-time 1 "$url" >/dev/null 2>&1 && health="healthy"
      echo "$name: running (pid $(cat "$file")) — $health — $url"
    else
      echo "$name: stopped"
    fi
  done
}

tail_logs() {
  echo "── ostium-web log ($WEB_LOG) ──"
  tail -n 30 "$WEB_LOG" 2>/dev/null || echo "(no log yet)"
  echo
  echo "── ostium-gateway log ($GW_LOG) ──"
  tail -n 30 "$GW_LOG" 2>/dev/null || echo "(no log yet)"
}

cmd="${1:-start}"
case "$cmd" in
  start) start_services ;;
  stop) stop_services ;;
  restart) stop_services; start_services ;;
  restart-web) stop_web_service; start_web_service ;;
  stop-web) stop_web_service ;;
  start-web) start_web_service ;;
  status) status_services ;;
  logs) tail_logs ;;
  -h|--help) sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//' ;;
  *) echo "Usage: $0 [start|stop|restart|restart-web|stop-web|start-web|status|logs]" >&2; exit 2 ;;
esac
