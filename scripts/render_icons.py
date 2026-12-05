#!/usr/bin/env python3
"""
scripts/render_icons.py — generate Orbit's icon set (dev-time only)
───────────────────────────────────────────────────────────────────
Writes SVG sources and pre-rendered PNGs to assets/icons/hicolor/, the
freedesktop icon-theme layout every Linux desktop understands:

    assets/icons/hicolor/scalable/apps/orbit-<state>.svg
    assets/icons/hicolor/<N>x<N>/apps/orbit-<state>.png   N = 16 22 24 32 48 64 128 256

PNGs are committed so end users need no SVG renderer. Re-run after changing the
design (needs PyGObject + librsvg + pycairo):

    python3 scripts/render_icons.py

Design
  A planet with a tilted orbit ring and a satellite. The ring's back half
  passes behind the planet and its front half in front of it. The planet's
  colour shows Orbit's state; a soft dark halo keeps the light ring readable
  on light AND dark panels. Sizes ≤ 24 px use a simplified glyph (thicker
  ring, no satellite) so they stay crisp in small trays.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "icons" / "hicolor"

# state → (planet light, planet dark)
STATES = {
    "active":   ("#5EEAD4", "#0F9488"),   # teal   — live, nothing throttled
    "throttle": ("#FCD34D", "#D97706"),   # amber  — actively saving battery
    "shadow":   ("#A5B4FC", "#4F46E5"),   # indigo — observing only
    "idle":     ("#CBD5E1", "#64748B"),   # slate  — daemon stopped / paused
}
RING = "#F8FAFC"
HALO = "#0B1220"
SIZES = (16, 22, 24, 32, 48, 64, 128, 256)


def _defs(c1: str, c2: str) -> str:
    return f"""
  <defs>
    <radialGradient id="planet" cx="0.36" cy="0.32" r="0.78">
      <stop offset="0" stop-color="{c1}"/>
      <stop offset="1" stop-color="{c2}"/>
    </radialGradient>
  </defs>"""


def tray_svg(state: str, small: bool) -> str:
    """64×64 status icon. `small` = simplified for 16–24 px."""
    c1, c2 = STATES[state]
    r_planet = 17 if small else 15.5
    rx, ry = (27.5, 11.5) if small else (27, 11)
    ring_w = 6.0 if small else 4.2
    halo_w = ring_w + (3.2 if small else 3.0)
    # Back arc = upper half of the ellipse (behind the planet), front = lower half.
    back = f"M {-rx} 0 A {rx} {ry} 0 0 1 {rx} 0"
    front = f"M {-rx} 0 A {rx} {ry} 0 0 0 {rx} 0"
    satellite = "" if small else f"""
    <circle cx="20.7" cy="7.1" r="6" fill="{HALO}" fill-opacity="0.6"/>
    <circle cx="20.7" cy="7.1" r="4.4" fill="{RING}"/>"""
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">{_defs(c1, c2)}
  <g transform="translate(32 32) rotate(-30)" fill="none" stroke-linecap="round">
    <path d="{back}" stroke="{HALO}" stroke-opacity="0.6" stroke-width="{halo_w}"/>
    <path d="{back}" stroke="{RING}" stroke-width="{ring_w}"/>
  </g>
  <circle cx="32" cy="32" r="{r_planet + 1.5}" fill="{HALO}" fill-opacity="0.55"/>
  <circle cx="32" cy="32" r="{r_planet}" fill="url(#planet)"/>
  <ellipse cx="27.5" cy="26.5" rx="{r_planet * 0.32:.1f}" ry="{r_planet * 0.2:.1f}"
           transform="rotate(-35 27.5 26.5)" fill="#FFFFFF" fill-opacity="0.35"/>
  <g transform="translate(32 32) rotate(-30)" fill="none" stroke-linecap="round">
    <path d="{front}" stroke="{HALO}" stroke-opacity="0.6" stroke-width="{halo_w}"/>
    <path d="{front}" stroke="{RING}" stroke-width="{ring_w}"/>{satellite}
  </g>
</svg>
"""


def app_svg() -> str:
    """Application icon (autostart entry, notifications): glyph on a rounded tile."""
    c1, c2 = STATES["active"]
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 256 256">
  <defs>
    <linearGradient id="tile" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#1E293B"/>
      <stop offset="1" stop-color="#0B1220"/>
    </linearGradient>
    <radialGradient id="planet" cx="0.36" cy="0.32" r="0.78">
      <stop offset="0" stop-color="{c1}"/>
      <stop offset="1" stop-color="{c2}"/>
    </radialGradient>
    <radialGradient id="glow" cx="0.5" cy="0.5" r="0.5">
      <stop offset="0" stop-color="{c1}" stop-opacity="0.28"/>
      <stop offset="1" stop-color="{c1}" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect x="12" y="12" width="232" height="232" rx="52" fill="url(#tile)"/>
  <rect x="12.5" y="12.5" width="231" height="231" rx="51.5" fill="none" stroke="#FFFFFF" stroke-opacity="0.08"/>
  <circle cx="128" cy="128" r="92" fill="url(#glow)"/>
  <g transform="translate(128 128) rotate(-24)" fill="none" stroke-linecap="round">
    <path d="M -94 0 A 94 34 0 0 1 94 0" stroke="{RING}" stroke-opacity="0.9" stroke-width="11"/>
  </g>
  <circle cx="128" cy="128" r="46" fill="url(#planet)"/>
  <ellipse cx="112" cy="108" rx="15" ry="9" transform="rotate(-35 112 108)" fill="#FFFFFF" fill-opacity="0.35"/>
  <g transform="translate(128 128) rotate(-24)" fill="none" stroke-linecap="round">
    <path d="M -94 0 A 94 34 0 0 0 94 0" stroke="{RING}" stroke-width="11"/>
    <circle cx="72" cy="21.8" r="14" fill="#0B1220"/>
    <circle cx="72" cy="21.8" r="10" fill="{RING}"/>
  </g>
</svg>
"""


def render(svg: str, size: int, dst: Path) -> None:
    import gi
    gi.require_version("Rsvg", "2.0")
    from gi.repository import Rsvg
    import cairo

    handle = Rsvg.Handle.new_from_data(svg.encode())
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    ctx = cairo.Context(surface)
    vp = Rsvg.Rectangle()
    vp.x, vp.y, vp.width, vp.height = 0, 0, size, size
    handle.render_document(ctx, vp)
    dst.parent.mkdir(parents=True, exist_ok=True)
    surface.write_to_png(str(dst))


def main() -> int:
    icons = {f"orbit-{s}": (tray_svg(s, small=False), tray_svg(s, small=True)) for s in STATES}
    icons["orbit"] = (app_svg(), app_svg())
    for name, (big, small) in icons.items():
        svg_path = OUT / "scalable" / "apps" / f"{name}.svg"
        svg_path.parent.mkdir(parents=True, exist_ok=True)
        svg_path.write_text(big)
        for n in SIZES:
            render(small if n <= 24 else big, n, OUT / f"{n}x{n}" / "apps" / f"{name}.png")
    print(f"Wrote {len(icons)} icons × {len(SIZES)} sizes to {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
