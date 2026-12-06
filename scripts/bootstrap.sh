#!/usr/bin/env bash
# scripts/bootstrap.sh — one-time (and self-healing) dependency setup for Orbit
# ─────────────────────────────────────────────────────────────────────────────
# Sourced by run_local.sh and install.sh; can also be run directly:
#
#   scripts/bootstrap.sh            # check, ask once, install what is missing
#   scripts/bootstrap.sh --check    # only report (exit 1 if something required is missing)
#   scripts/bootstrap.sh --yes      # don't ask (still needs sudo rights)
#   scripts/bootstrap.sh --force    # re-check everything even if setup was done
#
# What it does
#   1. Detects the distro (/etc/os-release ID + ID_LIKE) and its package manager.
#   2. Checks what is missing: Python ≥3.9 + venv, PyGObject/GTK3, an
#      AppIndicator (Ayatana) typelib, libnotify, an icon theme,
#      pactl, and X11 window tools on X11 sessions.
#   3. If system packages are missing it shows the exact command, asks ONCE,
#      validates sudo rights (`sudo -v`, one password prompt) and installs.
#      Declining is remembered (no nagging); `./run_local.sh setup` asks again.
#   4. Creates .venv (--system-site-packages so the distro's PyGObject works),
#      pip-installs requirements.txt, and retrains the model if it can't be
#      loaded with the installed scikit-learn.
#   5. Writes data/runtime/.setup-state so the next start skips all of this
#      unless requirements.txt or this script changed.
# ─────────────────────────────────────────────────────────────────────────────

# Guard against double sourcing.
[[ -n "${_ORBIT_BOOTSTRAP_LOADED:-}" ]] && return 0 2>/dev/null
_ORBIT_BOOTSTRAP_LOADED=1

_BS_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
_BS_VENV="$_BS_ROOT/.venv"
_BS_STATE="$_BS_ROOT/data/runtime/.setup-state"
_BS_VERSION=3

if ! declare -F ok >/dev/null; then
    _G='\033[0;32m'; _Y='\033[1;33m'; _C='\033[0;36m'; _R='\033[0;31m'; _B='\033[1m'; _N='\033[0m'
    ok()   { echo -e "  ${_G}✓${_N}  $*"; }
    warn() { echo -e "  ${_Y}⚠${_N}  $*"; }
    info() { echo -e "  ${_C}→${_N}  $*"; }
fi
_bs_fail() { echo -e "  \033[0;31m✗\033[0m  $*" >&2; }

# ── Distro / package manager ─────────────────────────────────────────────────
bs_detect_distro() {
    BS_ID="unknown"; BS_LIKE=""; BS_NAME="Linux"
    # ORBIT_OS_RELEASE lets the tests point at a fake os-release file.
    local osr="${ORBIT_OS_RELEASE:-/etc/os-release}"
    if [[ -r "$osr" ]]; then
        # shellcheck disable=SC1090,SC1091
        BS_ID="$(. "$osr"; echo "${ID:-unknown}")"
        BS_LIKE="$(. "$osr"; echo "${ID_LIKE:-}")"
        BS_NAME="$(. "$osr"; echo "${PRETTY_NAME:-${ID:-Linux}}")"
    fi
    BS_FAMILY=""
    for id in $BS_ID $BS_LIKE; do
        case "$id" in
            debian|ubuntu|kali|linuxmint|pop|elementary|zorin|raspbian|parrot|deepin|mx) BS_FAMILY=debian ;;
            fedora|rhel|centos|rocky|almalinux|nobara|ultramarine|amzn|ol)             BS_FAMILY=fedora ;;
            arch|manjaro|endeavouros|garuda|artix|cachyos|arcolinux)                    BS_FAMILY=arch ;;
            opensuse*|suse|sles|sled)                                                   BS_FAMILY=suse ;;
            void)    BS_FAMILY=void ;;
            alpine)  BS_FAMILY=alpine ;;
            solus)   BS_FAMILY=solus ;;
            gentoo)  BS_FAMILY=gentoo ;;
            nixos)   BS_FAMILY=nixos ;;
        esac
        [[ -n "$BS_FAMILY" ]] && break
    done
    # Fall back to whichever package manager exists.
    if [[ -z "$BS_FAMILY" ]]; then
        for pm in apt-get:debian dnf:fedora pacman:arch zypper:suse xbps-install:void apk:alpine eopkg:solus emerge:gentoo; do
            command -v "${pm%%:*}" &>/dev/null && { BS_FAMILY="${pm##*:}"; break; }
        done
    fi
}

