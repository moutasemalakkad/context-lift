# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""verdict.html in three bands, and the bugs the old page carried.

- Repetitions are told apart by predictions FILE, never by content hash, so
  a deterministic `generate --reps 3` keeps all three runs.
- Copy: "1 time" never "1 times", never "sealed and scored", "1 repetition"
  when a question was asked once, a defined `.grey` class, no literal
  backticks and no em or en dashes in prose, `context-write --note` shown in
  the Rounds table, and wide tables inside a sideways-scrolling container.
- Band 1 (summary) carries the word in plain English, safety, cost per
  correct answer and the holdout audit, with no test names and no "arm".
- Band 2 (steward view) carries the fixed and broken questions in words with
  the SQL folded, strict against tolerant scoring, and honest rule health.
- Band 3 (engineer forensics) folds away the statistics, SQL and rule
  diffs, timing and bytes.
- The page stays zero-script under the strict CSP.
"""
from __future__ import annotations

import csv
import json
import re
import sqlite3

import pytest

from context_lift.bundle import _cost_per_correct, collect, render
from context_lift.cli import main

CSP = ('<meta http-equiv="Content-Security-Policy" '
       'content="default-src \'none\'; style-src \'unsafe-inline\';">')
COLUMNS = ["id", "question", "gold_sql", "pred_sql"]


def _seed_db(tmp_path):
    path = tmp_path / "t.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE emp(name TEXT, age INT)")
    con.executemany("INSERT INTO emp VALUES (?, ?)", [("ann", 30), ("bob", 40)])
    con.commit()
    con.close()
    return str(path)


def _write_csv(path, rows, columns=COLUMNS):
    with open(path, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)
    return str(path)


def _arm(workspace, db, predictions, context=None, extra=()):
    argv = ["--workspace", str(workspace), "import", "--predictions", predictions]
    if context:
        argv += ["--context", context]
    assert main(argv) == 0
    assert main(["--workspace", str(workspace), "score", "--db", db, "--timeout", "60",
                 "--predictions", predictions, *extra]) == 0
    index = json.loads((workspace / "index.json").read_text())
    return [r for r in index["runs"] if r["command"] == "import"][-1]["run_id"]


def _two_arms(tmp_path, rules_text='- "staff" -> emp.name\n', extra=(), cand_rows=None):
    db = _seed_db(tmp_path)
    workspace = tmp_path / "ws"
    base = _write_csv(tmp_path / "base.csv", [
        ("q1", "Who works here?", "SELECT name FROM emp", "SELECT age FROM emp"),   # wrong
        ("q2", "How old is everyone?", "SELECT age FROM emp", "SELECT age FROM emp"),
        ("q3", "How many people?", "SELECT COUNT(*) FROM emp", "SELECT 1 FROM nope"),
    ])
    rules = tmp_path / "rules.md"
    rules.write_text(rules_text)
    cand = _write_csv(tmp_path / "cand.csv", cand_rows or [
        ("q1", "Who works here?", "SELECT name FROM emp", "SELECT name FROM emp"),  # fixed
        ("q2", "How old is everyone?", "SELECT age FROM emp", "SELECT name FROM emp"),  # broke
        ("q3", "How many people?", "SELECT COUNT(*) FROM emp", "SELECT 1 FROM nope"),
    ])
    base_run = _arm(workspace, db, base, extra=extra)
    cand_run = _arm(workspace, db, cand, str(rules), extra=extra)
    assert main(["--workspace", str(workspace), "pin", "baseline", base_run]) == 0
    assert main(["--workspace", str(workspace), "pin", "candidate", cand_run]) == 0
    return workspace


def _page(workspace) -> str:
    assert main(["--workspace", str(workspace), "bundle"]) == 0
    return (workspace / "verdict.html").read_text()


def _band(page: str, n: int) -> str:
    names = {1: "band 1: executive summary", 2: "band 2: steward view",
             3: "band 3: engineer forensics"}
    return page.split(f"<!-- {names[n]} -->", 1)[1].split(f"<!-- /band {n} -->", 1)[0]


def _prose_only(page: str) -> str:
    """The page minus code: <pre> and <code> blocks and the style sheet."""
    page = re.sub(r"<style>.*?</style>", "", page, flags=re.S)
    return re.sub(r"<pre[^>]*>.*?</pre>|<code>.*?</code>", "", page, flags=re.S)


# --- the rep dedupe crash ------------------------------------------------------

def test_three_identical_repetitions_survive_as_three(tmp_path, capsys):
    """`generate --reps 3` at temperature 0 writes three files with the same
    bytes. Keyed by content hash they folded into one run, so the page said
    one repetition (or refused a pairing of 3 against 1)."""
    db = _seed_db(tmp_path)
    workspace = tmp_path / "ws"
    questions = _write_csv(tmp_path / "q.csv", [
        ("q1", "Who works here?", "SELECT name FROM emp"),
        ("q2", "How old is everyone?", "SELECT age FROM emp"),
        ("q3", "How many people?", "SELECT COUNT(*) FROM emp")],
        columns=["id", "question", "gold_sql"])
    schema = tmp_path / "schema.txt"
    schema.write_text("CREATE TABLE emp(name TEXT, age INT)")
    rules = tmp_path / "rules.md"
    rules.write_text('- "staff" -> emp.name\n')
    W = ["--workspace", str(workspace)]
    for name, response, extra in (("base", "SELECT age FROM emp", []),
                                  ("cand", "SELECT name FROM emp", ["--context", str(rules)])):
        out = str(tmp_path / f"{name}.csv")
        assert main(W + ["generate", "--questions", questions, "--schema", str(schema),
                         "--out", out, "--reps", "3", "--backend", "echo",
                         "--echo-response", response] + extra) == 0
        reps = [tmp_path / f"{name}_rep{i}.csv" for i in (1, 2, 3)]
        assert len({path.read_bytes() for path in reps}) == 1, "the fixture needs identical reps"
        for path in reps:
            assert main(W + ["score", "--db", db, "--timeout", "60",
                             "--predictions", str(path)]) == 0
    # Re-scoring one file is a duplicate observation, not a fourth repetition.
    assert main(W + ["score", "--db", db, "--timeout", "60",
                     "--predictions", str(tmp_path / "cand_rep1.csv")]) == 0
    capsys.readouterr()

    page = _page(workspace)
    verdict = json.loads((workspace / "verdict.json").read_text())
    assert verdict["ablation"]["n_reps"] == 3
    assert len(verdict["baseline"]["score_runs"]) == 3
    assert len(verdict["candidate"]["score_runs"]) == 3
    assert "each asked <b>3 times</b> (3 repetitions)" in page


# --- copy, CSS and layout -------------------------------------------------------

def test_the_page_is_zero_script_under_the_strict_csp(tmp_path, capsys):
    page = _page(_two_arms(tmp_path))
    assert CSP in page
    assert "<script" not in page.lower()
    assert not re.search(r"\son[a-z]+\s*=", page), "no inline event handlers"
    assert "javascript:" not in page.lower()


def test_every_text_class_the_page_uses_is_defined(tmp_path, capsys):
    page = _page(_two_arms(tmp_path))
    style = page.split("<style>", 1)[1].split("</style>", 1)[0]
    used = set()
    for attr in re.findall(r"class=['\"]?([^'\">]+)", page):
        used.update(attr.split())
    assert "grey" in used, "the fixture reads UNDERPOWERED, which colours the word grey"
    for name in sorted(used):
        if name.startswith("v-"):
            continue
        assert re.search(rf"\.{re.escape(name)}\b", style), f".{name} is used but never defined"


def test_prose_has_no_literal_backticks_and_no_long_dashes(tmp_path, capsys):
    page = _page(_two_arms(tmp_path))
    prose = _prose_only(page)
    assert "`" not in prose
    for dash in ("\u2014", "\u2013", "&mdash;", "&ndash;"):
        assert dash not in prose, dash
    # a terminal sentence that quotes a command now renders it as code
    assert "<code>contextlift round</code>" in page
    # the triage bucket that used an em dash reads with a colon
    assert "wrong numbers: usually a metric definition" in page


def test_one_repetition_and_the_holdout_are_described_in_the_singular(tmp_path, capsys):
    workspace = _two_arms(tmp_path)
    page = _page(workspace)
    assert "each asked <b>once</b> (1 repetition)" in page
    assert "each asked once in both setups" in page
    for wrong in ("1 times", "1 repetitions", "asked 1 time", "sealed and scored"):
        assert wrong not in page, wrong
    assert "No questions were reserved" in page

    verdict = collect(workspace)
    verdict["n_holdout"], verdict["holdout_looks"] = 12, 0
    assert "are still sealed: not read yet" in render(verdict)
    verdict["holdout_looks"] = 1
    once = render(verdict)
    assert "are read once" in once and "1 times" not in once
    verdict["holdout_looks"] = 3
    assert "read 3 times, so they are no longer an honest test" in render(verdict)


def test_the_rounds_table_shows_the_context_write_note(tmp_path, capsys):
    db = _seed_db(tmp_path)
    workspace = tmp_path / "ws"
    W = ["--workspace", str(workspace)]
    draft = tmp_path / "draft.md"
    draft.write_text('# rules v1\n- "staff" -> emp.name\n')
    installed = tmp_path / "context" / "rules.md"
    assert main(W + ["context-write", "--source-file", str(draft), "--to", str(installed),
                     "--note", "staff means the name column"]) == 0
    base = _write_csv(tmp_path / "base.csv", [
        ("q1", "Who works here?", "SELECT name FROM emp", "SELECT age FROM emp")])
    cand = _write_csv(tmp_path / "cand.csv", [
        ("q1", "Who works here?", "SELECT name FROM emp", "SELECT name FROM emp")])
    base_run = _arm(workspace, db, base)
    cand_run = _arm(workspace, db, cand, str(installed))
    assert main(W + ["pin", "baseline", base_run]) == 0
    assert main(W + ["pin", "candidate", cand_run]) == 0
    capsys.readouterr()

    page = _page(workspace)
    verdict = json.loads((workspace / "verdict.json").read_text())
    assert verdict["rounds"][0]["note"] == "staff means the name column"
    rounds = page.split("<h2>Rounds</h2>", 1)[1].split("</table>", 1)[0]
    assert "note: staff means the name column" in rounds


def test_every_table_scrolls_sideways_instead_of_overflowing(tmp_path, capsys):
    page = _page(_two_arms(tmp_path))
    style = page.split("<style>", 1)[1].split("</style>", 1)[0]
    assert ".scroll{overflow-x:auto;max-width:100%}" in style
    pre_rule = re.search(r"\n\s*pre\{([^}]*)\}", style).group(1)
    assert "overflow-x:auto" in pre_rule and "max-width:100%" in pre_rule
    assert page.count("<table") == page.count("<div class='scroll'><table")


# --- the three bands --------------------------------------------------------------

def test_the_bands_come_in_order_and_the_summary_has_no_jargon(tmp_path, capsys):
    page = _page(_two_arms(tmp_path))
    starts = [page.index(f"<!-- band {n}") for n in (1, 2, 3)]
    assert starts == sorted(starts)
    summary = _band(page, 1)
    for must in ("UNDERPOWERED", "Too few questions", "Safety", "REGRESSION",
                 "Cost per correct answer", "N/A", "Holdout audit", "No reserved questions",
                 "difference [-84.8 pts, +84.8 pts] at 95%"):
        assert must in summary, must
    assert "McNemar" not in summary
    assert not re.search(r"\barms?\b", re.sub(r"<[^>]+>", " ", summary), re.I)
    # the statistics moved down, folded, rather than disappearing
    assert "McNemar" in _band(page, 3)


def test_the_steward_view_reads_without_sql_and_folds_it_away(tmp_path, capsys):
    page = _page(_two_arms(tmp_path))
    steward = _band(page, 2)
    assert "<h2>Before you repeat this number</h2>" in steward
    assert "<h3>Broke (1)</h3>" in steward and "<h3>Fixed (1)</h3>" in steward
    assert "How old is everyone?" in steward
    assert "Right without the context, wrong with it." in steward
    assert "Wrong without the context, right with it." in steward
    for item in re.findall(r"<ul class='changes'>(.*?)</ul>", steward, re.S):
        for li in re.findall(r"<li>(.*?)</li>", item, re.S):
            assert li.index("<pre>") > li.index("<details>"), "SQL must sit inside <details>"
    assert "<h2>Strict scoring against tolerating extra columns</h2>" in steward
    assert "strict: the columns must match exactly" in steward
    assert "tolerant: extra columns are ignored" in steward
    assert "<h2>Rule health</h2>" in steward
    assert "1 credited with a fix" in steward and "1 blamed for a break" in steward


def test_strict_and_tolerant_scoring_sit_side_by_side(tmp_path, capsys):
    """The candidate answers one question with an extra display column.
    Scored tolerantly, it is right only once the column is dropped; the two
    rows differ and the page says the difference is display, not logic."""
    rows = [
        ("q1", "Who works here?", "SELECT name FROM emp", "SELECT name, age FROM emp"),
        ("q2", "How old is everyone?", "SELECT age FROM emp", "SELECT age FROM emp"),
        ("q3", "How many people?", "SELECT COUNT(*) FROM emp", "SELECT 1 FROM nope"),
    ]
    workspace = _two_arms(tmp_path, extra=("--extra-columns", "tolerate"), cand_rows=rows)
    page = _page(workspace)
    st = json.loads((workspace / "verdict.json").read_text())["strict_tolerate"]
    assert st["tolerated"] is True
    assert st["with"]["extra_matched"] == 1
    assert st["with"]["strict"] == st["with"]["tolerate"] - 1
    assert "matched only after their extra columns were dropped" in _band(page, 2)

    (tmp_path / "strict").mkdir()
    strict_ws = _two_arms(tmp_path / "strict", cand_rows=rows)
    strict_page = _page(strict_ws)
    st = json.loads((strict_ws / "verdict.json").read_text())["strict_tolerate"]
    assert st["tolerated"] is False and st["with"]["extra_missed"] == 1
    assert "Re-score with <code>--extra-columns tolerate</code>" in _band(strict_page, 2)


def test_rule_health_names_untraceable_rules_without_calling_them_useless(tmp_path, capsys):
    rules = ('- "staff" -> emp.name\n'
             '- Always round money to two decimals.\n')
    page = _page(_two_arms(tmp_path, rules_text=rules))
    health = _band(page, 2).split("<h2>Rule health</h2>", 1)[1].split("<h2>", 1)[0]
    assert "<b>2</b> rule lines" in health
    assert "<b>1</b> is not in the rule format" in health
    assert "<code>contextlift classes</code>" in health


def test_the_forensics_band_folds_stats_diffs_timing_and_the_rule_diff(tmp_path, capsys):
    page = _page(_two_arms(tmp_path))
    forensics = _band(page, 3)
    folds = re.findall(r"<details class='forensic'><summary><h2>(.*?)</h2></summary>", forensics)
    for title in ("The test behind the word", "What changed, question by question",
                  "SQL diffs", "Rule diff", "Timing and bytes billed", "Spend"):
        assert title in folds, title
    assert "Counting every run separately" in forensics
    assert "<span class='del'>-SELECT age FROM emp</span>" in forensics
    assert "<span class='add'>+SELECT name FROM emp</span>" in forensics
    assert "+- &quot;staff&quot; -&gt; emp.name" in forensics
    assert "bytes billed" in forensics and "not recorded" in forensics


# --- cost per correct answer ---------------------------------------------------------

def test_cost_per_correct_divides_recorded_spend_and_is_honest_when_there_is_none():
    class Rate:
        def __init__(self, k):
            self.k = k

    class Ablation:
        without_context = Rate(4)
        with_context = Rate(6)

    measured = _cost_per_correct({"cost_usd": 0.04}, {"cost_usd": 0.09}, Ablation())
    assert measured["with"] == pytest.approx(0.015) and measured["without"] == pytest.approx(0.01)
    assert measured["text"] == "$0.0150"
    assert "against $0.0100 without it" in measured["reason"]

    offline = _cost_per_correct({"cost_usd": None}, {"cost_usd": 0.0}, Ablation())
    assert offline["text"] == "N/A" and "no model spend was recorded" in offline["reason"]

    agent = _cost_per_correct({"cost_usd": 1.0}, {"cost_usd": 1.0, "backend": "command"},
                              Ablation())
    assert agent["text"] == "N/A" and "your own agent" in agent["reason"]
