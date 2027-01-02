#!/usr/bin/env python3
"""Make the 20 cover images of the weekly report posts (docs/cover-images/).

Abstract security motifs in Armbian red on dark backgrounds, 1600x900, no text.
Writes SVG files; --jpg also renders JPEG (Inkscape, then ImageMagick). The
weekly post uses image (ISO week % 20) + 1, so the picture changes every week.
Standard library only; run it again to change the set.
"""

from __future__ import annotations

import argparse
import math
import random
import shutil
import subprocess
from pathlib import Path

W, H = 1600, 900
RED, RED2, WHITE = "#f60f00", "#fa877f", "#ffffff"
BACKGROUNDS = [("#0b0d12", "#1a1e27"), ("#101418", "#22262e"), ("#12090a", "#2a1213"),
               ("#0a0f14", "#15202b"), ("#0e0e10", "#24242a")]


# ----------------------------------------------------------------- backgrounds


def bg_grid(r, c):
    step = r.choice([40, 50, 60])
    lines = [f'<path d="M{x} 0V{H}" />' for x in range(0, W + 1, step)]
    lines += [f'<path d="M0 {y}H{W}" />' for y in range(0, H + 1, step)]
    return f'<g stroke="{c}" stroke-width="1" opacity="0.55">{"".join(lines)}</g>'