# Package for a logical dependency on this distro family ("" = not packaged).
bs_pkg() {
    local dep=$1
    case "$BS_FAMILY:$dep" in
        debian:python)    echo "python3" ;;
        debian:venv)      echo "python3-venv python3-pip" ;;
        debian:gi)        echo "python3-gi python3-gi-cairo gir1.2-gtk-3.0" ;;
        debian:indicator) echo "gir1.2-ayatanaappindicator3-0.1" ;;
        debian:notify)    echo "gir1.2-notify-0.7 libnotify-bin" ;;
        debian:icons)     echo "adwaita-icon-theme hicolor-icon-theme" ;;
        debian:pactl)     echo "pulseaudio-utils" ;;
        debian:x11)       echo "x11-utils xdotool xprintidle" ;;
        debian:gnome-ext) echo "gnome-shell-extension-appindicator" ;;

        fedora:python)    echo "python3" ;;
        fedora:venv)      echo "python3-pip" ;;
        fedora:gi)        echo "python3-gobject gtk3" ;;
        fedora:indicator) echo "libayatana-appindicator-gtk3" ;;
        fedora:notify)    echo "libnotify" ;;
        fedora:icons)     echo "adwaita-icon-theme hicolor-icon-theme" ;;
        fedora:pactl)     echo "pulseaudio-utils" ;;
        fedora:x11)       echo "xprop xdotool" ;;
        fedora:gnome-ext) echo "gnome-shell-extension-appindicator" ;;

        arch:python)      echo "python" ;;
        arch:venv)        echo "python-pip" ;;
        arch:gi)          echo "python-gobject gtk3" ;;
        arch:indicator)   echo "libayatana-appindicator" ;;
        arch:notify)      echo "libnotify" ;;
        arch:icons)       echo "adwaita-icon-theme hicolor-icon-theme" ;;
        arch:pactl)       echo "libpulse" ;;
        arch:x11)         echo "xorg-xprop xdotool xprintidle" ;;
        arch:gnome-ext)   echo "gnome-shell-extension-appindicator" ;;

        suse:python)      echo "python3" ;;
        suse:venv)        echo "python3-pip" ;;
        suse:gi)          echo "python3-gobject python3-gobject-Gdk typelib-1_0-Gtk-3_0" ;;
        suse:indicator)   echo "typelib-1_0-AyatanaAppIndicator3-0_1" ;;
        suse:notify)      echo "typelib-1_0-Notify-0_7 libnotify-tools" ;;
        suse:icons)       echo "adwaita-icon-theme hicolor-icon-theme" ;;
        suse:pactl)       echo "pulseaudio-utils" ;;
        suse:x11)         echo "xprop xdotool" ;;
        suse:gnome-ext)   echo "gnome-shell-extension-appindicator" ;;

        void:python)      echo "python3" ;;
        void:venv)        echo "python3-pip" ;;
        void:gi)          echo "python3-gobject gtk+3" ;;
        void:indicator)   echo "libayatana-appindicator" ;;
        void:notify)      echo "libnotify" ;;
        void:icons)       echo "adwaita-icon-theme hicolor-icon-theme" ;;
        void:pactl)       echo "pulseaudio-utils" ;;
        void:x11)         echo "xprop xdotool" ;;

        alpine:python)    echo "python3" ;;
        alpine:venv)      echo "py3-pip" ;;
        alpine:gi)        echo "py3-gobject3 gtk+3.0" ;;
        alpine:indicator) echo "libayatana-appindicator" ;;
        alpine:notify)    echo "libnotify" ;;
        alpine:icons)     echo "adwaita-icon-theme hicolor-icon-theme" ;;
        alpine:pactl)     echo "pulseaudio-utils" ;;
        alpine:x11)       echo "xprop xdotool" ;;

        solus:gi)         echo "python-gobject libgtk-3" ;;
        solus:indicator)  echo "libayatana-appindicator" ;;
        solus:notify)     echo "libnotify" ;;
        *) echo "" ;;
    esac
}

