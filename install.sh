#!/usr/bin/env bash
# install.sh — Orbit cross-distro installer
# ─────────────────────────────────────────────────────────────────────────────
# Run as your NORMAL user (never with sudo — systemd user units, the venv and
# the CLI all belong to you; sudo is only used for the optional network helper):
#
#   ./install.sh                     # install / upgrade
#   ./install.sh --with-network      # + optional per-app bandwidth limiting (asks for sudo once)
#   ./install.sh --system-deps       # install missing distro packages without asking (still needs sudo)
#   ./install.sh --uninstall         # remove services, CLI, helper (keeps your data)
#
# Works on Fedora/RHEL (dnf), Debian/Ubuntu/Mint (apt), Arch/Manjaro (pacman),
# openSUSE (zypper), Void (xbps), Alpine (apk).  Without systemd (OpenRC, runit)
# it installs everything except the services and tells you how to start Orbit.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'
ok()   { echo -e "  ${GREEN}✓${RESET}  $*"; }
warn() { echo -e "  ${YELLOW}⚠${RESET}  $*"; }
err()  { echo -e "  ${RED}✗${RESET}  $*" >&2; exit 1; }
info() { echo -e "  ${CYAN}→${RESET}  $*"; }
step() { echo -e "\n${BOLD}[$1]${RESET} $2"; }

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$PROJECT_ROOT/.venv"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
AUTOSTART_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
BIN_DIR="$HOME/.local/bin"
HELPER_DST="/usr/local/libexec/orbit/orbit-net-helper"
SUDOERS_FILE="/etc/sudoers.d/orbit-net"

WITH_NETWORK=0; SYSTEM_DEPS=0; UNINSTALL=0
for arg in "$@"; do
    case "$arg" in
        --with-network) WITH_NETWORK=1 ;;
        --system-deps)  SYSTEM_DEPS=1 ;;
        --uninstall)    UNINSTALL=1 ;;
        -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
        *) err "Unknown option: $arg" ;;
    esac
done

if [[ $EUID -eq 0 ]]; then
    err "Do not run install.sh as root/sudo. Orbit is installed per user (systemd --user units, ~/.local/bin).
     Run it as your normal login user:   ./install.sh
     It asks for your sudo password itself, once, only if system packages are missing.
     (On a root-only system such as an old Kali live image, create a normal user first: adduser <name>.)"
fi

HAS_SYSTEMD=0
if command -v systemctl &>/dev/null && systemctl --user show-environment &>/dev/null; then
    HAS_SYSTEMD=1
fi

PKG_MANAGER=""
for pm in dnf apt-get pacman zypper xbps-install apk; do
    if command -v "$pm" &>/dev/null; then PKG_MANAGER="$pm"; break; fi
done

