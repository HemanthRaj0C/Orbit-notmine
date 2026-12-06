#!/usr/bin/env bash
# run_local.sh
# ─────────────────────────────────────────────────────────────────────────────
# Orbit — Local Development & Demo Runner
#
# Allows running the entire Orbit pipeline (Daemon, Tray, CLI) in local
# user space without installing systemd services, modifying sudoers, or copying
# global commands.
#
# Usage:
#   ./run_local.sh start      # Starts daemon & tray in background
#   ./run_local.sh stop       # Stops background daemon & tray
#   ./run_local.sh restart    # Restarts background processes
#   ./run_local.sh status     # CLI: live status dashboard
#   ./run_local.sh report     # CLI: battery savings report
#   ./run_local.sh explain <app> # CLI: explain decisions for app
#   ./run_local.sh context    # CLI: signals Orbit observes + capabilities
#   ./run_local.sh override <app> [options] # CLI: set app corrections
#   ./run_local.sh seed       # Mentor: seed sandbox.db with mock data
#   ./run_local.sh e2e        # Developer: run quick pipeline check
#   ./run_local.sh demo       # Mentor: live terminal dashboard
# ─────────────────────────────────────────────────────────────────────────────

set -euo pipefail

# ── Colors ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'

ok()   { echo -e "  ${GREEN}✓${RESET}  $*"; }
warn() { echo -e "  ${YELLOW}⚠${RESET}  $*"; }
err()  { echo -e "  ${RED}✗${RESET}  $*"; exit 1; }
info() { echo -e "  ${CYAN}→${RESET}  $*"; }

# ── Project root ─────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$SCRIPT_DIR"
PID_DIR="$PROJECT_ROOT/data/runtime"
DAEMON_PID="$PID_DIR/daemon.pid"
TRAY_PID="$PID_DIR/tray.pid"

mkdir -p "$PID_DIR"

# ── Python environment (auto-setup on first run, then instant) ────────────────
# scripts/bootstrap.sh checks for missing distro packages (tray, notifications,
# icons, …), asks ONCE before using sudo, creates .venv and installs the Python
# packages. The result is remembered in data/runtime/.setup-state, so later
# runs skip the checks unless requirements.txt or bootstrap.sh change.
# shellcheck source=scripts/bootstrap.sh
source "$PROJECT_ROOT/scripts/bootstrap.sh"
# shellcheck source=scripts/orbit-procs.sh
source "$PROJECT_ROOT/scripts/orbit-procs.sh"
PYTHON=""
ensure_env() {
    [[ -n "$PYTHON" ]] && return 0
    orbit_bootstrap "$@" || err "Setup failed (see above). Fix it and re-run:  ./run_local.sh setup"
    PYTHON="$ORBIT_PYTHON"
}

# ── Ensure Model Exists ───────────────────────────────────────────────────────
ensure_model() {
    ensure_env
    MODEL_ARTIFACT="$PROJECT_ROOT/model/artifacts/base_model.joblib"
    if [[ ! -f "$MODEL_ARTIFACT" ]]; then
        info "Model not found. Training base model first..."
        "$PYTHON" "$PROJECT_ROOT/scripts/train_base_model.py"
        ok "Model trained successfully."
    fi
}

# ── Start local services ──────────────────────────────────────────────────────
pid_alive() { [[ -f "$1" ]] && kill -0 "$(cat "$1")" 2>/dev/null; }

systemd_daemon_active() {
    command -v systemctl &>/dev/null && systemctl --user is-active --quiet orbit.service 2>/dev/null
}

start_daemon() {
    ensure_model
    if systemd_daemon_active; then
        warn "orbit.service (systemd) is already running — not starting a second daemon."
        return 0
    fi
    if pid_alive "$DAEMON_PID" && orbit_pid_is_daemon "$(cat "$DAEMON_PID")"; then
        warn "Orbit Daemon is already running (PID: $(cat "$DAEMON_PID"))."
        return 0
    fi
    rm -f "$DAEMON_PID"
    info "Starting Orbit Daemon in background (real data → sandbox.db)..."
    # --live = default to enforcement; the tray / `orbit mode` toggle overrides it.
    "$PYTHON" "$PROJECT_ROOT/tools/orbit_daemon.py" --live --db "$PROJECT_ROOT/data/runtime/sandbox.db" \
        >> "$PID_DIR/daemon.stderr.log" 2>&1 &
    local pid=$!
    sleep 1.5
    if kill -0 "$pid" 2>/dev/null; then
        echo "$pid" > "$DAEMON_PID"
        ok "Daemon started (PID: $pid). Log: data/runtime/ (see logging.log_file in config.yaml)"
    else
        err "Daemon exited immediately — see $PID_DIR/daemon.stderr.log"
    fi
}

