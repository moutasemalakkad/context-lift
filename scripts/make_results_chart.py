# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Draw the README's results forest plot from docs/assets/results.json.

    python scripts/make_results_chart.py        # or: make results-chart

Writes two files, light and dark, because a white chart looks broken in
GitHub's dark theme and GitHub picks between them with `prefers-color-scheme`.

Why a script and not a drawing: every figure this project ships has to be
produced by something a person can re-run and point at. A chart is figures.
`tests/test_results_chart.py` regenerates both files and fails if the
committed ones have gone stale, so the picture cannot drift from the data.

Plain SVG by hand, no plotting library. A six-row diverging forest plot does
not justify a dependency, and hand-written SVG is diffable in review.
"""
from __future__ import annotations

import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "docs" / "assets" / "results.json"

# Geometry in SVG user units (CSS pixels at width=100%).
WIDTH = 900
PAD_L = 24         # card inner left padding
BAR_X = 330        # left edge of the diverging forest-plot area
BAR_W = 354        # plot width (-20 to +50 points)
NUM_X = 768        # right-aligned numeric lift + CI column (never collides with whiskers)
VERDICT_X = 784    # left-aligned verdict + p-value column
ROW_H = 48
DIVIDER_GAP = 14   # subtle breathing room between proven gains and null/loss rows
HEADER_H = 44      # card micro-header bar above axis labels
TOP = HEADER_H + 30  # room for the axis labels above the first row
BOT = 34           # room for the footnote inside the card bottom
BAR_H = 10         # translucent directional mass behind each point + whisker
AXIS_MIN = -20.0   # must cover the widest negative interval (-17.0 on Toxicology)
AXIS_MAX = 50.0    # must cover the widest positive interval (+43.6 on BIRD 3-db)
TICKS = (-20, -10, 0, 10, 20, 30, 40, 50)

THEMES = {
    "light": dict(
        fg="#1f2328",
        dim="#59636e",
        grid="#e6ebf0",
        zero="#8c959f",
        card_bg="#ffffff",
        card_border="#d0d7de",
        header_rule="#e6ebf0",
        good="#1a7f37",
        weak="#6e7781",
        loss="#cf222e",
        rule="#d1d9e0",
    ),
    "dark": dict(
        fg="#f0f6fc",
        dim="#9198a1",
        grid="#21262d",
        zero="#6e7681",
        card_bg="#0d1117",
        card_border="#30363d",
        header_rule="#21262d",
        good="#3fb950",
        weak="#8b949e",
        loss="#f85149",
        rule="#3d444d",
    ),
}


def _x(points: float) -> float:
    """Points of accuracy lift to an x coordinate along [AXIS_MIN, AXIS_MAX]."""
    clamped = min(max(points, AXIS_MIN), AXIS_MAX)
    return BAR_X + BAR_W * (clamped - AXIS_MIN) / (AXIS_MAX - AXIS_MIN)


def _p(value: float) -> str:
    """A p-value a person reads, not a float repr. 0.004425 -> p=0.0044."""
    if value < 0.0001:
        return "p<0.0001"
    return f"p={value:.4f}"


def _signed(points: float) -> str:
    if points > 0:
        return f"+{points:.1f}"
    if points < 0:
        return f"{points:.1f}"
    return "0.0"


def _tick_label(tick: int) -> str:
    if tick > 0:
        return f"+{tick}"
    return str(tick)


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _subtitle(row: dict) -> str:
    note = (row.get("direction_note") or "").lower()
    if "the blob" in note:
        detail = "selection vs full blob"
    elif row["written_by"] == "people":
        detail = "written by a person"
    else:
        detail = "read by a machine"
    return f'{row["questions"]} questions, {detail}'


def _colour_for(verdict: str, palette: dict[str, str]) -> str:
    if verdict == "REAL GAIN":
        return palette["good"]
    if verdict == "REAL LOSS":
        return palette["loss"]
    return palette["weak"]


def draw(results: list[dict], theme: str) -> str:
    """The whole diverging forest plot as one SVG string."""
    c = THEMES[theme]
    divider_idx: int | None = None
    for idx in range(1, len(results)):
        prev_gain = results[idx - 1]["verdict"] == "REAL GAIN"
        curr_gain = results[idx]["verdict"] == "REAL GAIN"
        if prev_gain and not curr_gain:
            divider_idx = idx
            break

    extra = DIVIDER_GAP if divider_idx is not None else 0
    plot_bottom = TOP + ROW_H * len(results) + extra - 10
    height = TOP + ROW_H * len(results) + extra + BOT
    font = ("-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, "
            "Arial, sans-serif")
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" '
        f'height="{height}" viewBox="0 0 {WIDTH} {height}" '
        f'font-family="{font}" role="img" '
        f'aria-label="Accuracy lift across {len(results)} measured runs, '
        f'showing proven gains, null BI exports, and retrieval losses.">',
        f'<rect x="1" y="1" width="{WIDTH - 2}" height="{height - 2}" rx="12" '
        f'fill="{c["card_bg"]}" stroke="{c["card_border"]}" stroke-width="1"/>',
        f'<text x="{PAD_L}" y="27" fill="{c["dim"]}" font-size="10.5" font-weight="600" '
        f'letter-spacing="0.07em" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace">'
        f'MEASURED ACCURACY LIFT · COMMITTED RUNS · 95% PAIRED TANGO CI</text>',
        f'<text x="{WIDTH - PAD_L}" y="27" fill="{c["dim"]}" font-size="10.5" '
        f'text-anchor="end" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace">'
        f'per-question percentage points</text>',
        f'<line x1="{PAD_L}" y1="{HEADER_H - 4}" x2="{WIDTH - PAD_L}" '
        f'y2="{HEADER_H - 4}" stroke="{c["header_rule"]}" stroke-width="1"/>',
    ]

    # Vertical gridlines and axis labels above the plot area.
    for tick in TICKS:
        x = _x(tick)
        is_zero = tick == 0
        stroke = c["zero"] if is_zero else c["grid"]
        sw = "1.5" if is_zero else "1"
        out.append(
            f'<line x1="{x:.1f}" y1="{TOP - 8}" x2="{x:.1f}" '
            f'y2="{plot_bottom}" stroke="{stroke}" stroke-width="{sw}"/>'
        )
        weight = ' font-weight="600"' if is_zero else ""
        label_fill = c["fg"] if is_zero else c["dim"]
        out.append(
            f'<text x="{x:.1f}" y="{TOP - 14}" fill="{label_fill}" '
            f'font-size="11"{weight} text-anchor="middle">'
            f'{_tick_label(tick)}</text>'
        )

    x_zero = _x(0.0)
    for i, row in enumerate(results):
        offset = DIVIDER_GAP if (divider_idx is not None and i >= divider_idx) else 0
        if divider_idx is not None and i == divider_idx:
            div_y = TOP + i * ROW_H + DIVIDER_GAP / 2 - 4
            out.append(
                f'<line x1="{PAD_L}" y1="{div_y:.1f}" x2="{WIDTH - PAD_L}" '
                f'y2="{div_y:.1f}" stroke="{c["rule"]}" stroke-width="1" '
                f'stroke-dasharray="3 3"/>'
            )

        y = TOP + i * ROW_H + offset
        mid = y + 14.0
        verdict = row["verdict"]
        colour = _colour_for(verdict, c)

        # Column 1: label and question count / source type.
        out.append(
            f'<text x="{PAD_L}" y="{mid + 1:.1f}" fill="{c["fg"]}" '
            f'font-size="12.5" font-weight="500">{_esc(row["label"])}</text>'
        )
        out.append(
            f'<text x="{PAD_L}" y="{mid + 16:.1f}" fill="{c["dim"]}" '
            f'font-size="10.5">{_esc(_subtitle(row))}</text>'
        )

        # Column 2: diverging bar from 0, 95% confidence whisker, and point dot.
        xv = _x(row["lift_points"])
        bar_left = min(x_zero, xv)
        bar_w = max(abs(xv - x_zero), 2.0)
        bar_opacity = "0.28" if verdict in ("REAL GAIN", "REAL LOSS") else "0.22"
        out.append(
            f'<rect x="{bar_left:.1f}" y="{mid - BAR_H / 2:.1f}" '
            f'width="{bar_w:.1f}" height="{BAR_H}" rx="2" fill="{colour}" '
            f'opacity="{bar_opacity}"/>'
        )

        interval = row["lift_ci_points"]
        if interval:
            lo, hi = (_x(v) for v in interval)
            out.append(
                f'<line x1="{lo:.1f}" y1="{mid:.1f}" x2="{hi:.1f}" '
                f'y2="{mid:.1f}" stroke="{colour}" stroke-width="2" '
                f'stroke-linecap="round"/>'
            )
            for cap_x in (lo, hi):
                out.append(
                    f'<line x1="{cap_x:.1f}" y1="{mid - 4.5:.1f}" '
                    f'x2="{cap_x:.1f}" y2="{mid + 4.5:.1f}" '
                    f'stroke="{colour}" stroke-width="1.8" '
                    f'stroke-linecap="round"/>'
                )

        out.append(
            f'<circle cx="{xv:.1f}" cy="{mid:.1f}" r="4.2" fill="{colour}"/>'
        )

        # Column 3: right-aligned numeric lift and 95% CI outside the plot area.
        value = _signed(row["lift_points"])
        out.append(
            f'<text x="{NUM_X}" y="{mid + 1:.1f}" fill="{colour}" '
            f'font-size="13" font-weight="700" text-anchor="end">'
            f'{value}</text>'
        )
        if interval:
            ci_text = f"[{_signed(interval[0])}, {_signed(interval[1])}]"
            out.append(
                f'<text x="{NUM_X}" y="{mid + 15:.1f}" fill="{c["dim"]}" '
                f'font-size="9.5" text-anchor="end">{ci_text}</text>'
            )

        # Column 4: verdict word and per-question McNemar p-value.
        out.append(
            f'<text x="{VERDICT_X}" y="{mid + 1:.1f}" fill="{colour}" '
            f'font-size="11" font-weight="700">{verdict}</text>'
        )
        out.append(
            f'<text x="{VERDICT_X}" y="{mid + 15:.1f}" fill="{c["dim"]}" '
            f'font-size="10">{_p(row["mcnemar_p"])}</text>'
        )

    foot = (
        "Per-question lift in points with 95% paired score intervals (Tango). "
        "Negative arm-vs-arm rows show the full blob outperforming selection."
    )
    out.append(
        f'<text x="{PAD_L}" y="{height - 14}" fill="{c["dim"]}" '
        f'font-size="10">{foot}</text>'
    )
    out.append("</svg>")
    return "\n".join(out) + "\n"


def shown(results: list[dict]) -> list[dict]:
    """The rows the README draws. A row set `show_in_readme: false` stays in
    results.json and stays verified by the tests: the finding is kept and
    checked, it is just argued in docs/CASE_STUDY.md instead of on the front
    page."""
    return [r for r in results if r.get("show_in_readme", True)]


def main() -> int:
    results = shown(json.loads(DATA.read_text())["results"])
    for theme in THEMES:
        path = DATA.parent / f"results-{theme}.svg"
        path.write_text(draw(results, theme))
        print(f"wrote {path.relative_to(ROOT)} "
              f"({path.stat().st_size} bytes, {len(results)} results)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