bs_install_cmd() {   # prints the install command for the given packages
    case "$BS_FAMILY" in
        debian) echo "apt-get install -y --no-install-recommends $*" ;;
        fedora) echo "dnf install -y $*" ;;
        arch)   echo "pacman -S --needed --noconfirm $*" ;;
        suse)   echo "zypper --non-interactive install --no-recommends $*" ;;
        void)   echo "xbps-install -Sy $*" ;;
        alpine) echo "apk add $*" ;;
        solus)  echo "eopkg install -y $*" ;;
        *)      echo "" ;;
    esac
}

bs_refresh_cmd() {   # package index refresh needed before installing
    case "$BS_FAMILY" in
        debian) echo "apt-get update" ;;
        arch)   echo "pacman -Sy" ;;
        *)      echo "" ;;
    esac
}

# ── Checks ───────────────────────────────────────────────────────────────────
bs_pick_python() {
    # Prefer the distro's python (it is the one that sees the distro's PyGObject).
    BS_PYTHON=""
    for c in /usr/bin/python3 python3 python3.14 python3.13 python3.12 python3.11 python3.10 python3.9; do
        if command -v "$c" &>/dev/null && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
            BS_PYTHON="$(command -v "$c")"; return 0
        fi
    done
    return 1
}

_bs_py_ok() { [[ -n "$BS_PYTHON" ]] && "$BS_PYTHON" -c "$1" &>/dev/null; }

bs_has_display() { [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; }

# Fills BS_MISSING_DEPS (logical names) and BS_REQUIRED_MISSING (1 if core deps missing).
bs_check() {
    BS_MISSING_DEPS=(); BS_REQUIRED_MISSING=0; BS_NOTES=()
    if ! bs_pick_python; then
        BS_MISSING_DEPS+=(python); BS_REQUIRED_MISSING=1
        return
    fi
    if ! _bs_py_ok 'import venv, ensurepip'; then
        BS_MISSING_DEPS+=(venv); BS_REQUIRED_MISSING=1
    fi
    # Tray / notifications (optional — Orbit runs headless without them).
    if ! _bs_py_ok 'import gi; gi.require_version("Gtk","3.0"); from gi.repository import Gtk'; then
        BS_MISSING_DEPS+=(gi)
    fi
    if ! _bs_py_ok '
import gi
for ns in ("AyatanaAppIndicator3", "AppIndicator3"):
    try:
        gi.require_version(ns, "0.1"); break
    except Exception: pass
else:
    raise SystemExit(1)'; then
        BS_MISSING_DEPS+=(indicator)
    fi
    if ! _bs_py_ok 'import gi; gi.require_version("Notify","0.7")' || ! command -v notify-send &>/dev/null; then
        BS_MISSING_DEPS+=(notify)
    fi
    local icon_dirs=(/usr/share/icons/Adwaita /usr/share/icons/hicolor/index.theme)
    [[ -e ${icon_dirs[0]} && -e ${icon_dirs[1]} ]] || BS_MISSING_DEPS+=(icons)
    command -v pactl &>/dev/null || command -v pw-dump &>/dev/null || BS_MISSING_DEPS+=(pactl)
    if [[ "${XDG_SESSION_TYPE:-}" == x11 ]] && ! command -v xprop &>/dev/null && ! command -v xdotool &>/dev/null; then
        BS_MISSING_DEPS+=(x11)
    fi
    case "${XDG_CURRENT_DESKTOP:-}" in
        *GNOME*|*ubuntu*)
            if command -v gnome-extensions &>/dev/null \
               && ! gnome-extensions list 2>/dev/null | grep -iE 'appindicator|ubuntu-appindicators' >/dev/null; then
                BS_MISSING_DEPS+=(gnome-ext)
                BS_NOTES+=("GNOME hides tray icons unless the AppIndicator extension is enabled (log out/in after installing).")
            fi
            BS_NOTES+=("GNOME/Wayland: install the 'Window Calls' extension so Orbit can see the focused app.") ;;
        *KDE*)
            command -v kdotool &>/dev/null || BS_NOTES+=("KDE: install 'kdotool' (cargo install kdotool / AUR) so Orbit can see the focused app.") ;;
    esac
}