def bg_dots(r, c):
    step = r.choice([28, 34, 40])
    dots = [f'<circle cx="{x}" cy="{y}" r="1.6" />' for x in range(step // 2, W, step) for y in range(step // 2, H, step)]
    return f'<g fill="{c}" opacity="0.7">{"".join(dots)}</g>'


def bg_hex(r, c):
    s = r.choice([34, 42])
    hx, out = s * math.sqrt(3), []
    for row in range(int(H / (1.5 * s)) + 2):
        for col in range(int(W / hx) + 2):
            cx, cy = col * hx + (hx / 2 if row % 2 else 0), row * 1.5 * s
            pts = " ".join(f"{cx + s * math.cos(math.radians(60 * k + 30)):.1f},{cy + s * math.sin(math.radians(60 * k + 30)):.1f}"
                           for k in range(6))
            out.append(f'<polygon points="{pts}" />')
    return f'<g fill="none" stroke="{c}" stroke-width="1.2" opacity="0.5">{"".join(out)}</g>'


def bg_circuit(r, c):
    out = []
    for _ in range(70):
        x, y = r.randrange(0, W, 20), r.randrange(0, H, 20)
        d = [f"M{x} {y}"]
        for _ in range(r.randint(2, 4)):
            if r.random() < 0.5:
                x += r.choice([-1, 1]) * r.randrange(40, 200, 20)
            else:
                y += r.choice([-1, 1]) * r.randrange(40, 160, 20)
            d.append(f"L{x} {y}")
        out.append(f'<path d="{" ".join(d)}" /><circle cx="{x}" cy="{y}" r="4" fill="{c}" />')
    return f'<g fill="none" stroke="{c}" stroke-width="2" opacity="0.45">{"".join(out)}</g>'


def bg_waves(r, c):
    out = []
    for i in range(18):
        y0, a, f = 60 + i * 48, r.uniform(10, 30), r.uniform(0.004, 0.008)
        pts = " ".join(f"{x},{y0 + a * math.sin(f * x + i):.1f}" for x in range(0, W + 1, 20))
        out.append(f'<polyline points="{pts}" />')
    return f'<g fill="none" stroke="{c}" stroke-width="1.5" opacity="0.45">{"".join(out)}</g>'


# ---------------------------------------------------------------------- glyphs
# Each glyph draws around (0, 0) at about 520 px height; the caller places and scales it.


def shield(accent):
    return (f'<path d="M0 -260 L210 -180 V20 C210 150 110 230 0 270 C-110 230 -210 150 -210 20 V-180 Z" '
            f'fill="none" stroke="{accent}" stroke-width="18" stroke-linejoin="round"/>'
            f'<path d="M-80 10 L-20 70 L95 -55" fill="none" stroke="{WHITE}" stroke-width="22" '
            f'stroke-linecap="round" stroke-linejoin="round"/>')


def padlock(accent):
    return (f'<path d="M-120 -40 V-130 A120 120 0 0 1 120 -130 V-40" fill="none" stroke="{WHITE}" stroke-width="26"/>'
            f'<rect x="-190" y="-40" width="380" height="290" rx="36" fill="{accent}"/>'
            f'<circle cx="0" cy="80" r="34" fill="#0b0d12"/><rect x="-14" y="90" width="28" height="80" rx="10" fill="#0b0d12"/>')


def key(accent):
    return (f'<circle cx="-150" cy="0" r="110" fill="none" stroke="{accent}" stroke-width="26"/>'
            f'<circle cx="-150" cy="0" r="36" fill="{accent}"/>'
            f'<path d="M-40 0 H240 M160 0 V70 M210 0 V50" stroke="{WHITE}" stroke-width="26" stroke-linecap="round"/>')


def chip(accent):
    pins = "".join(f'<path d="M{x} -200 V-250 M{x} 200 V250 M-200 {x} H-250 M200 {x} H250"/>' for x in range(-150, 151, 60))
    return (f'<g stroke="{WHITE}" stroke-width="14" stroke-linecap="round">{pins}</g>'
            f'<rect x="-200" y="-200" width="400" height="400" rx="30" fill="#0b0d12" stroke="{accent}" stroke-width="18"/>'
            f'<path d="M0 -110 L95 -75 V5 C95 65 50 100 0 120 C-50 100 -95 65 -95 5 V-75 Z" fill="{accent}"/>')


def fingerprint(accent):
    arcs = "".join(f'<path d="M{-r} {r * 0.35} A{r} {r * 1.1} 0 1 1 {r} {r * 0.35}" stroke-dasharray="{r * 2.2:.0f} {r * 0.35:.0f}"/>'
                   for r in range(40, 241, 40))
    return (f'<g fill="none" stroke="{accent}" stroke-width="16" stroke-linecap="round">{arcs}</g>'
            f'<path d="M0 -20 V120" stroke="{WHITE}" stroke-width="16" stroke-linecap="round"/>')


def radar(accent):
    rings = "".join(f'<circle r="{r}" />' for r in (90, 170, 250))
    return (f'<g fill="none" stroke="{WHITE}" stroke-width="6" opacity="0.6">{rings}<path d="M-260 0H260M0 -260V260"/></g>'
            f'<path d="M0 0 L250 0 A250 250 0 0 0 177 -177 Z" fill="{accent}" opacity="0.75"/>'
            f'<circle cx="110" cy="-130" r="16" fill="{WHITE}"/><circle cx="-150" cy="90" r="12" fill="{accent}"/>')


def nodes(accent, r):
    pts = [(0, 0)] + [(int(230 * math.cos(a)), int(200 * math.sin(a))) for a in [k * math.pi / 3 + r.uniform(-0.2, 0.2) for k in range(6)]]
    edges = "".join(f'<path d="M{pts[0][0]} {pts[0][1]} L{x} {y}"/>' for x, y in pts[1:])
    edges += "".join(f'<path d="M{pts[i][0]} {pts[i][1]} L{pts[i % 6 + 1][0]} {pts[i % 6 + 1][1]}"/>' for i in range(1, 7))
    dots = "".join(f'<circle cx="{x}" cy="{y}" r="26" fill="{WHITE}"/>' for x, y in pts[1:])
    return (f'<g stroke="{WHITE}" stroke-width="8" opacity="0.7">{edges}</g>{dots}'
            f'<circle r="70" fill="{accent}"/><path d="M-25 0 L-5 22 L30 -20" fill="none" stroke="{WHITE}" stroke-width="14" stroke-linecap="round"/>')


def terminal(accent):
    return (f'<rect x="-280" y="-190" width="560" height="380" rx="26" fill="#0b0d12" stroke="{WHITE}" stroke-width="12"/>'
            f'<path d="M-280 -130 H280" stroke="{WHITE}" stroke-width="8"/>'
            f'<circle cx="-240" cy="-160" r="10" fill="{accent}"/><circle cx="-208" cy="-160" r="10" fill="{WHITE}" opacity="0.5"/>'
            f'<path d="M-200 -50 L-120 10 L-200 70" fill="none" stroke="{accent}" stroke-width="22" stroke-linecap="round" stroke-linejoin="round"/>'
            f'<path d="M-80 80 H80" stroke="{WHITE}" stroke-width="22" stroke-linecap="round"/>')


def layers(accent):
    def layer(y, fill, op):
        return f'<path d="M0 {y - 90} L260 {y} L0 {y + 90} L-260 {y} Z" fill="{fill}" opacity="{op}"/>'
    return layer(110, WHITE, 0.25) + layer(20, WHITE, 0.5) + layer(-70, accent, 1)


def patch(accent):
    return (f'<g transform="rotate(-35)"><rect x="-260" y="-80" width="520" height="160" rx="80" fill="{accent}"/>'
            f'<rect x="-90" y="-80" width="180" height="160" fill="{WHITE}" opacity="0.9"/>'
            + "".join(f'<circle cx="{x}" cy="{y}" r="9" fill="{accent}"/>' for x in (-50, 0, 50) for y in (-35, 35))
            + '</g>')


def board(accent):
    holes = "".join(f'<circle cx="{x}" cy="{y}" r="14" fill="none" stroke="{WHITE}" stroke-width="6"/>' for x in (-250, 250) for y in (-150, 150))
    gpio = "".join(f'<rect x="{x}" y="-185" width="16" height="16" fill="{WHITE}"/>' for x in range(-180, 181, 30))
    return (f'<rect x="-290" y="-190" width="580" height="380" rx="28" fill="#0b0d12" stroke="{accent}" stroke-width="14"/>{holes}{gpio}'
            f'<rect x="-90" y="-70" width="180" height="180" rx="16" fill="{accent}"/>'
            f'<rect x="150" y="-40" width="110" height="80" rx="8" fill="none" stroke="{WHITE}" stroke-width="8"/>'
            f'<rect x="-250" y="60" width="90" height="70" rx="8" fill="none" stroke="{WHITE}" stroke-width="8"/>')


def bug(accent):
    legs = "".join(f'<path d="M-95 {y} L-180 {y + d} M95 {y} L180 {y + d}"/>' for y, d in ((-40, -40), (30, 0), (100, 40)))
    return (f'<g stroke="{WHITE}" stroke-width="16" stroke-linecap="round">{legs}<path d="M-40 -150 L-80 -210 M40 -150 L80 -210"/></g>'
            f'<ellipse cx="0" cy="40" rx="110" ry="150" fill="{accent}"/><circle cx="0" cy="-130" r="60" fill="{accent}"/>'
            f'<path d="M0 -100 V180" stroke="#0b0d12" stroke-width="10"/>'
            f'<path d="M-230 -230 L230 230" stroke="{WHITE}" stroke-width="30" stroke-linecap="round"/>')


def server(accent):
    units = "".join(f'<rect x="-230" y="{y}" width="460" height="110" rx="18" fill="#0b0d12" stroke="{WHITE}" stroke-width="10"/>'
                    f'<circle cx="-170" cy="{y + 55}" r="14" fill="{accent}"/><path d="M-60 {y + 55} H170" stroke="{WHITE}" stroke-width="10" opacity="0.5"/>'
                    for y in (-190, -55, 80))
    return units


def magnifier(accent):
    code = "".join(f'<path d="M{-160 + i * 12} {y} H{40 + (i * 37) % 80}" />' for i, y in enumerate((-90, -50, -10, 30, 70)))
    return (f'<g stroke="{WHITE}" stroke-width="14" stroke-linecap="round" opacity="0.6">{code}</g>'
            f'<circle cx="-40" cy="-10" r="160" fill="none" stroke="{accent}" stroke-width="26"/>'
            f'<path d="M80 110 L230 260" stroke="{accent}" stroke-width="44" stroke-linecap="round"/>')


def wall(accent):
    bricks = []
    for row in range(5):
        off = 0 if row % 2 else 60
        for col in range(-3, 3):
            x = col * 120 + off - 60
            if -300 < x < 240:
                bricks.append(f'<rect x="{x}" y="{-160 + row * 70}" width="110" height="60" rx="6" fill="{accent if (row + col) % 3 else WHITE}" opacity="{1 if (row + col) % 3 else 0.85}"/>')
    flames = f'<path d="M-200 200 C-160 120 -120 160 -100 90 C-60 170 0 130 20 60 C60 150 120 120 160 70 C190 140 220 170 240 200 Z" fill="{WHITE}" opacity="0.18"/>'
    return flames + "".join(bricks)


def keyhole(accent):
    return (f'<circle r="250" fill="{accent}"/><circle cy="-50" r="70" fill="#0b0d12"/>'
            f'<path d="M-45 0 L-75 150 H75 L45 0 Z" fill="#0b0d12"/>'
            f'<circle r="250" fill="none" stroke="{WHITE}" stroke-width="10" opacity="0.6"/>')


def refresh(accent):
    return (f'<path d="M-190 -30 A200 200 0 0 1 150 -140" fill="none" stroke="{accent}" stroke-width="34" stroke-linecap="round"/>'
            f'<path d="M110 -230 L175 -130 L60 -100" fill="none" stroke="{accent}" stroke-width="34" stroke-linecap="round" stroke-linejoin="round"/>'
            f'<path d="M190 30 A200 200 0 0 1 -150 140" fill="none" stroke="{WHITE}" stroke-width="34" stroke-linecap="round"/>'
            f'<path d="M-110 230 L-175 130 L-60 100" fill="none" stroke="{WHITE}" stroke-width="34" stroke-linecap="round" stroke-linejoin="round"/>')


def gear(accent):
    teeth = "".join(f'<rect x="-34" y="-250" width="68" height="80" rx="10" transform="rotate({a})"/>' for a in range(0, 360, 45))
    return (f'<g fill="{WHITE}">{teeth}</g><circle r="190" fill="{WHITE}"/><circle r="130" fill="#0b0d12"/>'
            f'<path d="M0 -90 L75 -60 V5 C75 55 40 85 0 100 C-40 85 -75 55 -75 5 V-60 Z" fill="{accent}"/>')


def chain(accent):
    def link(cx, rot, color):
        return (f'<rect x="{cx - 130}" y="-70" width="260" height="140" rx="70" fill="none" stroke="{color}" stroke-width="34" '
                f'transform="rotate({rot} {cx} 0)"/>')
    return link(-140, -20, WHITE) + link(140, -20, accent) + link(0, -20, WHITE)


def wifi_lock(accent):
    arcs = "".join(f'<path d="M{-r} {-r * 0.35 - 40} A{r} {r} 0 0 1 {r} {-r * 0.35 - 40}"/>' for r in (110, 190, 270))
    return (f'<g fill="none" stroke="{WHITE}" stroke-width="28" stroke-linecap="round">{arcs}</g>'
            f'<path d="M-45 80 V40 A45 45 0 0 1 45 40 V80" fill="none" stroke="{accent}" stroke-width="18"/>'
            f'<rect x="-85" y="80" width="170" height="140" rx="20" fill="{accent}"/><circle cx="0" cy="140" r="18" fill="#0b0d12"/>')


GLYPHS = [shield, padlock, key, chip, fingerprint, radar, nodes, terminal, layers, patch,
          board, bug, server, magnifier, wall, keyhole, refresh, gear, chain, wifi_lock]
BG = [bg_grid, bg_dots, bg_hex, bg_circuit, bg_waves]
# Per-glyph size and vertical shift, so every motif fills about the same space.
FIT = {"key": (1.35, 0), "board": (1.25, 0), "server": (1.3, 0), "chain": (1.4, 0), "fingerprint": (1.15, 30),
       "wifi_lock": (0.9, 50), "radar": (1.05, 0)}


def image(n: int) -> str:
    r = random.Random(n)
    glyph = GLYPHS[n % len(GLYPHS)]
    bg = BG[(n * 3) % len(BG)]
    base, line = BACKGROUNDS[n % len(BACKGROUNDS)]
    accent = RED if n % 4 else RED2
    gx = r.choice([W * 0.68, W * 0.72, W * 0.5])
    fit, dy = FIT.get(glyph.__name__, (1.0, 0))
    scale = r.uniform(0.95, 1.1) * fit
    g = glyph(accent, r) if glyph is nodes else glyph(accent)
    glow = f"{RED}" if n % 3 else "#ff5a3c"
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">
<defs>
<radialGradient id="glow" cx="{gx / W:.2f}" cy="0.5" r="0.55"><stop offset="0" stop-color="{glow}" stop-opacity="0.35"/><stop offset="1" stop-color="{glow}" stop-opacity="0"/></radialGradient>
<linearGradient id="base" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{base}"/><stop offset="1" stop-color="{line}"/></linearGradient>
</defs>
<rect width="{W}" height="{H}" fill="url(#base)"/>
{bg(r, "#4a505c" if n % 2 else "#3a3f4b")}
<rect width="{W}" height="{H}" fill="url(#glow)"/>
<rect x="0" y="{H - 10}" width="{W}" height="10" fill="{RED}"/>
<g transform="translate({gx:.0f} {H / 2 + dy:.0f}) scale({scale:.2f})">{g}</g>
</svg>
'''


def render(svg: Path, jpg: Path):
    """Inkscape draws the SVG, ImageMagick writes a small JPEG."""
    if not shutil.which("inkscape") or not shutil.which("magick"):
        raise SystemExit("install inkscape and imagemagick to render JPEG")
    png = jpg.with_suffix(".tmp.png")
    subprocess.run(["inkscape", str(svg), "--export-type=png", f"--export-filename={png}", f"--export-width={W}"],
                   check=True, capture_output=True)
    subprocess.run(["magick", str(png), "-quality", "85", "-sampling-factor", "4:2:0", "-strip", str(jpg)],
                   check=True, capture_output=True)
    png.unlink()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default="docs/cover-images")
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--jpg", action="store_true", help="also render JPEG (needs Inkscape and ImageMagick)")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for n in range(args.count):
        svg = out / f"cover-{n + 1:02d}.svg"
        svg.write_text(image(n))
        if args.jpg:
            render(svg, svg.with_suffix(".jpg"))
            svg.unlink()  # the repository keeps the JPEG; the SVG is made again from this script
    print(f"wrote {args.count} images to {out}")


if __name__ == "__main__":
    main()
