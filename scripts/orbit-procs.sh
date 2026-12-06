# shellcheck shell=bash
# scripts/orbit-procs.sh — process matching shared by run_local.sh (sourced).
#
# The daemon entry point was renamed tools/powerlayer_daemon.py →
# tools/orbit_daemon.py. A daemon started before an upgrade still runs under
# the OLD name, so stop/restart/status must recognise BOTH (same rule as
# core/paths.py is_daemon_cmdline): a python interpreter whose script
# argument is one of the two entry points. An editor that merely has the file
# open (`vim tools/orbit_daemon.py`) is not a daemon.

ORBIT_DAEMON_SCRIPTS=(orbit_daemon.py powerlayer_daemon.py)

# orbit_args_are_daemon ARGV... → 0 if this argv runs an Orbit daemon
orbit_args_are_daemon() {
    local exe="${1##*/}" arg s
    [[ "$exe" == python* ]] || return 1
    shift
    for arg in "$@"; do
        [[ "$arg" == -* ]] && continue          # interpreter options (-u, -B, …)
        for s in "${ORBIT_DAEMON_SCRIPTS[@]}"; do
            [[ "${arg##*/}" == "$s" ]] && return 0
        done
        return 1                                 # first non-option arg is another script
    done
    return 1
}

# orbit_pid_is_daemon PID → 0 if PID is alive and runs an Orbit daemon (either name).
orbit_pid_is_daemon() {
    local pid=$1 args=()
    [[ "$pid" =~ ^[0-9]+$ && -r "/proc/$pid/cmdline" ]] || return 1
    mapfile -d '' -t args < "/proc/$pid/cmdline" 2>/dev/null || return 1
    [[ ${#args[@]} -gt 0 ]] || return 1
    orbit_args_are_daemon "${args[@]}"
}