# ── sudo handling ────────────────────────────────────────────────────────────
# Returns 0 if we may run privileged commands (root, or sudo/doas rights validated).
BS_SUDO=""
bs_get_privileges() {
    if [[ $EUID -eq 0 ]]; then BS_SUDO=""; return 0; fi
    if command -v sudo &>/dev/null; then
        if sudo -n true 2>/dev/null; then BS_SUDO="sudo"; return 0; fi
        if [[ ! -t 0 ]]; then
            _bs_fail "Administrator rights are needed but there is no terminal to ask for a password."
            return 1
        fi
        info "Your password is needed once to install system packages (sudo)."
        if sudo -v; then BS_SUDO="sudo"; return 0; fi
        _bs_fail "sudo refused: your user is not allowed to use sudo (or the password was wrong)."
        return 1
    fi
    if command -v doas &>/dev/null; then BS_SUDO="doas"; return 0; fi
    _bs_fail "Neither sudo nor doas is available."
    return 1
}

_bs_state_get() { [[ -f "$_BS_STATE" ]] && grep -E "^$1=" "$_BS_STATE" | tail -1 | cut -d= -f2-; }
_bs_state_write() {
    mkdir -p "$(dirname "$_BS_STATE")"
    {
        echo "version=$_BS_VERSION"
        echo "fingerprint=$(bs_fingerprint)"
        echo "missing_optional=${1:-}"
        echo "date=$(date -Is)"
        echo "distro=$BS_NAME"
    } > "$_BS_STATE"
}

bs_fingerprint() {
    cat "$_BS_ROOT/requirements.txt" "$_BS_ROOT/scripts/bootstrap.sh" 2>/dev/null | cksum | cut -d' ' -f1
}

# ── Python environment ───────────────────────────────────────────────────────
bs_setup_venv() {
    local need_create=0
    if [[ ! -x "$_BS_VENV/bin/python" ]]; then
        need_create=1
    elif _bs_py_ok 'import gi' && ! "$_BS_VENV/bin/python" -c 'import gi' &>/dev/null; then
        # venv was created from a python that can't see the distro's PyGObject → recreate
        info "Recreating .venv so it can see the system PyGObject (tray)…"
        rm -rf "$_BS_VENV"; need_create=1
    fi
    if [[ $need_create -eq 1 ]]; then
        "$BS_PYTHON" -m venv --system-site-packages "$_BS_VENV" || {
            _bs_fail "Could not create the Python virtualenv (.venv)."; return 1; }
        ok "Created .venv (Python $("$_BS_VENV/bin/python" -c 'import platform; print(platform.python_version())'))"
    fi
    if ! "$_BS_VENV/bin/python" - "$_BS_ROOT/requirements.txt" <<'PY' &>/dev/null
import sys, re
from importlib.metadata import version, PackageNotFoundError
for line in open(sys.argv[1]):
    name = re.split(r"[<>=!~ ;\[]", line.strip(), maxsplit=1)[0]
    if not name or name.startswith("#"):
        continue
    try:
        version(name)
    except PackageNotFoundError:
        sys.exit(1)
PY
    then
        info "Installing Python packages into .venv (first run only; needs internet)…"
        "$_BS_VENV/bin/python" -m pip install --quiet --disable-pip-version-check -r "$_BS_ROOT/requirements.txt" || {
            _bs_fail "pip install failed (offline?). Re-run './run_local.sh setup' when online."; return 1; }
        ok "Python packages installed"
    else
        ok "Python packages present"
    fi
    BS_VENV_PY="$_BS_VENV/bin/python"
}

