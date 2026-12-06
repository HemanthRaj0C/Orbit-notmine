"""
tests/test_bootstrap.py
───────────────────────
scripts/bootstrap.sh: distro detection and the distro → package-name mapping.

The script is sourced in a bash subprocess; a fake os-release is supplied via
ORBIT_OS_RELEASE (only read when set). These tests pin the CURRENT mapping —
the names were verified in containers — so a change to a package name has to
be deliberate.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BOOTSTRAP = ROOT / "scripts" / "bootstrap.sh"
BASH = shutil.which("bash")
DEPS = ("python", "venv", "gi", "indicator", "notify", "icons", "pactl", "x11", "gnome-ext")

pytestmark = [pytest.mark.skipif(BASH is None, reason="bash not available"),
              pytest.mark.linux_only("scripts/bootstrap.sh is the Linux installer (bash, os-release, "
                                     "package managers); Windows uses install.ps1 / run_local.ps1")]


OS_RELEASE = {
    "debian":  'ID=debian\nPRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n',
    "ubuntu":  'NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\nPRETTY_NAME="Ubuntu 24.04 LTS"\n',
    "kali":    'ID=kali\nID_LIKE=debian\nPRETTY_NAME="Kali GNU/Linux Rolling"\n',
    "mint":    'ID=linuxmint\nID_LIKE="ubuntu debian"\nPRETTY_NAME="Linux Mint 22"\n',
    "fedora":  'ID=fedora\nPRETTY_NAME="Fedora Linux 43 (Workstation Edition)"\n',
    "rocky":   'ID="rocky"\nID_LIKE="rhel centos fedora"\nPRETTY_NAME="Rocky Linux 9"\n',
    "arch":    'ID=arch\nPRETTY_NAME="Arch Linux"\n',
    "manjaro": 'ID=manjaro\nID_LIKE=arch\nPRETTY_NAME="Manjaro Linux"\n',
    "opensuse-tumbleweed":
               'ID="opensuse-tumbleweed"\nID_LIKE="opensuse suse"\nPRETTY_NAME="openSUSE Tumbleweed"\n',
    "void":    'ID="void"\nPRETTY_NAME="Void Linux"\n',
    "alpine":  'ID=alpine\nPRETTY_NAME="Alpine Linux v3.20"\n',
    "solus":   'ID=solus\nPRETTY_NAME="Solus 4.6"\n',
    "unknown": 'ID=plan9\nPRETTY_NAME="Plan 9"\n',
}

FAMILY = {
    "debian": "debian", "ubuntu": "debian", "kali": "debian", "mint": "debian",
    "fedora": "fedora", "rocky": "fedora",
    "arch": "arch", "manjaro": "arch",
    "opensuse-tumbleweed": "suse",
    "void": "void", "alpine": "alpine", "solus": "solus",
    "unknown": "",
}

# Current bs_pkg mapping per family ("" = not packaged → user installs manually).
PACKAGES = {
    "debian": {
        "python": "python3", "venv": "python3-venv python3-pip",
        "gi": "python3-gi python3-gi-cairo gir1.2-gtk-3.0",
        "indicator": "gir1.2-ayatanaappindicator3-0.1",
        "notify": "gir1.2-notify-0.7 libnotify-bin",
        "icons": "adwaita-icon-theme hicolor-icon-theme", "pactl": "pulseaudio-utils",
        "x11": "x11-utils xdotool xprintidle", "gnome-ext": "gnome-shell-extension-appindicator",
    },
    "fedora": {
        "python": "python3", "venv": "python3-pip", "gi": "python3-gobject gtk3",
        "indicator": "libayatana-appindicator-gtk3", "notify": "libnotify",
        "icons": "adwaita-icon-theme hicolor-icon-theme", "pactl": "pulseaudio-utils",
        "x11": "xprop xdotool", "gnome-ext": "gnome-shell-extension-appindicator",
    },
    "arch": {
        "python": "python", "venv": "python-pip", "gi": "python-gobject gtk3",
        "indicator": "libayatana-appindicator", "notify": "libnotify",
        "icons": "adwaita-icon-theme hicolor-icon-theme", "pactl": "libpulse",
        "x11": "xorg-xprop xdotool xprintidle", "gnome-ext": "gnome-shell-extension-appindicator",
    },
    "suse": {
        "python": "python3", "venv": "python3-pip",
        "gi": "python3-gobject python3-gobject-Gdk typelib-1_0-Gtk-3_0",
        "indicator": "typelib-1_0-AyatanaAppIndicator3-0_1",
        "notify": "typelib-1_0-Notify-0_7 libnotify-tools",
        "icons": "adwaita-icon-theme hicolor-icon-theme", "pactl": "pulseaudio-utils",
        "x11": "xprop xdotool", "gnome-ext": "gnome-shell-extension-appindicator",
    },
    "void": {
        "python": "python3", "venv": "python3-pip", "gi": "python3-gobject gtk+3",
        "indicator": "libayatana-appindicator", "notify": "libnotify",
        "icons": "adwaita-icon-theme hicolor-icon-theme", "pactl": "pulseaudio-utils",
        "x11": "xprop xdotool", "gnome-ext": "",
    },
    "alpine": {
        "python": "python3", "venv": "py3-pip", "gi": "py3-gobject3 gtk+3.0",
        "indicator": "libayatana-appindicator", "notify": "libnotify",
        "icons": "adwaita-icon-theme hicolor-icon-theme", "pactl": "pulseaudio-utils",
        "x11": "xprop xdotool", "gnome-ext": "",
    },
    "solus": {
        "python": "", "venv": "", "gi": "python-gobject libgtk-3",
        "indicator": "libayatana-appindicator", "notify": "libnotify",
        "icons": "", "pactl": "", "x11": "", "gnome-ext": "",
    },
    "": {dep: "" for dep in DEPS},
}

INSTALL_CMD = {
    "debian": "apt-get install -y --no-install-recommends A B",
    "fedora": "dnf install -y A B",
    "arch":   "pacman -S --needed --noconfirm A B",
    "suse":   "zypper --non-interactive install --no-recommends A B",
    "void":   "xbps-install -Sy A B",
    "alpine": "apk add A B",
    "solus":  "eopkg install -y A B",
    "":       "",
}

REFRESH_CMD = {"debian": "apt-get update", "arch": "pacman -Sy"}


def _bootstrap(tmp_path: Path, os_release: str | None, *, path: str | None = None) -> dict[str, str]:
    """Source bootstrap.sh, run detection, return BS_* values and the full package mapping.

    `path`, if given, replaces PATH right before bs_detect_distro so the
    package-manager fallback only sees what the test provides.
    """
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)}
    if os_release is not None:
        f = tmp_path / "os-release"
        f.write_text(os_release)
        env["ORBIT_OS_RELEASE"] = str(f)
    else:
        env["ORBIT_OS_RELEASE"] = str(tmp_path / "does-not-exist")
    script = f'source "{BOOTSTRAP}"\n'
    if path is not None:
        script += f'PATH="{path}"\n'
    script += "bs_detect_distro\n"
    script += 'printf "ID=%s\\nLIKE=%s\\nNAME=%s\\nFAMILY=%s\\n" "$BS_ID" "$BS_LIKE" "$BS_NAME" "$BS_FAMILY"\n'
    for dep in DEPS:
        script += f'printf "pkg:{dep}=%s\\n" "$(bs_pkg {dep})"\n'
    script += 'printf "install=%s\\n" "$(bs_install_cmd A B)"\n'
    script += 'printf "refresh=%s\\n" "$(bs_refresh_cmd)"\n'
    r = subprocess.run([BASH, "--noprofile", "--norc", "-c", script], env=env,
                       capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    out = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition("=")
        out[k] = v
    return out


@pytest.mark.parametrize("distro", sorted(OS_RELEASE))
def test_detect_distro_family(tmp_path, distro):
    """bs_detect_distro maps ID / ID_LIKE to the right family (unknown → '' with no package manager)"""
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    out = _bootstrap(tmp_path, OS_RELEASE[distro], path=str(empty_bin))
    assert out["FAMILY"] == FAMILY[distro], out


@pytest.mark.parametrize("distro", sorted(OS_RELEASE))
def test_package_mapping_per_distro(tmp_path, distro):
    """bs_pkg returns the pinned package names for every logical dependency"""
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    out = _bootstrap(tmp_path, OS_RELEASE[distro], path=str(empty_bin))
    got = {dep: out[f"pkg:{dep}"] for dep in DEPS}
    assert got == PACKAGES[FAMILY[distro]]


@pytest.mark.parametrize("distro", sorted(OS_RELEASE))
def test_install_and_refresh_commands_per_distro(tmp_path, distro):
    """bs_install_cmd / bs_refresh_cmd use the family's package manager ('' when unknown)"""
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    out = _bootstrap(tmp_path, OS_RELEASE[distro], path=str(empty_bin))
    fam = FAMILY[distro]
    assert out["install"] == INSTALL_CMD[fam]
    assert out["refresh"] == REFRESH_CMD.get(fam, "")


