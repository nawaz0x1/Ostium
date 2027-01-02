#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# Ostium automated server update + restart
#
# Run this on the server (usually /opt/ostium) from inside the Git clone:
#
#   ./update_and_restart.sh
#
# What it does:
#   1. Checks git repo is clean, fetches origin/<branch> (default main)
#   2. Stops the running Ostium service (systemd unit "ostium" if present,
#      otherwise ./run.sh stop)
#   3. Backs up data/ostium.db* and data/.enc_key into data/backups/<timestamp>/
#   4. Fast-forward pulls the latest code
#   5. Installs webapp Python dependencies into .venv
#   6. Rebuilds ostium-gateway ONLY if crates/ / Cargo.toml / Cargo.lock / migrations/ changed
#      since previous server commit (or if binary missing, or --rebuild)
#      Copies the binary to ./ostium-gateway (run.sh prefers it)
#   7. Starts the service again and waits for webapp + gateway /health
#
# Usage:
#   ./update_and_restart.sh [options]
#
# Options:
#   --branch NAME     Git branch to pull (default: main)
#   --no-pull         Skip git fetch/pull (still backup + deps + restart)
#   --rebuild         Force Rust gateway rebuild even if crates/ unchanged
#   --clean-target    Remove target/ after copying the built gateway binary
#   --skip-backup     Skip DB/.enc_key backup (not recommended)
#   --service NAME    Systemd service name (default: ostium)
#   --web-only        Deploy webapp-only changes: leave the Rust gateway running untouched
#   --no-restart      Do migration/update only; don't stop/start services
#   -h, --help        Show this help
#
# Useful env overrides:
#   OSTIUM_DATA_DIR=/opt/ostium/data
#   OSTIUM_BACKUP_DIR=/opt/ostium/data/backups
#   OSTIUM_CARGO_JOBS=1          # use 1 on 1 GB EC2 to avoid OOM
#   OSTIUM_PYTHON_BIN=python3.11 # only used if .venv must be created
#   OSTIUM_WEB_BIND=127.0.0.1:3001 / OSTIUM_GATEWAY_BIND=127.0.0.1:3000
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

BRANCH="main"
DO_PULL=1
FORCE_REBUILD=0
CLEAN_TARGET=0
SKIP_BACKUP=0
NO_RESTART=0
WEB_ONLY=0
SERVICE_NAME="${OSTIUM_SYSTEMD_SERVICE:-ostium}"
SUDO=""
if [[ "$EUID" -ne 0 ]] && command -v sudo >/dev/null 2>&1; then
  SUDO="sudo"
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --branch)        BRANCH="${2:?--branch requires a value}"; shift 2 ;;
    --no-pull)       DO_PULL=0; shift ;;
    --rebuild)       FORCE_REBUILD=1; shift ;;
    --clean-target)  CLEAN_TARGET=1; shift ;;
    --skip-backup)   SKIP_BACKUP=1; shift ;;
    --service)       SERVICE_NAME="${2:?--service requires a value}"; shift 2 ;;
    --web-only)      WEB_ONLY=1; shift ;;
    --no-restart)    NO_RESTART=1; shift ;;
    -h|--help)       sed -n '2,45p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $1 (use --help)" >&2; exit 2 ;;
  esac
done

