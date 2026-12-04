#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Generate the frameless animated brand SVGs from docs/assets/results.json.

Outputs four transparent-background, zero-external-dependency SVGs:
  - docs/assets/wordmark-dark.svg
  - docs/assets/wordmark-light.svg
  - docs/assets/verdicts-dark.svg
  - docs/assets/verdicts-light.svg

Pure stdlib only. Every number, interval bound, question count, and verdict word
in verdicts-{dark,light}.svg is read strictly from docs/assets/results.json.
"""
from __future__ import annotations

import html
import json
import math
import pathlib
from dataclasses import dataclass

ROOT = pathlib.Path(__file__).resolve().parent.parent
ASSETS = ROOT / "docs" / "assets"
RESULTS_JSON = ASSETS / "results.json"


@dataclass(frozen=True)
class Theme:
    name: str
    fg: str
    muted: str
    rule: str
    gain: str
    neutral: str
    loss: str


DARK = Theme(
    name="dark",
    fg="#e6edf3",
    muted="#9198a1",
    rule="#30363d",
    gain="#3fb950",
    neutral="#8b949e",
    loss="#f85149",
)

LIGHT = Theme(
    name="light",
    fg="#1f2328",
    muted="#59636e",
    rule="#d0d7de",
    gain="#1a7f37",
    neutral="#6e7781",
    loss="#cf222e",
)

# Exact three contrast rows displayed in verdicts-{dark,light}.svg.
VERDICT_SPECS = (
    (
        "BIRD evidence sentences, 3 databases",
        "Definitions written by people",
        "BIRD, 3 databases",
        "gain",
    ),
    (
        "a BI model with no written descriptions",
        "BI metadata, scraped",
        "LookML, no descriptions",
        "neutral",
    ),
    (
        "oracle selection vs 22 KB blob (Toxicology)",
        "Perfect retrieval",
        "vs. sending all 22 KB",
        "loss",
    ),
)


def _fmt_signed(val: float) -> str:
    return f"{val:+.1f}"


def _open_circle_arc(cx: float, cy: float, r: float, half_gap_deg: float = 40.0) -> str:
    """SVG arc path for a circle open on the right by +/- half_gap_deg."""
    rad = math.radians(half_gap_deg)
    x_end = cx + r * math.cos(rad)
    y_top = cy - r * math.sin(rad)
    y_bot = cy + r * math.sin(rad)
    return f"M {x_end:.2f} {y_top:.2f} A {r:g} {r:g} 0 1 0 {x_end:.2f} {y_bot:.2f}"


def _letter_e_path(cx: float, cy: float, r: float, open_deg: float = 40.0) -> str:
    """Monoline geometric lowercase `e` with a 40-degree open lower-right aperture."""
    rad = math.radians(open_deg)
    x_end = cx + r * math.cos(rad)
    y_end = cy + r * math.sin(rad)
    return f"M {cx - r:.2f} {cy:.2f} H {cx + r:.2f} A {r:g} {r:g} 0 1 0 {x_end:.2f} {y_end:.2f}"


def render_wordmark(theme: Theme) -> str:
    """Render frameless, text-free wordmark SVG (viewBox 0 0 309 70)."""
    # Geometric monoline lowercase "contextlift" (stroke-width 4.4, r=11, baseline 51)
    c_path = _open_circle_arc(79.0, 40.0, 11.0, 40.0)
    e_path = _letter_e_path(181.0, 40.0, 11.0, 40.0)

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 309 70" width="309" height="70" role="img" aria-label="contextlift">
  <style>
    .zero {{ stroke: {theme.muted}; stroke-width: 2; stroke-dasharray: 2.5 4.5; stroke-linecap: round; opacity: 0.75; }}
    .ci {{ stroke: {theme.gain}; stroke-width: 3.2; stroke-linecap: round; fill: none; stroke-dasharray: 1; stroke-dashoffset: 0; animation: cl-draw 0.34s cubic-bezier(0.22, 1, 0.36, 1) 0.20s backwards; }}
    .cap {{ stroke: {theme.gain}; stroke-width: 2.6; stroke-linecap: round; animation: cl-fade 0.22s ease-out 0.44s backwards; }}
    .dot {{ fill: {theme.gain}; transform-origin: 37px 35px; animation: cl-pop 0.38s cubic-bezier(0.34, 1.56, 0.64, 1) 0.06s backwards; }}
    .glyphs {{ fill: none; stroke: {theme.fg}; stroke-width: 4.4; stroke-linecap: round; stroke-linejoin: round; animation: cl-fade 0.35s ease-out 0.28s backwards; }}
    .idot {{ fill: {theme.fg}; stroke: none; animation: cl-fade 0.35s ease-out 0.28s backwards; }}
    @keyframes cl-pop {{ 0% {{ transform: scale(0); opacity: 0; }} 75% {{ transform: scale(1.18); opacity: 1; }} 100% {{ transform: scale(1); opacity: 1; }} }}
    @keyframes cl-draw {{ from {{ stroke-dashoffset: 1; }} to {{ stroke-dashoffset: 0; }} }}
    @keyframes cl-fade {{ from {{ opacity: 0; }} to {{ opacity: 1; }} }}
    @media (prefers-reduced-motion: reduce) {{ * {{ animation: none !important; }} }}
  </style>
  <g aria-hidden="true">
    <line class="zero" x1="14" y1="15" x2="14" y2="55"/>
    <line class="ci" x1="37" y1="35" x2="22" y2="35" pathLength="1"/>
    <line class="ci" x1="37" y1="35" x2="52" y2="35" pathLength="1"/>
    <line class="cap" x1="22" y1="29.5" x2="22" y2="40.5"/>
    <line class="cap" x1="52" y1="29.5" x2="52" y2="40.5"/>
    <circle class="dot" cx="37" cy="35" r="5.4"/>
  </g>
  <g class="glyphs" aria-hidden="true">
    <path d="{c_path}"/>
    <circle cx="106" cy="40" r="11"/>
    <path d="M 126 29 V 51 M 126 38 A 9 9 0 0 1 144 38 V 51"/>
    <path d="M 156 19.5 V 44.5 A 6.5 6.5 0 0 0 162.5 51 H 164 M 151 29.5 H 162.5"/>
    <path d="{e_path}"/>
    <path d="M 200.5 29.5 L 216.5 51 M 216.5 29.5 L 200.5 51"/>
    <path d="M 228 19.5 V 44.5 A 6.5 6.5 0 0 0 234.5 51 H 236 M 223 29.5 H 234.5"/>
    <path d="M 246 17 V 51"/>
    <path d="M 256.5 29.5 V 51"/>
    <path d="M 277 17 H 275.5 A 6.5 6.5 0 0 0 269 23.5 V 51 M 264 29.5 H 275"/>
    <path d="M 287 19.5 V 44.5 A 6.5 6.5 0 0 0 293.5 51 H 295 M 282 29.5 H 293.5"/>
  </g>
  <circle class="idot" cx="256.5" cy="19.5" r="2.6" aria-hidden="true"/>
</svg>
"""