def test_os_release_fields_are_read(tmp_path):
    """ID, ID_LIKE and PRETTY_NAME come from the (overridden) os-release file"""
    out = _bootstrap(tmp_path, OS_RELEASE["opensuse-tumbleweed"])
    assert out["ID"] == "opensuse-tumbleweed"
    assert out["LIKE"] == "opensuse suse"
    assert out["NAME"] == "openSUSE Tumbleweed"


def test_pretty_name_defaults_to_id(tmp_path):
    """no PRETTY_NAME → BS_NAME falls back to ID"""
    assert _bootstrap(tmp_path, "ID=void\n")["NAME"] == "void"


def test_verified_package_names_spot_check(tmp_path):
    """the names verified in containers: Fedora / Debian family / openSUSE / Arch"""
    empty = tmp_path / "e"
    empty.mkdir()
    fed = _bootstrap(tmp_path, OS_RELEASE["fedora"], path=str(empty))
    assert "python3-gobject" in fed["pkg:gi"].split()
    assert fed["pkg:indicator"] == "libayatana-appindicator-gtk3"
    for d in ("debian", "ubuntu", "kali"):
        out = _bootstrap(tmp_path, OS_RELEASE[d], path=str(empty))
        assert "python3-gi" in out["pkg:gi"].split()
        assert out["pkg:indicator"] == "gir1.2-ayatanaappindicator3-0.1"
    suse = _bootstrap(tmp_path, OS_RELEASE["opensuse-tumbleweed"], path=str(empty))
    assert suse["pkg:indicator"] == "typelib-1_0-AyatanaAppIndicator3-0_1"
    arch = _bootstrap(tmp_path, OS_RELEASE["arch"], path=str(empty))
    assert "python-gobject" in arch["pkg:gi"].split()
    assert arch["pkg:indicator"] == "libayatana-appindicator"