start_tray() {
    if pid_alive "$TRAY_PID"; then
        warn "Orbit Tray is already running (PID: $(cat "$TRAY_PID"))."
        return 0
    fi
    rm -f "$TRAY_PID"
    if [[ -z "${DISPLAY:-}" && -z "${WAYLAND_DISPLAY:-}" ]]; then
        warn "No graphical session detected — skipping the tray (daemon still runs)."
        return 0
    fi
    if ! "$PYTHON" -c 'import gi; gi.require_version("Gtk","3.0")' &>/dev/null; then
        warn "Tray needs PyGObject/GTK3, which is not installed — run './run_local.sh setup'."
        return 0
    fi
    info "Starting Orbit Tray in background (reads sandbox.db)..."
    "$PYTHON" "$PROJECT_ROOT/cli/tray.py" --db "$PROJECT_ROOT/data/runtime/sandbox.db" \
        >> "$PID_DIR/tray.log" 2>&1 &
    local pid=$!
    sleep 1.5
    if kill -0 "$pid" 2>/dev/null; then
        echo "$pid" > "$TRAY_PID"
        ok "Tray started (PID: $pid)."
    else
        warn "Tray exited immediately — last lines of $PID_DIR/tray.log:"
        tail -n 5 "$PID_DIR/tray.log" | sed 's/^/        /'
    fi
}

start_local() { ensure_env; start_daemon; start_tray; }

# Stop a process politely, wait for it, then force. Returns 1 if it had to be killed.
stop_pidfile() {
    local file=$1 name=$2
    if ! pid_alive "$file"; then
        rm -f "$file"; info "$name was not running."; return 0
    fi
    local pid; pid=$(cat "$file")
    info "Stopping $name (PID: $pid)..."
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    if kill -0 "$pid" 2>/dev/null; then
        warn "$name did not exit in 10s — killing it."
        kill -KILL "$pid" 2>/dev/null || true
        rm -f "$file"; return 1
    fi
    rm -f "$file"; ok "$name stopped."
}

cleanup_restrictions() {
    ensure_env --quiet
    "$PYTHON" "$PROJECT_ROOT/tools/orbit_daemon.py" --cleanup --db "$PROJECT_ROOT/data/runtime/sandbox.db"
}

stop_daemon() {
    # Only signal the PID if it really is an Orbit daemon — under either entry
    # point name (orbit_daemon.py, or powerlayer_daemon.py from before the
    # rename) — never a process that reused a stale PID.
    if pid_alive "$DAEMON_PID" && ! orbit_pid_is_daemon "$(cat "$DAEMON_PID")"; then
        warn "PID $(cat "$DAEMON_PID") in $DAEMON_PID is not an Orbit daemon (stale PID file) — not touching it."
        rm -f "$DAEMON_PID"
        return 0
    fi
    if ! stop_pidfile "$DAEMON_PID" "Orbit Daemon"; then
        cleanup_restrictions   # it was SIGKILLed: undo anything it left throttled
    fi
}

stop_local() {
    stop_pidfile "$TRAY_PID" "Orbit Tray" || true
    stop_daemon
}

# ── Usage / Help ──────────────────────────────────────────────────────────────
usage() {
    echo -e "${BOLD}${CYAN}Orbit — Local Developer & Demo Runner${RESET}"
    echo -e "Usage: ./run_local.sh ${BOLD}COMMAND${RESET} [args]"
    echo ""
    echo -e "  ${BOLD}Core Commands:${RESET}"
    echo -e "    setup                 Check/install everything Orbit needs (asks before sudo)"
    echo -e "    start                 Start real local background daemon & tray (sandbox.db)"
    echo -e "    start --demo          Launch simulated visual dashboard (auto-seeds, demo.db)"
    echo -e "    stop                  Stop background daemon & tray"
    echo -e "    restart               Restart background services"
    echo -e "    restart-daemon        Restart only the daemon (used by the tray)"
    echo -e "    cleanup               Undo any throttling left behind by a crashed daemon"
    echo -e "    benchmark             Run A/B battery saving benchmark test"
    echo -e "    test [pytest args]    Run the pytest suite (e.g. test -k policy)"
    echo -e "    e2e                   Run the quick 6-step model pipeline check"
    echo ""
    echo -e "  ${BOLD}CLI Commands (sandbox.db / local test):${RESET}"
    echo -e "    status                CLI: show live test database status"
    echo -e "    report                CLI: generate battery report"
    echo -e "    explain <app>         CLI: explain decisions for an app"
    echo -e "    history [app]         CLI: restriction history (apply → release, reason)"
    echo -e "    context               CLI: signals Orbit observes now + platform capabilities"
    echo -e "    override <app> [opt]  CLI: set overrides for an app"
    echo ""
    echo -e "  ${BOLD}Seeded Demo CLI Commands (demo.db / simulated data):${RESET}"
    echo -e "    seed                  Manually seed/refresh the demo database"
    echo -e "    demo-status           CLI: show status dashboard for seeded data"
    echo -e "    demo-report           CLI: show battery report for seeded data"
    echo -e "    demo-explain <app>    CLI: explain mock decisions for seeded app"
    echo ""
}