def _load_verdict_rows(results_data: dict) -> list[dict]:
    by_label = {row["label"]: row for row in results_data["results"]}
    rows = []
    for key, title, source_sub, tone in VERDICT_SPECS:
        if key not in by_label:
            raise KeyError(f"results.json missing required row: {key!r}")
        item = by_label[key]
        rows.append(
            {
                "title": title,
                "subtitle": f"{source_sub} · {int(item['questions'])} questions",
                "lift": float(item["lift_points"]),
                "ci_low": float(item["lift_ci_points"][0]),
                "ci_high": float(item["lift_ci_points"][1]),
                "verdict": str(item["verdict"]),
                "tone": tone,
            }
        )
    return rows


def render_verdicts(theme: Theme, results_data: dict) -> str:
    """Render frameless 3-row forest plot SVG (viewBox 0 0 880 304)."""
    rows = _load_verdict_rows(results_data)

    x_min, x_max = 336.0, 686.0
    v_min, v_max = -20.0, 45.0

    def sx(val: float) -> float:
        return x_min + (val - v_min) / (v_max - v_min) * (x_max - x_min)

    x_zero = sx(0.0)
    tone_color = {
        "gain": theme.gain,
        "neutral": theme.neutral,
        "loss": theme.loss,
    }

    row_ys = (94, 162, 230)
    row_blocks: list[str] = []
    for idx, (row, cy) in enumerate(zip(rows, row_ys)):
        delay = 0.12 + idx * 0.38
        color = tone_color[row["tone"]]
        px = sx(row["lift"])
        x_lo = sx(row["ci_low"])
        x_hi = sx(row["ci_high"])
        lift_txt = _fmt_signed(row["lift"])
        ci_txt = f"[{_fmt_signed(row['ci_low'])}, {_fmt_signed(row['ci_high'])}]"
        title_esc = html.escape(row["title"])
        sub_esc = html.escape(row["subtitle"])
        verdict_esc = html.escape(row["verdict"])

        sep_line = (
            f'  <line class="sep" x1="12" y1="{cy - 34}" x2="868" y2="{cy - 34}"/>\n'
            if idx > 0
            else ""
        )
        row_blocks.append(
            f"""{sep_line}  <g class="row" style="animation-delay:{delay:.2f}s">
    <text class="title" x="12" y="{cy - 4}">{title_esc}</text>
    <text class="sub" x="12" y="{cy + 16}">{sub_esc}</text>
    <line class="ci" x1="{px:.1f}" y1="{cy}" x2="{x_lo:.1f}" y2="{cy}" stroke="{color}" pathLength="1" style="animation-delay:{delay + 0.16:.2f}s"/>
    <line class="ci" x1="{px:.1f}" y1="{cy}" x2="{x_hi:.1f}" y2="{cy}" stroke="{color}" pathLength="1" style="animation-delay:{delay + 0.16:.2f}s"/>
    <line class="cap" x1="{x_lo:.1f}" y1="{cy - 5.5:.1f}" x2="{x_lo:.1f}" y2="{cy + 5.5:.1f}" stroke="{color}" style="animation-delay:{delay + 0.34:.2f}s"/>
    <line class="cap" x1="{x_hi:.1f}" y1="{cy - 5.5:.1f}" x2="{x_hi:.1f}" y2="{cy + 5.5:.1f}" stroke="{color}" style="animation-delay:{delay + 0.34:.2f}s"/>
    <circle class="dot" cx="{px:.1f}" cy="{cy}" r="5.5" fill="{color}" style="transform-origin:{px:.1f}px {cy}px;animation-delay:{delay + 0.04:.2f}s"/>
    <text class="lift" x="774" y="{cy - 1}" text-anchor="end" fill="{color}" style="animation-delay:{delay + 0.24:.2f}s">{lift_txt}</text>
    <text class="ci-txt" x="774" y="{cy + 16}" text-anchor="end" style="animation-delay:{delay + 0.30:.2f}s">{ci_txt}</text>
    <text class="verdict" x="868" y="{cy + 4}" text-anchor="end" fill="{color}" style="animation-delay:{delay + 0.30:.2f}s">{verdict_esc}</text>
  </g>"""
        )

    ticks = []
    for tv in (-20, 0, 20, 40):
        tx = sx(float(tv))
        label = "0" if tv == 0 else f"{tv:+d}"
        cls = "tick tick-zero" if tv == 0 else "tick"
        ticks.append(f'  <text class="{cls}" x="{tx:.1f}" y="286" text-anchor="middle">{label}</text>')

    aria = (
        "Three context changes, three verdicts. "
        + " ".join(
            f"{r['title']}: {_fmt_signed(r['lift'])} points, {r['verdict']}."
            for r in rows
        )
    )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 304" width="880" height="304" role="img" aria-label="{html.escape(aria)}">
  <style>
    .hdr {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-size: 11px; font-weight: 600; letter-spacing: 0.08em; fill: {theme.muted}; }}
    .title {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-size: 14.5px; font-weight: 600; fill: {theme.fg}; }}
    .sub {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-size: 12px; fill: {theme.muted}; }}
    .ci-txt {{ font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 10.5px; fill: {theme.muted}; animation: v-fade 0.24s ease-out backwards; }}
    .lift {{ font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 17px; font-weight: 700; animation: v-fade 0.26s ease-out backwards; }}
    .verdict {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; font-size: 11.5px; font-weight: 700; letter-spacing: 0.06em; animation: v-fade 0.26s ease-out backwards; }}
    .tick {{ font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 11px; fill: {theme.muted}; }}
    .tick-zero {{ fill: {theme.fg}; font-weight: 600; }}
    .axis {{ stroke: {theme.rule}; stroke-width: 1; }}
    .sep {{ stroke: {theme.rule}; stroke-width: 1; opacity: 0.55; }}
    .zero {{ stroke: {theme.muted}; stroke-width: 1.5; stroke-dasharray: 3 4; opacity: 0.7; }}
    .row {{ animation: v-fade 0.28s ease-out backwards; }}
    .ci {{ stroke-width: 2.8; stroke-linecap: round; fill: none; stroke-dasharray: 1; stroke-dashoffset: 0; animation: v-draw 0.34s cubic-bezier(0.22, 1, 0.36, 1) backwards; }}
    .cap {{ stroke-width: 2.2; stroke-linecap: round; animation: v-fade 0.22s ease-out backwards; }}
    .dot {{ animation: v-pop 0.36s cubic-bezier(0.34, 1.56, 0.64, 1) backwards; }}
    @keyframes v-pop {{ 0% {{ transform: scale(0); opacity: 0; }} 75% {{ transform: scale(1.18); opacity: 1; }} 100% {{ transform: scale(1); opacity: 1; }} }}
    @keyframes v-draw {{ from {{ stroke-dashoffset: 1; }} to {{ stroke-dashoffset: 0; }} }}
    @keyframes v-fade {{ from {{ opacity: 0; }} to {{ opacity: 1; }} }}
    @media (prefers-reduced-motion: reduce) {{ * {{ animation: none !important; }} }}
  </style>
  <text class="hdr" x="12" y="26">CONTEXT CHANGE</text>
  <text class="hdr" x="336" y="26">ACCURACY LIFT, POINTS, 95% INTERVAL</text>
  <text class="hdr" x="868" y="26" text-anchor="end">VERDICT</text>
  <line class="axis" x1="12" y1="42" x2="868" y2="42"/>
  <line class="zero" x1="{x_zero:.1f}" y1="46" x2="{x_zero:.1f}" y2="264"/>
{chr(10).join(row_blocks)}
  <line class="axis" x1="12" y1="264" x2="868" y2="264"/>
{chr(10).join(ticks)}
</svg>
"""


def generate_all(results_path: pathlib.Path = RESULTS_JSON) -> dict[str, str]:
    data = json.loads(results_path.read_text(encoding="utf-8"))
    return {
        "wordmark-dark.svg": render_wordmark(DARK),
        "wordmark-light.svg": render_wordmark(LIGHT),
        "verdicts-dark.svg": render_verdicts(DARK, data),
        "verdicts-light.svg": render_verdicts(LIGHT, data),
    }


def main() -> int:
    ASSETS.mkdir(parents=True, exist_ok=True)
    rendered = generate_all()
    for name, content in rendered.items():
        target = ASSETS / name
        target.write_text(content, encoding="utf-8")
        print(f"wrote {target.relative_to(ROOT)} ({len(content.encode('utf-8'))} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