# ── Uninstall ────────────────────────────────────────────────────────────────
if [[ $UNINSTALL -eq 1 ]]; then
    step "1" "Removing Orbit services and commands"
    if [[ $HAS_SYSTEMD -eq 1 ]]; then
        for u in orbit-tray.service orbit.service powerlayer-tray.service powerlayer.service; do
            systemctl --user disable --now "$u" &>/dev/null || true
            rm -f "$UNIT_DIR/$u"
        done
        systemctl --user daemon-reload
    fi
    # (--cleanup falls back to the old powerlayer.db if orbit.db does not exist yet)
    "$VENV/bin/python" "$PROJECT_ROOT/tools/orbit_daemon.py" --cleanup \
        --db "$PROJECT_ROOT/data/runtime/orbit.db" 2>/dev/null || true
    rm -f "$AUTOSTART_DIR/orbit-tray.desktop" "$BIN_DIR/orbit"
    rm -f "${XDG_DATA_HOME:-$HOME/.local/share}"/icons/hicolor/*/apps/orbit*.{png,svg}
    if [[ -e "$HELPER_DST" || -e "$SUDOERS_FILE" || -e /etc/sudoers.d/powerlayer ]]; then
        info "Removing network helper + sudoers rules (sudo)…"
        sudo rm -f "$HELPER_DST" "$SUDOERS_FILE" /etc/sudoers.d/powerlayer
    fi
    ok "Orbit removed. Your data is still in $PROJECT_ROOT/data/runtime (delete it to erase history)."
    exit 0
fi

echo -e "\n${BOLD}${CYAN}  Orbit — Installer${RESET}   (${PROJECT_ROOT})\n"

# ─────────────────────────────────────────────────────────────────────────────
step "1" "Packages, Python environment and model"
# shellcheck source=scripts/bootstrap.sh
source "$PROJECT_ROOT/scripts/bootstrap.sh"
bs_args=(--force)
[[ $SYSTEM_DEPS -eq 1 ]] && bs_args+=(--yes)
orbit_bootstrap "${bs_args[@]}" || err "Setup failed — fix the problem above and re-run ./install.sh"
PYTHON="$ORBIT_PYTHON"

# ─────────────────────────────────────────────────────────────────────────────
step "2" "System capabilities"
if [[ -f /sys/fs/cgroup/cgroup.controllers ]]; then ok "cgroups v2"; else
    warn "cgroups v2 not detected — CPU throttling unavailable (enable systemd.unified_cgroup_hierarchy=1)."; fi
if [[ $HAS_SYSTEMD -eq 1 ]]; then ok "systemd user manager"; else
    warn "No systemd user manager (OpenRC/runit/s6?). Services won't be installed;"
    warn "throttling then needs root (raw cgroup backend)."; fi
case "${XDG_SESSION_TYPE:-}:${XDG_CURRENT_DESKTOP:-}" in
    *Hyprland*) command -v hyprctl &>/dev/null && ok "Foreground detection: hyprctl" ;;
    *sway*)     command -v swaymsg &>/dev/null && ok "Foreground detection: swaymsg" ;;
    *niri*)     ok "Foreground detection: niri msg" ;;
    *KDE*)      command -v kdotool &>/dev/null && ok "Foreground detection: kdotool" \
                  || warn "Install 'kdotool' for foreground detection on KDE Plasma (Orbit won't throttle without it)." ;;
    *GNOME*|*ubuntu*) warn "GNOME: install the 'Window Calls' extension for foreground detection on Wayland" ;;
    x11:*)      command -v xdotool &>/dev/null || command -v xprop &>/dev/null && ok "Foreground detection: xdotool/xprop" \
                  || warn "Install 'xdotool' or 'xprop' (x11-utils) for foreground detection." ;;
esac

# ─────────────────────────────────────────────────────────────────────────────
step "3" "CLI command"
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/orbit" <<EOF
#!/bin/sh
exec "$PYTHON" "$PROJECT_ROOT/cli/__init__.py" --db "$PROJECT_ROOT/data/runtime/orbit.db" "\$@"
EOF
chmod +x "$BIN_DIR/orbit"
ok "Installed $BIN_DIR/orbit"
case ":$PATH:" in *":$BIN_DIR:"*) ;; *) warn "$BIN_DIR is not on your PATH — add it to use 'orbit'." ;; esac

# ─────────────────────────────────────────────────────────────────────────────
step "4" "Icons"
ICON_DST="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor"
( cd "$PROJECT_ROOT/assets/icons/hicolor" && find . -path '*/apps/orbit*' -type f | while read -r f; do
      install -D -m 0644 "$f" "$ICON_DST/$f"; done )
command -v gtk-update-icon-cache &>/dev/null && [[ -f "$ICON_DST/icon-theme.cache" ]] \
    && gtk-update-icon-cache -qtf "$ICON_DST" || true
ok "Orbit icons installed to $ICON_DST"