bs_check_model() {
    local model="$_BS_ROOT/model/artifacts/base_model.joblib"
    if [[ -f "$model" ]] && "$BS_VENV_PY" - "$model" <<'PY' &>/dev/null
# Loads Orbit's own locally trained model artifact (not untrusted input).
import sys, warnings, joblib
# Only a scikit-learn version mismatch matters; numpy/joblib deprecation noise doesn't.
try:
    from sklearn.exceptions import InconsistentVersionWarning
    warnings.simplefilter("error", InconsistentVersionWarning)
except ImportError:
    pass
obj = joblib.load(sys.argv[1])
model = obj.get("model", obj) if isinstance(obj, dict) else obj
model = getattr(model, "model", model)
if hasattr(model, "predict_proba") and hasattr(model, "n_features_in_"):
    import numpy as np
    model.predict_proba(np.zeros((1, model.n_features_in_)))
PY
    then
        ok "Model loads with this scikit-learn"
        return 0
    fi
    info "Training the model for this scikit-learn version (≈10 s)…"
    [[ -f "$model" ]] && cp -f "$model" "$model.bak" 2>/dev/null || true
    local log="$_BS_ROOT/data/runtime/train.log"
    mkdir -p "$(dirname "$log")"
    if "$BS_VENV_PY" "$_BS_ROOT/scripts/train_base_model.py" >"$log" 2>&1; then
        ok "Model trained"
    else
        _bs_fail "Model training failed (full log: $log):"
        tail -n 8 "$log" | sed 's/^/        /' >&2
        if [[ -f "$model.bak" ]]; then
            mv -f "$model.bak" "$model"; warn "Restored the previous model."
        fi
        return 1
    fi
}