def _fake_bin(tmp_path: Path, *names: str) -> Path:
    d = tmp_path / "fake-bin"
    d.mkdir(exist_ok=True)
    for n in names:
        p = d / n
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    return d


@pytest.mark.parametrize("pm,family", [
    ("apt-get", "debian"), ("dnf", "fedora"), ("pacman", "arch"), ("zypper", "suse"),
    ("xbps-install", "void"), ("apk", "alpine"), ("eopkg", "solus"), ("emerge", "gentoo"),
])
def test_unknown_id_falls_back_to_package_manager(tmp_path, pm, family):
    """unknown ID → family guessed from the package manager found on PATH"""
    out = _bootstrap(tmp_path, OS_RELEASE["unknown"], path=str(_fake_bin(tmp_path, pm)))
    assert out["FAMILY"] == family


def test_missing_os_release_uses_defaults_and_fallback(tmp_path):
    """no os-release file → ID 'unknown', NAME 'Linux', family from the package manager"""
    out = _bootstrap(tmp_path, None, path=str(_fake_bin(tmp_path, "dnf")))
    assert (out["ID"], out["NAME"], out["FAMILY"]) == ("unknown", "Linux", "fedora")


def test_default_reads_etc_os_release_when_override_unset(tmp_path):
    """without ORBIT_OS_RELEASE the real /etc/os-release is used (default behaviour unchanged)"""
    if not Path("/etc/os-release").is_file():
        pytest.skip("no /etc/os-release on this machine")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)}
    r = subprocess.run([BASH, "--noprofile", "--norc", "-c",
                        f'source "{BOOTSTRAP}"; bs_detect_distro; echo "$BS_ID"'],
                       env=env, capture_output=True, text=True, timeout=20)
    expected = subprocess.run([BASH, "-c", '. /etc/os-release; echo "${ID:-unknown}"'],
                              capture_output=True, text=True).stdout
    assert r.stdout == expected