# ── Execute Commands ──────────────────────────────────────────────────────────
COMMAND="${1:-}"

# Every command except help/setup/stop needs the Python environment.
case "$COMMAND" in
    ""|-h|--help|help|setup|stop) ;;
    *) ensure_env ;;
esac

case "$COMMAND" in
    setup)
        orbit_bootstrap --force "${@:2}" || exit 1
        ;;
    start)
        if [[ "${2:-}" == "--demo" ]]; then
            info "Auto-seeding demo database first..."
            "$PYTHON" "$PROJECT_ROOT/tools/seed_demo_db.py" --db "$PROJECT_ROOT/data/runtime/demo.db" > /dev/null
            ok "Demo database seeded."
            info "Launching terminal dashboard in simulation mode (Ctrl+C to stop)..."
            "$PYTHON" "$PROJECT_ROOT/tools/demo_live.py" --sim --fast
        else
            start_local
        fi
        ;;
    stop)
        stop_local
        ;;
    restart)
        stop_local
        start_local
        ;;
    restart-daemon)
        stop_daemon
        start_daemon
        ;;
    cleanup)
        cleanup_restrictions
        ;;
    benchmark|eval)
        ensure_model
        "$PYTHON" "$PROJECT_ROOT/evaluation/benchmark.py" "${@:2}"
        ;;
    test)
        if ! "$PYTHON" -c "import pytest" 2>/dev/null; then
            info "pytest not found in the venv — installing dev requirements (requirements-dev.txt)..."
            "$PYTHON" -m pip install -q --disable-pip-version-check -r "$PROJECT_ROOT/requirements-dev.txt" \
                || err "Could not install requirements-dev.txt into the venv."
        fi
        info "Running Orbit test suite (pytest)..."
        rc=0
        (cd "$PROJECT_ROOT" && "$PYTHON" -m pytest "${@:2}") || rc=$?
        case $rc in
            0) ok "All tests passed successfully!" ;;
            5) warn "No tests matched the given selection." ;;
            *) err "Test suite failed (see pytest output above)." ;;
        esac
        ;;
    status)
        "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/sandbox.db" status "${@:2}"
        ;;
    report)
        "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/sandbox.db" report "${@:2}"
        ;;
    history)
        "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/sandbox.db" history "${@:2}"
        ;;
    context)
        "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/sandbox.db" context "${@:2}"
        ;;
    explain)
        if [[ -z "${2:-}" ]]; then
            err "Usage: ./run_local.sh explain APP_NAME"
        fi
        "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/sandbox.db" explain "$2" "${@:3}"
        ;;
    override)
        if [[ -z "${2:-}" ]]; then
            err "Usage: ./run_local.sh override APP_NAME [options]"
        fi
        "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/sandbox.db" override "$2" "${@:3}"
        ;;
    seed)
        info "Seeding demo database (data/runtime/demo.db)..."
        "$PYTHON" "$PROJECT_ROOT/tools/seed_demo_db.py" --db "$PROJECT_ROOT/data/runtime/demo.db"
        ;;
    e2e)
        ensure_model
        "$PYTHON" "$PROJECT_ROOT/tools/e2e_flow_test.py" --db "$PROJECT_ROOT/data/runtime/sandbox.db" "${@:2}"
        ;;
    demo)
        info "Auto-seeding demo database first..."
        "$PYTHON" "$PROJECT_ROOT/tools/seed_demo_db.py" --db "$PROJECT_ROOT/data/runtime/demo.db" > /dev/null
        ok "Demo database seeded."
        info "Launching terminal dashboard in simulation mode (Ctrl+C to stop)..."
        "$PYTHON" "$PROJECT_ROOT/tools/demo_live.py" --sim --fast
        ;;
    demo-status)
        "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/demo.db" status "${@:2}"
        ;;
    demo-report)
        "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/demo.db" report "${@:2}"
        ;;
    demo-explain)
        if [[ -z "${2:-}" ]]; then
            err "Usage: ./run_local.sh demo-explain APP_NAME"
        fi
        "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/demo.db" explain "$2" "${@:3}"
        ;;
    *)
        usage
        ;;
esac
