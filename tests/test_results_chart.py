# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""The README's results chart, checked against the data it claims to draw.

Two rules, both of which a chart can break silently:

1. **Every figure names a committed source.** A number that lives only in a
   document cannot be checked, and "how was that computed" has no answer.
2. **One level per figure.** A per-ANSWER lift and a per-QUESTION p-value
   describe different denominators. Three answers to one question are not
   three independent facts, so the intervals differ and the two cannot share
   a line.

So every row in results.json names a source and a level, and this file
re-reads that source and compares. The chart cannot drift from the data
without going red.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "docs" / "assets" / "results.json"


def _chart():
    spec = importlib.util.spec_from_file_location(
        "make_results_chart", ROOT / "scripts" / "make_results_chart.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bird_example():
    spec = importlib.util.spec_from_file_location(
        "bird_run_chart_check", ROOT / "examples" / "bird" / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def payload() -> dict:
    return json.loads(DATA.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def results(payload: dict) -> list[dict]:
    return payload["results"]


def _row(results: list[dict], needle: str) -> dict:
    matches = [r for r in results if needle in r["label"]]
    assert len(matches) == 1, f"{needle!r} matches {len(matches)} rows"
    return matches[0]


def _extract_question_counts_from_source(row: dict) -> tuple[int, int, int]:
    """Read (fixed_c, broke_b, total_n) at the question level from row['source']."""
    raw_source = row["source"]
    section = ""
    if ":" in raw_source:
        head, tail = raw_source.split(":", 1)
        source = head.strip().split(" ")[0]
        section = tail.strip()
    else:
        source = raw_source.split(" ")[0]
    path = ROOT / source

    if source == "examples/bird/run.py":
        example = _bird_example()
        without = example.score(example.load(example.ROUNDS[0][1]))
        with_context = example.score(example.load(example.ROUNDS[-1][1]))
        measured = example.ablate(without, with_context)
        return measured.mcnemar.c, measured.mcnemar.b, measured.n_paired

    if path.suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        n = data.get("targeted_questions") or data["paired_questions"]
        return int(data["question_fixed"]), int(data["question_broke"]), int(n)

    if path.suffix == ".txt":
        text = path.read_text(encoding="utf-8")
        if section and f"=== {section} ===" in text:
            block = text.split(f"=== {section} ===", 1)[1].split("===================", 1)[0]
            q_section = block.split("each question counted once", 1)[1].split(
                "each answer counted separately", 1)[0]
            match = re.search(r"fixed (\d+) / broke (\d+) of (\d+) questions", q_section)
            assert match, f"no question fixed/broke counts in section {section!r} of {path}"
            return int(match.group(1)), int(match.group(2)), int(match.group(3))

        if "POOLED, 3 databases" in text:
            block = text.split("POOLED, 3 databases", 1)[1]
            q_section = block.split("each question counted once", 1)[1].split(
                "each answer counted separately", 1)[0]
            match = re.search(r"fixed (\d+) / broke (\d+) of (\d+) questions", q_section)
            assert match, f"no pooled question fixed/broke counts in {path}"
            return int(match.group(1)), int(match.group(2)), int(match.group(3))

        match = re.search(
            r"(\d+) fixed, (\d+) broke, of (\d+) on the held-out questions", text)
        assert match, f"no held-out question fixed/broke counts in {path}"
        return int(match.group(1)), int(match.group(2)), int(match.group(3))

    raise AssertionError(f"unsupported source format for {row['label']!r}: {source}")


def test_every_row_names_a_source_file_that_exists(results):
    """A row whose source cannot be opened is a number nobody can check."""
    for row in results:
        path = row["source"].split(":")[0].split(" ")[0]
        assert (ROOT / path).exists(), (
            f"{row['label']}: source {path} does not exist")
        assert (ROOT / row["pinned_by"]).exists(), (
            f"{row['label']}: pinned_by {row['pinned_by']} does not exist")


def test_the_bird_row_matches_the_readme_headline_block(results):
    """Row 1 is the block `tests/test_readme_numbers.py` recomputes from the
    committed predictions, so agreeing with that block is agreeing with a
    live scoring run."""
    row = _row(results, "3 databases")
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    block = re.search(r"<!-- headline:example-bird -->\n```\n(.*?)```",
                      text, re.S)
    assert block, "README has no headline block to compare against"
    body = block.group(1)
    assert f"{row['without_percent']}%" in body
    assert f"{row['with_percent']}%" in body
    assert f"+{row['lift_points']}%" in body
    assert f"{row['mcnemar_p']}" in body
    assert f"on {row['questions']} questions" in body
    assert row["verdict"] in body


def test_the_enterprise_row_is_the_per_question_figure(results):
    """`answer_lift_points` is 19.5 and `question_lift_points` is 18.5; the
    chart must use the question-level trio throughout, because that is the
    number the tool tells a user to quote."""
    row = _row(results, "11 databases")
    source = json.loads((ROOT / "examples" / "bird"
                         / "enterprise_result.json").read_text(encoding="utf-8"))
    assert row["lift_points"] == source["question_lift_points"]
    assert row["lift_ci_points"] == source["question_lift_ci_points"]
    assert row["mcnemar_p"] == source["question_mcnemar_p"]
    assert row["questions"] == source["targeted_questions"]
    assert row["verdict"] == source["verdict"]
    assert row["level"] == "question"
    assert row["lift_points"] != source["answer_lift_points"]


def test_the_warehouse_row_matches_the_committed_run_and_label(results):
    """BEAVER's committed +10.1 per-question gain came from verified-query
    worked examples, NOT hand-written rules (which scored -0.7). It must also
    quote the question-level lift (10.1), not the answer-level lift (9.7)."""
    row = _row(results, "97-table warehouse")
    source = json.loads((ROOT / "examples" / "beaver"
                         / "result.json").read_text(encoding="utf-8"))
    assert "verified-query" in row["label"].lower()
    assert "rules written by hand" not in row["label"].lower()
    assert row["questions"] == source["paired_questions"]
    assert row["without_percent"] is None
    assert row["with_percent"] is None
    assert row["lift_points"] == source["question_lift_points"]
    assert row["lift_points"] != source["answer_lift_points"]
    assert row["lift_ci_points"] == source["lift_ci_points"]
    assert row["mcnemar_p"] == source["mcnemar_p"]
    assert row["verdict"] == source["verdict"]
    assert row["level"] == "question"


def test_the_undescribed_bi_model_row_matches_the_round_output(results):
    """Not drawn in the README, still checked here. It is the measurement
    behind the answer to "can't you just read my BI tool?", and carries the
    2022 legacy schema mismatch caveat."""
    row = _row(results, "no written descriptions")
    text = (ROOT / row["source"]).read_text(encoding="utf-8")
    assert f"+{row['lift_points']} points" in text
    assert f"p = {row['mcnemar_p']}" in text
    assert f"{row['questions']} questions" in text
    assert row["verdict"] in text
    assert row["verdict"] == "NOT PROVEN", (
        "if a rerun ever proves this, the README's argument changes and this "
        "test should be the thing that makes someone say so out loud")
    assert "orders.id" in row.get("caveat", "")
    assert "order_id" in row.get("caveat", "")


def test_the_committed_svgs_are_what_the_script_produces(results):
    """Regenerating is one command, so a stale picture is nobody's excuse:
    run `make results-chart`."""
    chart = _chart()
    for theme in ("light", "dark"):
        path = DATA.parent / f"results-{theme}.svg"
        assert path.read_text(encoding="utf-8") == chart.draw(chart.shown(results), theme), (
            f"{path.name} is stale; run `make results-chart`")


def test_a_hidden_row_is_still_verified(results):
    """`show_in_readme: false` decides what gets DRAWN, nothing else. Every
    row here is still read back against its source by the tests above, so
    taking a finding off the front page cannot quietly stop checking it."""
    chart = _chart()
    drawn = {r["label"] for r in chart.shown(results)}
    hidden = [r for r in results if r["label"] not in drawn]
    assert hidden, ("no row is hidden any more; if that is deliberate, "
                    "delete this test; if not, a finding was dropped")
    for row in hidden:
        assert row["source"] and row["pinned_by"], (
            f"{row['label']} is hidden AND unsourced, which is how a finding disappears")


def test_every_interval_is_the_paired_score_interval_of_its_counts(results):
    """Every drawn or hidden interval is the one `ablate` prints for the
    row's own question-level counts: the paired score interval (Tango, with
    a continuity correction), not the unadjusted Wald interval v0.1.0
    printed, which covers well under 95% at these sizes. Recomputed here from
    each committed source, so the chart cannot drift back to the old method
    or away from its counts."""
    from context_lift.metrics import paired_difference_interval

    checked = 0
    for row in results:
        if not row.get("lift_ci_points") or row["level"] != "question":
            continue
        c, b, n = _extract_question_counts_from_source(row)
        low, high = paired_difference_interval(b, c, n)
        assert row["lift_ci_points"] == [round(low * 100, 1), round(high * 100, 1)], (
            f"{row['label']}: {row['lift_ci_points']} is not the paired score "
            f"interval of {c} fixed / {b} broke of {n}")
        checked += 1
    assert checked >= 5, f"only {checked} interval(s) were checked"


def test_the_axis_covers_every_interval_it_draws(results):
    """A whisker wider than the axis gets silently clipped, and the chart then
    reads as if that interval stopped at the edge. This happened at
    AXIS_MAX=35 with an interval reaching +49.8."""
    chart = _chart()
    intervals = [r["lift_ci_points"] for r in chart.shown(results) if r["lift_ci_points"]]
    widest = max((iv[1] for iv in intervals), default=0)
    lowest = min((iv[0] for iv in intervals), default=0)
    assert widest <= chart.AXIS_MAX, (
        f"an interval reaches +{widest} but the axis stops at "
        f"+{chart.AXIS_MAX}, so it is drawn clipped")
    assert lowest >= chart.AXIS_MIN, (
        f"an interval reaches {lowest} but the axis starts at "
        f"{chart.AXIS_MIN}, so it is drawn clipped")


def test_rows_sourced_from_an_evidence_file_match_that_file(results):
    """Check every docs/evidence/*.txt row against its committed ablation
    output at the per-question level: fixed/broke counts, per-question lift
    100*(c - b)/n, and per-question McNemar p-value."""
    checked = 0
    for row in results:
        path = row["source"].split(":")[0].split(" ")[0]
        if not path.startswith("docs/evidence/") or not path.endswith(".txt"):
            continue
        body = (ROOT / path).read_text(encoding="utf-8")
        c, b, n = _extract_question_counts_from_source(row)
        expected_lift = 100.0 * (c - b) / n
        assert row["questions"] == n
        assert abs(row["lift_points"] - expected_lift) < 0.15, (
            f"{row['label']}: lift_points={row['lift_points']} does not match "
            f"question-level 100*({c} - {b})/{n} = {expected_lift:.2f} in {path}")
        assert f"p = {row['mcnemar_p']:.4f}" in body, (
            f"{row['label']}: p = {row['mcnemar_p']} is not in {path}")
        checked += 1
    assert checked >= 2, (
        f"only {checked} row(s) were checked against an evidence file, so "
        f"this test is passing on almost nothing")


def test_an_arm_against_arm_row_says_which_way_it_points(results):
    """`without` and `with` normally mean no-context and context. Two rows
    compare two context arms instead, where a negative lift means the arm
    named second lost. Without that note on the row, the sign is unreadable
    and a reader would take a negative lift to mean context hurt."""
    for row in results:
        if row["source"].startswith("docs/evidence/"):
            note = row.get("direction_note", "")
            assert "without =" in note and "with =" in note, (
                f"{row['label']}: no direction_note saying what the two arms "
                f"are, so the sign of {row['lift_points']} is ambiguous")


# ---------------------------------------------------------------------------
# every row's level, not just the one row that had the bug

def test_every_row_declares_a_level_and_it_is_one_of_two_values(results):
    """Every row must declare whether its figures are per-question or
    per-answer."""
    for row in results:
        assert "level" in row, f"{row['label']!r} declares no level"
        assert row["level"] in ("question", "answer"), row["level"]


def test_every_question_level_row_lift_matches_fixed_minus_broke_over_n(results):
    """Guard against level mixing across ALL question-level rows.

    Three rows (beaver, blob-vs-selection, repaired-literals) previously mixed
    an answer-level point lift with a question-level 95% CI and McNemar
    p-value, while passing the older test that only checked p-values. Checking
    abs(lift_points - 100*(c - b)/n) < 0.15 against every row's committed
    source guarantees level mixing cannot pass CI again.
    """
    question_rows = [r for r in results if r["level"] == "question"]
    assert len(question_rows) >= 6

    for row in question_rows:
        c, b, n = _extract_question_counts_from_source(row)
        assert row["questions"] == n, (
            f"{row['label']!r}: questions={row['questions']} != source n={n}")
        expected = 100.0 * (c - b) / n
        assert abs(row["lift_points"] - expected) < 0.15, (
            f"{row['label']!r}: lift_points={row['lift_points']} disagrees "
            f"with question-level 100*({c} - {b})/{n} = {expected:.2f} "
            f"(level mixing detected)")


def test_a_row_quoting_a_two_denominator_evidence_file_quotes_the_question_half(results):
    """The ablation output prints BOTH denominators, one under "each question
    counted once - the number to defend" and one under "each answer counted
    separately - optimistic". A row is only allowed to carry the first.

    This reads the source file and checks both the per-question p-value AND
    that lift_points matches the per-question 100*(c - b)/n.
    """
    checked = 0
    for row in results:
        source = row.get("source", "")
        path = ROOT / source.split(":")[0].split(" ")[0]
        if not path.is_file() or path.suffix != ".txt":
            continue
        text = path.read_text(encoding="utf-8")
        if "each answer counted separately" not in text:
            continue        # a one-repetition run: the two levels coincide

        p = row.get("mcnemar_p")
        if p is None:
            continue

        per_question, per_answer = [], []
        for block in text.split("each question counted once")[1:]:
            head, _, tail = block.partition("each answer counted separately")
            per_question += re.findall(r"p = ([\d.]+)", head)
            per_answer += re.findall(r"p = ([\d.]+)", tail.split("=====")[0])

        printed = f"{p:.4f}"
        assert printed in per_question, (
            f"{row['label']!r} quotes p = {printed}, which is not a "
            f"per-question p-value in {path.name}. Per-question values there: "
            f"{sorted(set(per_question))}")
        assert row["level"] == "question", (
            f"{row['label']!r} quotes a per-question p but is labelled "
            f"{row['level']!r}")
        c, b, n = _extract_question_counts_from_source(row)
        expected = 100.0 * (c - b) / n
        assert abs(row["lift_points"] - expected) < 0.15, (
            f"{row['label']!r} quotes lift_points={row['lift_points']}, "
            f"not question-level {expected:.2f}")
        checked += 1

    assert checked >= 2, (
        f"only {checked} row(s) were actually checked against a two-level "
        f"source, so this test is close to vacuous")


def test_results_json_carries_the_cr1_retraction_note(payload):
    """The corrupted -27.0% / -24.3% worked-examples figures and cost doubling
    must remain retracted in results.json until re-measured with fixed
    _cmd_classes."""
    retracted = payload.get("retracted", [])
    assert retracted, "results.json lost its retraction record"
    blob = json.dumps(payload)
    for token in ("_cmd_classes", "_lookups()", "matchedQuery", "PRED_ERROR",
                  "-27.0", "-24.3", "$0.0004"):
        assert token in blob, f"results.json retraction note missing {token!r}"


def test_the_social_card_is_the_size_github_accepts_and_draws_the_real_chart():
    """The link preview is the first thing anyone sees on X, LinkedIn or Slack,
    and it is the one artifact in this repository that no reader can check
    against a source. Three things are pinned: it is 1280x640 (the size GitHub
    crops anything else to), it draws the committed chart rather than typed-in
    numbers, and its PNG tEXt metadata carries the live SHA-256 of
    results-dark.svg and social-card.html so the PNG cannot drift silently."""
    import struct

    spec = importlib.util.spec_from_file_location(
        "make_social_card", ROOT / "scripts" / "make_social_card.py")
    social = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(social)

    card = ROOT / "docs" / "assets" / "social-card.png"
    page = (ROOT / "docs" / "assets" / "social-card.html").read_text(encoding="utf-8")

    assert "results-dark.svg" in page, (
        "the card stopped drawing the generated chart, which means its figures "
        "are no longer pinned to results.json by anything")
    assert not re.search(r"\+\d+\.\d", page), (
        "a figure was typed into the card; it has to come from the chart, "
        "because no test reads a PNG and a stale number here is invisible")

    raw = card.read_bytes()
    header = raw[:24]
    assert header[:8] == b"\x89PNG\r\n\x1a\n", "social-card.png is not a PNG"
    width, height = struct.unpack(">II", header[16:24])
    assert (width, height) == (1280, 640), (
        f"GitHub's social preview is 1280x640 and this is {width}x{height}; "
        f"re-run `make social-card`")
    assert card.stat().st_size < 1_000_000, "GitHub rejects a preview over 1 MB"

    stamped = social.read_stamp(raw)
    expected = social.source_digest()
    assert stamped == expected, (
        f"docs/assets/social-card.png is stale (stamped={stamped!r}, "
        f"expected={expected!r}); re-run `make social-card`")