# ── Main entry ───────────────────────────────────────────────────────────────
# orbit_bootstrap [--check] [--yes] [--force] [--quiet]
# On success exports ORBIT_PYTHON (the venv python) and returns 0.
orbit_bootstrap() {
    local check_only=0 assume_yes=0 force=0 quiet=0
    for a in "$@"; do
        case "$a" in
            --check) check_only=1 ;; --yes|-y) assume_yes=1 ;;
            --force) force=1 ;;      --quiet) quiet=1 ;;
        esac
    done

    # Fast path: set up before, nothing relevant changed, venv still works.
    if [[ $force -eq 0 && $check_only -eq 0 && -x "$_BS_VENV/bin/python" \
          && "$(_bs_state_get version)" == "$_BS_VERSION" \
          && "$(_bs_state_get fingerprint)" == "$(bs_fingerprint)" ]]; then
        ORBIT_PYTHON="$_BS_VENV/bin/python"; export ORBIT_PYTHON
        return 0
    fi

    bs_detect_distro
    [[ $quiet -eq 1 ]] || echo -e "\n  ${_B:-}Orbit setup${_N:-} — $BS_NAME (${BS_FAMILY:-unknown family})"
    bs_check

    local pkgs=() dep p
    for dep in "${BS_MISSING_DEPS[@]}"; do
        p="$(bs_pkg "$dep")"
        if [[ -n "$p" ]]; then pkgs+=($p)
        else warn "No known package for '$dep' on this distro — install it manually."; fi
    done

    for n in "${BS_NOTES[@]}"; do info "$n"; done

    if [[ ${#BS_MISSING_DEPS[@]} -eq 0 ]]; then
        ok "All system packages present"
    else
        warn "Missing: ${BS_MISSING_DEPS[*]}"
        [[ $BS_REQUIRED_MISSING -eq 0 ]] && info "(Orbit can run without these, but the tray/notifications may not work.)"
        local cmd; cmd="$(bs_install_cmd "${pkgs[@]}")"
        if [[ $check_only -eq 1 ]]; then
            [[ -n "$cmd" ]] && info "Install with:  sudo $cmd"
            return $BS_REQUIRED_MISSING
        fi
        local answer="y"
        if [[ -z "$cmd" || ${#pkgs[@]} -eq 0 ]]; then
            answer="n"
        elif [[ $assume_yes -eq 0 ]]; then
            if [[ -t 0 ]]; then
                echo -e "  The following command will be run with administrator rights:\n      ${_B:-}sudo $cmd${_N:-}"
                read -r -p "  Install now? [Y/n] " answer || answer="n"
                answer="${answer:-y}"
            else
                answer="n"
                warn "Not a terminal — not installing. Run:  sudo $cmd"
            fi
        fi
        if [[ "$answer" =~ ^[Yy] ]]; then
            if bs_get_privileges; then
                local refresh; refresh="$(bs_refresh_cmd)"
                [[ -n "$refresh" ]] && { $BS_SUDO $refresh >/dev/null 2>&1 || warn "Package index refresh failed"; }
                # Install one by one on failure so a single unknown name doesn't block the rest.
                if ! $BS_SUDO $cmd; then
                    warn "Bulk install failed — retrying packages individually…"
                    for p in "${pkgs[@]}"; do $BS_SUDO $(bs_install_cmd "$p") >/dev/null 2>&1 \
                        && ok "installed $p" || warn "could not install $p"; done
                fi
                bs_check
                # Installing some packages can reveal new gaps (e.g. GTK brings fontconfig,
                # which then shows the emoji font is missing): one follow-up round, same sudo.
                local extra=()
                for dep in "${BS_MISSING_DEPS[@]}"; do
                    for p in $(bs_pkg "$dep"); do
                        [[ " ${pkgs[*]} " == *" $p "* ]] || extra+=("$p")
                    done
                done
                if [[ ${#extra[@]} -gt 0 ]]; then
                    info "Also installing: ${extra[*]}"
                    $BS_SUDO $(bs_install_cmd "${extra[@]}") >/dev/null 2>&1 || warn "could not install ${extra[*]}"
                    bs_check
                fi
                [[ ${#BS_MISSING_DEPS[@]} -eq 0 ]] && ok "System packages installed" \
                    || warn "Still missing: ${BS_MISSING_DEPS[*]}"
            else
                [[ $BS_REQUIRED_MISSING -eq 1 ]] && { _bs_fail "Cannot continue without: ${BS_MISSING_DEPS[*]}. Ask an administrator to run:  $cmd"; return 1; }
                warn "Continuing without the optional packages."
            fi
        else
            [[ $BS_REQUIRED_MISSING -eq 1 ]] && { _bs_fail "Required packages missing. Run:  sudo $cmd"; return 1; }
            info "Skipped. You won't be asked again; run './run_local.sh setup' to install them later."
        fi
    fi
    [[ $check_only -eq 1 ]] && return 0

    bs_pick_python || { _bs_fail "Python 3.9+ is required."; return 1; }
    bs_setup_venv  || return 1
    bs_check_model || return 1

    # Remember that setup is done (also when optional packages were declined),
    # so later starts take the fast path and never nag.
    _bs_state_write "${BS_MISSING_DEPS[*]}"
    ORBIT_PYTHON="$BS_VENV_PY"; export ORBIT_PYTHON
    [[ $quiet -eq 1 ]] || ok "Setup complete — next starts skip these checks."
    return 0
}

# Run directly.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    set -uo pipefail
    orbit_bootstrap --force "$@"
fi