# ─────────────────────────────────────────────────────────────────────────────
step "5" "Services"
if [[ $HAS_SYSTEMD -eq 1 ]]; then
    mkdir -p "$UNIT_DIR" "$AUTOSTART_DIR"
    # Migrate the old PowerLayer unit names (they ran a second, competing daemon).
    for old in powerlayer.service powerlayer-tray.service; do
        if [[ -e "$UNIT_DIR/$old" ]]; then
            systemctl --user disable --now "$old" &>/dev/null || true
            rm -f "$UNIT_DIR/$old"; info "Removed legacy $old"
        fi
    done
    for u in orbit.service orbit-tray.service; do
        sed -e "s|@@PYTHON@@|${PYTHON}|g" -e "s|@@PROJECT_ROOT@@|${PROJECT_ROOT}|g" \
            "$PROJECT_ROOT/scripts/$u" > "$UNIT_DIR/$u"
    done
    cp "$PROJECT_ROOT/scripts/orbit-tray.desktop" "$AUTOSTART_DIR/orbit-tray.desktop"
    systemctl --user daemon-reload
    systemctl --user enable orbit.service
    # restart (not just --now): an already running daemon from an older install
    # (e.g. tools/powerlayer_daemon.py) must pick up the new unit. On its first
    # start the daemon copies data/runtime/powerlayer.db to orbit.db (the old
    # file is kept as powerlayer.db.migrated).
    systemctl --user restart orbit.service
    systemctl --user enable orbit-tray.service &>/dev/null || true
    ok "orbit.service enabled and running"
    if [[ -n "${WAYLAND_DISPLAY:-}${DISPLAY:-}" ]]; then
        systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XDG_CURRENT_DESKTOP XDG_SESSION_TYPE \
            HYPRLAND_INSTANCE_SIGNATURE SWAYSOCK NIRI_SOCKET XAUTHORITY 2>/dev/null || true
        systemctl --user restart orbit-tray.service && ok "Tray started"
    fi
    case "${XDG_CURRENT_DESKTOP:-}" in
        *Hyprland*|*sway*|*niri*|*river*|*wlroots*)
            info "Your compositor may not run XDG autostart entries. To start the tray at login add:"
            info "  Hyprland: exec-once = sh -c 'systemctl --user import-environment WAYLAND_DISPLAY HYPRLAND_INSTANCE_SIGNATURE; systemctl --user start orbit-tray'"
            info "  sway:     exec sh -c 'systemctl --user import-environment WAYLAND_DISPLAY SWAYSOCK; systemctl --user start orbit-tray'" ;;
    esac
else
    info "Start manually:  $PYTHON $PROJECT_ROOT/tools/orbit_daemon.py --db $PROJECT_ROOT/data/runtime/orbit.db"
fi

# ─────────────────────────────────────────────────────────────────────────────
step "6" "Network limiting (optional)"
if [[ -e /etc/sudoers.d/powerlayer || $WITH_NETWORK -eq 1 ]]; then
    info "The next step changes files under /etc and /usr/local — administrator rights are needed."
    bs_get_privileges || err "Cannot get administrator rights (sudo). Re-run without --with-network, or ask an admin."
fi
if [[ -e /etc/sudoers.d/powerlayer ]]; then
    info "Removing the old wildcard 'NOPASSWD: tc *' sudoers rule (security fix)…"
    sudo rm -f /etc/sudoers.d/powerlayer && ok "Removed /etc/sudoers.d/powerlayer"
fi
if [[ $WITH_NETWORK -eq 1 ]]; then
    if ! command -v tc &>/dev/null || ! command -v nft &>/dev/null; then
        bs_detect_distro
        case "$BS_FAMILY" in
            debian|fedora|suse|void|alpine) net_pkgs="iproute2 nftables" ;;
            arch) net_pkgs="iproute2 nftables" ;;
            *) net_pkgs="" ;;
        esac
        [[ "$BS_FAMILY" == fedora ]] && net_pkgs="iproute-tc nftables"
        [[ -n "$net_pkgs" ]] && sudo $(bs_install_cmd $net_pkgs) || true
        command -v tc &>/dev/null && command -v nft &>/dev/null \
            || err "Network limiting needs 'tc' (iproute2) and 'nft' (nftables)."
    fi
    sudo install -D -o root -g root -m 0755 "$PROJECT_ROOT/scripts/orbit-net-helper" "$HELPER_DST"
    tmp="$(mktemp)"
    echo "$(id -un) ALL=(root) NOPASSWD: $HELPER_DST" > "$tmp"
    sudo visudo -cf "$tmp" >/dev/null || { rm -f "$tmp"; err "sudoers validation failed"; }
    sudo install -o root -g root -m 0440 "$tmp" "$SUDOERS_FILE"; rm -f "$tmp"
    ok "Helper installed ($HELPER_DST); sudo allowed for that file only."
    info "Enable it in config.yaml:  enforcer: { network: { enabled: true } }"
else
    info "Skipped (re-run with --with-network to enable per-app bandwidth limiting)."
fi

echo -e "\n${BOLD}${GREEN}  Orbit installed.${RESET}"
echo "    orbit status | orbit report | orbit explain <app> | orbit mode [shadow|live|pause|resume]"
echo "    journalctl --user -u orbit -f      ./install.sh --uninstall"