log()  { printf '\033[1;33m[ostium-update]\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31m[ostium-update] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# ── Load .env (same as run.sh) so DATA_DIR/binds match the running service ──
if [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env" 2>/dev/null || fail "Failed to source $ROOT/.env (check shell quoting)"
  set +a
fi

DATA_DIR="${OSTIUM_DATA_DIR:-$ROOT/data}"
BACKUP_ROOT="${OSTIUM_BACKUP_DIR:-$DATA_DIR/backups}"
WEB_BIND="${OSTIUM_WEB_BIND:-127.0.0.1:3001}"
GW_BIND="${OSTIUM_GATEWAY_BIND:-127.0.0.1:3000}"
WEB_PORT="${WEB_BIND##*:}"
GW_PORT="${GW_BIND##*:}"
WEB_HEALTH="http://127.0.0.1:${WEB_PORT}/health"
GW_HEALTH="http://127.0.0.1:${GW_PORT}/health"

# ── Detect systemd services (single unit or split web/gateway units) ─────────
SYSTEMD_UNITS=()
unit_exists() {
  local n="$1"
  [[ -f "/etc/systemd/system/${n}.service" || -f "/lib/systemd/system/${n}.service" || -f "/usr/lib/systemd/system/${n}.service" ]]
}
if command -v systemctl >/dev/null 2>&1; then
  if unit_exists "$SERVICE_NAME"; then
    SYSTEMD_UNITS=("$SERVICE_NAME")
  elif unit_exists "ostium-web" || unit_exists "ostium-gateway"; then
    unit_exists "ostium-gateway" && SYSTEMD_UNITS+=("ostium-gateway")
    unit_exists "ostium-web" && SYSTEMD_UNITS+=("ostium-web")
  fi
fi

stop_services() {
  if [[ "${#SYSTEMD_UNITS[@]}" -gt 0 ]]; then
    for unit in "${SYSTEMD_UNITS[@]}"; do
      log "Stopping systemd service ${unit}..."
      $SUDO systemctl stop "$unit" || true
    done
  elif [[ -x "$ROOT/run.sh" ]]; then
    log "Stopping services via ./run.sh stop..."
    "$ROOT/run.sh" stop || true
  else
    log "No run.sh/systemd service; continuing without stopping."
  fi
}

start_services() {
  if [[ "${#SYSTEMD_UNITS[@]}" -gt 0 ]]; then
    for unit in "${SYSTEMD_UNITS[@]}"; do
      log "Starting systemd service ${unit}..."
      $SUDO systemctl start "$unit"
    done
  elif [[ -x "$ROOT/run.sh" ]]; then
    log "Starting services via ./run.sh start..."
    "$ROOT/run.sh" start
  else
    fail "Neither systemd unit '${SERVICE_NAME}' nor ./run.sh is available to start Ostium"
  fi
}

WEB_UNIT=""
stop_web_only() {
  if [[ "${#SYSTEMD_UNITS[@]}" -gt 0 ]]; then
    for unit in "${SYSTEMD_UNITS[@]}"; do
      if [[ "$unit" == "ostium-web" || "$unit" == "${SERVICE_NAME}-web" ]]; then
        log "Stopping webapp systemd service ${unit} (gateway untouched)..."
        $SUDO systemctl stop "$unit" || true
        WEB_UNIT="$unit"
        return 0
      fi
    done
    fail "--web-only requires a separate ostium-web unit; found: ${SYSTEMD_UNITS[*]} (run full update or use ./run.sh restart-web)"
  elif [[ -x "$ROOT/run.sh" ]]; then
    log "Stopping ostium-web only via ./run.sh stop-web (gateway untouched)..."
    "$ROOT/run.sh" stop-web || true
  else
    fail "No run.sh/systemd webapp service available for --web-only"
  fi
}

start_web_only() {
  if [[ -n "$WEB_UNIT" ]]; then
    log "Starting webapp systemd service ${WEB_UNIT} (gateway remains untouched)..."
    $SUDO systemctl start "$WEB_UNIT"
  elif [[ -x "$ROOT/run.sh" ]]; then
    log "Starting ostium-web only via ./run.sh start-web (gateway untouched)..."
    "$ROOT/run.sh" start-web
  else
    fail "No run.sh/systemd webapp service available for --web-only"
  fi
}

wait_health() {
  local name="$1" url="$2" i
  for i in $(seq 1 60); do
    if curl -sf --max-time 1 "$url" >/dev/null 2>&1; then
      log "$name healthy: $url"
      return 0
    fi
    sleep 0.5
  done
  return 1
}

# ── Pre-flight git checks BEFORE stopping production ────────────────────────
PREV_COMMIT=""
NEW_COMMIT=""
TARGET_COMMIT=""
if [[ "$DO_PULL" -eq 1 ]]; then
  command -v git >/dev/null 2>&1 || fail "git is not installed"
  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail "$ROOT is not a git repository (use release archive update instead)"
  if ! git diff --quiet || ! git diff --cached --quiet; then
    fail "Tracked files have local changes. Commit/stash them before running this script (git status)."
  fi
  PREV_COMMIT="$(git rev-parse HEAD)"
  log "Fetching origin/${BRANCH}..."
  git fetch origin "$BRANCH" || fail "git fetch origin ${BRANCH} failed (check credentials/network)"
  TARGET_COMMIT="$(git rev-parse "origin/${BRANCH}")"
  if [[ "$PREV_COMMIT" == "$TARGET_COMMIT" ]]; then
    log "Already up to date at ${PREV_COMMIT:0:7}; will still run backup/deps/restart."
  else
    log "Updating ${PREV_COMMIT:0:7} -> $(git rev-parse --short "origin/${BRANCH}")"
  fi
else
  log "Skipping git pull (--no-pull)."
  if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    PREV_COMMIT="$(git rev-parse HEAD)"
  fi
fi

if [[ "$WEB_ONLY" -eq 1 && "$DO_PULL" -eq 1 && -n "$PREV_COMMIT" && -n "$TARGET_COMMIT" && "$PREV_COMMIT" != "$TARGET_COMMIT" ]]; then
  if git diff --name-only "$PREV_COMMIT" "$TARGET_COMMIT" | grep -Eq '^(crates/|Cargo\.toml$|Cargo\.lock$|migrations/)'; then
    fail "--web-only requested but this update changes gateway/Rust/migrations files; run the full update instead."
  fi
fi

stopped=0
# On failure after stopping, try to bring the previous version back up.
on_exit() {
  local code=$?
  if [[ "$code" -ne 0 && "$stopped" -eq 1 ]]; then
    printf '\n\033[1;31m[ostium-update] Update failed; attempting to restart current services...\033[0m\n' >&2
    if [[ "$WEB_ONLY" -eq 1 ]]; then start_web_only >/dev/null 2>&1 || true; else start_services >/dev/null 2>&1 || true; fi
  fi
  exit "$code"
}
trap on_exit EXIT

if [[ "$NO_RESTART" -eq 0 ]]; then
  if [[ "$WEB_ONLY" -eq 1 ]]; then
    stop_web_only
  else
    stop_services
  fi
  stopped=1
else
  log "--no-restart: skipping service stop/start."
fi

# ── Backup DB + encryption key ───────────────────────────────────────────────
if [[ "$SKIP_BACKUP" -eq 0 ]]; then
  STAMP="$(date +%F-%H%M%S)"
  BACKUP_DIR="$BACKUP_ROOT/$STAMP"
  if [[ -d "$DATA_DIR" ]]; then
    mkdir -p "$BACKUP_DIR"
    copied=0
    if [[ -f "$DATA_DIR/ostium.db" ]]; then
      BACKUP_PY=""
      if [[ -x "$ROOT/.venv/bin/python" ]]; then BACKUP_PY="$ROOT/.venv/bin/python"; elif command -v python3 >/dev/null 2>&1; then BACKUP_PY="python3"; fi
      if [[ -n "$BACKUP_PY" ]]; then
        # Consistent online snapshot even when --no-restart leaves services running.
        "$BACKUP_PY" - "$DATA_DIR/ostium.db" "$BACKUP_DIR/ostium.db" <<'PY' || cp -a "$DATA_DIR/ostium.db" "$BACKUP_DIR/"
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PY
      else
        cp -a "$DATA_DIR/ostium.db" "$BACKUP_DIR/"
      fi
      copied=1
    fi
    if [[ -e "$DATA_DIR/.enc_key" ]]; then
      cp -a "$DATA_DIR/.enc_key" "$BACKUP_DIR/.enc_key"
      copied=1
    fi
    if [[ "$copied" -eq 1 ]]; then
      chmod 700 "$BACKUP_DIR" 2>/dev/null || true
      chmod 600 "$BACKUP_DIR"/* 2>/dev/null || true
      log "Backup saved: $BACKUP_DIR"
      # Retention: prune old backup directories after OSTIUM_BACKUP_RETENTION_DAYS (default 14).
      find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -mtime +"${OSTIUM_BACKUP_RETENTION_DAYS:-14}" -exec rm -rf {} + 2>/dev/null || true
    else
      rmdir "$BACKUP_DIR" 2>/dev/null || true
      log "No DB/.enc_key files found in $DATA_DIR yet; skipping backup."
    fi
  else
    log "Data directory $DATA_DIR not found; skipping backup."
  fi
else
  log "Skipping backup (--skip-backup)."
fi

# ── Pull code ────────────────────────────────────────────────────────────────
if [[ "$DO_PULL" -eq 1 ]]; then
  if [[ "$PREV_COMMIT" != "$TARGET_COMMIT" ]]; then
    if ! git merge --ff-only "$TARGET_COMMIT"; then
      fail "git merge --ff-only ${TARGET_COMMIT:0:7} failed (local branch diverged). Resolve manually."
    fi
  fi
  NEW_COMMIT="$(git rev-parse HEAD)"
  log "Now at commit ${NEW_COMMIT:0:7}: $(git --no-pager log -1 --pretty=%s)"
else
  NEW_COMMIT="$PREV_COMMIT"
fi

# ── Python webapp deps ───────────────────────────────────────────────────────
PYTHON_BIN="${OSTIUM_PYTHON_BIN:-python3}"
if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  log "Creating virtualenv with $PYTHON_BIN (Python 3.11+ recommended)..."
  "$PYTHON_BIN" -m venv "$ROOT/.venv" || fail "Failed to create .venv (install python3-venv / python3.11)"
fi
log "Installing/updating Python webapp dependencies..."
"$ROOT/.venv/bin/python" -m pip install --quiet --disable-pip-version-check -r "$ROOT/webapp/requirements.txt" \
  || fail "pip install -r webapp/requirements.txt failed"
if ! "$ROOT/.venv/bin/python" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  log "WARNING: .venv Python is older than 3.10; FastAPI may fail on 'str | None' annotations. Use Python 3.11+ or pip install eval_type_backport inside .venv."
fi

# ── Rust gateway rebuild only if needed ─────────────────────────────────────
NEED_BUILD=0
if [[ "$FORCE_REBUILD" -eq 1 ]]; then
  NEED_BUILD=1
elif [[ ! -x "$ROOT/ostium-gateway" && ! -x "$ROOT/target/release/ostium-gateway" ]]; then
  NEED_BUILD=1
elif [[ -n "$PREV_COMMIT" && -n "$NEW_COMMIT" && "$PREV_COMMIT" != "$NEW_COMMIT" ]]; then
  if git diff --name-only "$PREV_COMMIT" "$NEW_COMMIT" | grep -Eq '^(crates/|Cargo\.toml$|Cargo\.lock$|migrations/)'; then
    NEED_BUILD=1
  fi
fi

if [[ "$WEB_ONLY" -eq 1 && "$NEED_BUILD" -eq 1 ]]; then
  fail "--web-only requested but the Rust gateway binary needs a rebuild (crates/Cargo/migrations changed or binary missing). Run the full update."
fi

if [[ "$NEED_BUILD" -eq 1 ]]; then
  command -v cargo >/dev/null 2>&1 || {
    if [[ -f "$HOME/.cargo/env" ]]; then
      # shellcheck disable=SC1091
      source "$HOME/.cargo/env"
    fi
  }
  command -v cargo >/dev/null 2>&1 || fail "cargo not found; install Rust or copy a prebuilt ./ostium-gateway binary"
  log "Building Rust gateway (crates/Cargo changed or binary missing)..."
  BUILD_ARGS=(build --release -p ostium-gateway)
  if [[ -n "${OSTIUM_CARGO_JOBS:-}" ]]; then
    BUILD_ARGS+=(-j "$OSTIUM_CARGO_JOBS")
  fi
  cargo "${BUILD_ARGS[@]}" || fail "cargo build failed (missing gcc/openssl-devel? Try OSTIUM_CARGO_JOBS=1 on small EC2)"
  cp "$ROOT/target/release/ostium-gateway" "$ROOT/ostium-gateway"
  chmod +x "$ROOT/ostium-gateway"
  log "Copied gateway binary to $ROOT/ostium-gateway"
  if [[ "$CLEAN_TARGET" -eq 1 ]]; then
    rm -rf "$ROOT/target"
    log "Removed target/ build artifacts (--clean-target)"
  else
    log "Tip: run with --clean-target or rm -rf target/ after build to free disk space."
  fi
else
  log "Rust gateway unchanged; no rebuild needed."
fi

# ── Restart + verify ─────────────────────────────────────────────────────────
if [[ "$NO_RESTART" -eq 0 ]]; then
  if [[ "$WEB_ONLY" -eq 1 ]]; then
    start_web_only
  else
    start_services
  fi
  if ! wait_health "ostium-web" "$WEB_HEALTH"; then
    echo "--- last webapp log lines ---" >&2
    tail -n 30 "$DATA_DIR/logs/ostium-web.log" 2>/dev/null >&2 || true
    if [[ "${#SYSTEMD_UNITS[@]}" -gt 0 ]]; then
      for u in "${SYSTEMD_UNITS[@]}"; do $SUDO journalctl -u "$u" -n 40 --no-pager >&2 || true; done
    fi
    fail "ostium-web did not become healthy at $WEB_HEALTH"
  fi
  if [[ "$WEB_ONLY" -eq 1 ]]; then
    if wait_health "ostium-gateway (still running)" "$GW_HEALTH"; then :; else
      log "WARNING: gateway health check failed; gateway was not modified by --web-only."
    fi
  else
    if ! wait_health "ostium-gateway" "$GW_HEALTH"; then
      echo "--- last gateway log lines ---" >&2
      tail -n 30 "$DATA_DIR/logs/ostium-gateway.log" 2>/dev/null >&2 || true
      if [[ "${#SYSTEMD_UNITS[@]}" -gt 0 ]]; then
        for u in "${SYSTEMD_UNITS[@]}"; do $SUDO journalctl -u "$u" -n 40 --no-pager >&2 || true; done
      fi
      fail "ostium-gateway did not become healthy at $GW_HEALTH"
    fi
  fi
fi

stopped=0  # success: do not trigger failure restart trap
log "Update complete. Commit: ${NEW_COMMIT:0:7}"
log "Web: $WEB_HEALTH · Gateway: $GW_HEALTH"
log "Hard-refresh your browser (Ctrl+Shift+R) to load new UI assets."
if [[ -x "$ROOT/run.sh" ]]; then
  "$ROOT/run.sh" status || true
fi
