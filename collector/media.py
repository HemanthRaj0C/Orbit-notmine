"""
collector/media.py
──────────────────
Which processes are currently playing audio?

An app that plays sound (music, video, a call) must never be throttled, even
if it is not the focused window.  We ask the sound server for the PIDs of all
active playback streams:

  * PipeWire / PulseAudio: `pactl -f json list sink-inputs`
    (pipewire-pulse implements the same protocol, so this covers both)
  * PipeWire without pactl: `pw-dump` (Stream/Output/Audio nodes)

Corked (paused) streams are ignored.  Returns an empty set when no sound
server is reachable.
"""

from __future__ import annotations

import json
import shutil
import subprocess


def _pids_from_props(props: dict) -> int | None:
    for key in ("application.process.id", "pipewire.sec.pid"):
        v = props.get(key)
        try:
            if v is not None:
                return int(v)
        except (TypeError, ValueError):
            continue
    return None


def audio_pids(env: dict[str, str] | None = None) -> set[int]:
    pids: set[int] = set()
    if shutil.which("pactl"):
        try:
            r = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"],
                               capture_output=True, text=True, timeout=1.5, env=env)
            if r.returncode == 0 and r.stdout.strip():
                for s in json.loads(r.stdout):
                    if s.get("corked"):
                        continue
                    pid = _pids_from_props(s.get("properties") or {})
                    if pid:
                        pids.add(pid)
                return pids
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    if shutil.which("pw-dump"):
        try:
            r = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=2, env=env)
            for obj in json.loads(r.stdout or "[]"):
                info = obj.get("info") or {}
                props = info.get("props") or {}
                if props.get("media.class") == "Stream/Output/Audio" and info.get("state") == "running":
                    pid = _pids_from_props(props)
                    if pid:
                        pids.add(pid)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return pids
