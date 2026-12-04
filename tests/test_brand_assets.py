# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Parity and safety checks for the frameless brand SVGs."""
from __future__ import annotations

import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
ASSETS = ROOT / "docs" / "assets"
sys.path.insert(0, str(ROOT / "scripts"))

import make_brand_assets as brand  # noqa: E402


def test_brand_svgs_match_generator_byte_for_byte():
    expected = brand.generate_all()
    for filename, content in expected.items():
        path = ASSETS / filename
        assert path.is_file(), f"missing generated brand SVG: {path}"
        assert path.read_text(encoding="utf-8") == content, (
            f"{filename} drifted from scripts/make_brand_assets.py; re-run it"
        )


def test_verdicts_svg_matches_results_json():
    data = json.loads((ASSETS / "results.json").read_text(encoding="utf-8"))
    by_label = {r["label"]: r for r in data["results"]}
    svg = (ASSETS / "verdicts-dark.svg").read_text(encoding="utf-8")

    for key, _title, _sub, _tone in brand.VERDICT_SPECS:
        row = by_label[key]
        lift = f"{float(row['lift_points']):+.1f}"
        ci_lo = f"{float(row['lift_ci_points'][0]):+.1f}"
        ci_hi = f"{float(row['lift_ci_points'][1]):+.1f}"
        assert lift in svg, f"verdicts-dark.svg missing lift {lift} for {key}"
        assert f"[{ci_lo}, {ci_hi}]" in svg, f"verdicts-dark.svg missing CI [{ci_lo}, {ci_hi}]"
        assert f"{int(row['questions'])} questions" in svg, f"missing question count for {key}"
        assert row["verdict"] in svg, f"missing verdict {row['verdict']} for {key}"


def test_brand_svgs_are_safe_text_free_wordmark_and_reduced_motion():
    for filename in (
        "wordmark-dark.svg",
        "wordmark-light.svg",
        "verdicts-dark.svg",
        "verdicts-light.svg",
    ):
        text = (ASSETS / filename).read_text(encoding="utf-8")
        low = text.lower()
        assert "<script" not in low, f"{filename} contains <script"
        assert "@import" not in low, f"{filename} contains @import"
        assert "href=" not in low, f"{filename} contains href="
        assert "\u2014" not in text, f"{filename} contains em-dash"
        assert "\u2013" not in text, f"{filename} contains en-dash"
        assert "prefers-reduced-motion" in text, f"{filename} missing reduced-motion rule"
        if filename.startswith("wordmark-"):
            assert "<text" not in low, f"{filename} must not contain <text> elements"
