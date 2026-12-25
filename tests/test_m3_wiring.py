# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Milestone 3 wiring: what the statistics modules promise, held at the
surfaces a person reads.

- VM-01: a regression on both halves is never diagnosed as overfitting, in
  the verdict word or in the gap sentence `round` prints.
- The two checks on what the arms RETURNED, `gates.model_canary` and
  `gates.predictions_are_not_the_answer_key`, wired into `round.run` and
  `ablate.ablate` (and through them the CLI): a failed one makes the word
  INVALID everywhere it is printed.
- S1: verdict.html quotes the question-level mean lift d_bar that `ablate`
  prints, including for a report saved by an older version.
- S6: `classes` adjusts every leave-one-class-out p-value with
  Holm-Bonferroni, in the prose and in the JSON it saves.
- F-14: `bisect` runs end to end on a runner that is not the CA API, with
  K = 3 answers per arm, and never touches `EvalReport.per_question`.
- S11: `score-routing --multi` honours --catalog and --save-report and prints
  precision and F1 beside recall.
- The README's headline interval is the one `ablate` prints today.
"""
from __future__ import annotations

import csv
import dataclasses
import importlib.util
import json
import pathlib
import re
import sqlite3
import textwrap
from dataclasses import dataclass

import pytest

from context_lift import bundle
from context_lift.ablate import (ControlRate, ablate, control_rate,
                                 eval_report_rate, generalization_gap, pool,
                                 question_level_lift, question_rate, verdict,
                                 verdict_word)
from context_lift.classes import price, priced_report, priced_text
from context_lift.cli import main
from context_lift.executor import ExecResult
from context_lift.harness import EvalReport, QuestionResult, load_report
from context_lift.metrics import (holm_bonferroni,
                                  independent_difference_interval, proportion)
from context_lift.round import Gold, RoundResult, run
from context_lift.runners import Arm

REPO = pathlib.Path(__file__).resolve().parent.parent


# --- fixtures ---------------------------------------------------------------

def _eval_report(outcomes: list[tuple[str, bool | None]],
                 answers: dict[str, str] | None = None) -> EvalReport:
    answers = answers or {}
    results = [
        QuestionResult(
            id=qid, question=f"q {qid}",
            verdict="MATCH" if ok else ("ROW_CAP_HIT" if ok is None else "MISMATCH"),
            execution_correct=ok, adjusted_correct=ok, judged=False,
            judge_verdict="", detail="", answer=answers.get(qid))
        for qid, ok in outcomes
    ]
    scored = [ok for _, ok in outcomes if ok is not None]
    rate = proportion(sum(1 for ok in scored if ok), len(scored))
    return EvalReport(results=results, n_total=len(outcomes), n_scored=len(scored),
                      n_excluded=len(outcomes) - len(scored), execution=rate,
                      adjusted=rate)


SHAPES = {"fixed": (False, True), "broke": (True, False),
          "right": (True, True), "wrong": (False, False)}


def _paired(prefix: str, **counts: int):
    """A K = 1 ablation with exactly these fixed / broke / right / wrong counts."""
    without, with_ = [], []
    index = 0
    for kind in ("fixed", "broke", "right", "wrong"):
        for _ in range(counts.get(kind, 0)):
            qid = f"{prefix}{index:03d}"
            index += 1
            before, after = SHAPES[kind]
            without.append((qid, before))
            with_.append((qid, after))
    return ablate(_eval_report(without), _eval_report(with_))


def _round_result(curate, holdout) -> RoundResult:
    return RoundResult(verdict=verdict(holdout, curate), curate=curate,
                       holdout=holdout,
                       curate_ids=[e["id"] for e in curate.per_question],
                       holdout_ids=[e["id"] for e in holdout.per_question])


def _gap_line(result: RoundResult) -> str:
    return [line for line in result.lines() if line.strip().startswith("gap:")][0]


@dataclass
class Answer:
    pred_sql: str | None


class Rows:
    """Runs `SELECT 3 AS n` (or `SELECT 3 n`) as the number 3."""

    def execute(self, sql: str) -> ExecResult:
        try:
            return ExecResult(rows=[{"n": int(sql.split()[1])}])
        except (IndexError, ValueError):
            return ExecResult(error=f"cannot run {sql!r}")


def _golds(n: int) -> list[Gold]:
    return [Gold(f"q{i:03d}", f"question {i}", f"SELECT {i} AS n") for i in range(n)]


def _arms() -> tuple[Arm, Arm]:
    return (Arm(label="0d", tables=["p.d.t"]),
            Arm(label="1", tables=["p.d.t"], system_instruction="Revenue excludes returns."))


def _copies_the_key_with_context(question_id, question, arm):
    if arm.system_instruction:
        return Answer(f"SELECT {question.split()[-1]} AS n")   # the gold, verbatim
    return Answer("SELECT 999 AS n")


def _writes_its_own_sql(question_id, question, arm):
    """Right with context; right on even questions without it. Never the
    gold statement itself, because the alias keyword is dropped."""
    number = int(question.split()[-1])
    if arm.system_instruction or number % 2 == 0:
        return Answer(f"SELECT {number} n")
    return Answer("SELECT 999 AS n")


# --- VM-01: a double-negative regression is never overfitting ----------------

def test_a_regression_on_both_halves_is_never_called_overfit():
    """A context that made BOTH halves worse is a regression, never overfitting.

    Under MOVER over honest Tango CIs:
    - When working is -10% and held out is -50% (p=0.0625, CI still covers 0),
      the gap CI honestly includes 0 and never triggers OVERFIT.
    - When working is -5% and held out is -90% (p<0.05, CI excludes -5%), the
      gap CI excludes 0 with positive gap, yet verdict is REAL LOSS (never
      OVERFIT) and the gap line explicitly explains it is not overfitting.
    """
    curate_mild = _paired("c", broke=20, right=30, wrong=150)
    holdout_ns = _paired("h", broke=5, right=2, wrong=3)
    point_ns, low_ns, _ = generalization_gap(curate_mild, holdout_ns)
    assert curate_mild.lift < 0 and holdout_ns.lift < curate_mild.lift
    assert point_ns > 0 and low_ns <= 0.0
    assert verdict(holdout_ns, curate_mild).word != "OVERFIT"

    curate = _paired("c", broke=10, right=30, wrong=160)
    holdout = _paired("h", broke=18, right=1, wrong=1)
    point, low, _high = generalization_gap(curate, holdout)
    assert curate.lift < 0 and holdout.lift < curate.lift
    assert point > 0 and low > 0, "the fixture must reach the branch the guard protects"

    word = verdict(holdout, curate).word
    assert word != "OVERFIT"
    line = _gap_line(_round_result(curate, holdout))
    assert "not overfitting" in line
    assert "did not carry" not in line


def test_the_same_gap_after_a_working_gain_is_still_overfit():
    """The guard costs nothing on the real case: a working-set gain that did
    not carry keeps its word and its sentence."""
    curate = _paired("c", fixed=20, right=30, wrong=150)
    holdout = _paired("h", broke=5, right=2, wrong=3)
    assert verdict(holdout, curate).word == "OVERFIT"
    assert "did not carry" in _gap_line(_round_result(curate, holdout))


def test_a_gap_below_zero_says_so_instead_of_including_zero():
    curate = _paired("c", broke=20, right=30, wrong=150)
    holdout = _paired("h", fixed=5, right=2, wrong=3)
    _point, _low, high = generalization_gap(curate, holdout)
    assert high < 0
    line = _gap_line(_round_result(curate, holdout))
    assert "on the other side" in line
    assert "includes zero" not in line


def test_the_gap_point_is_the_centre_of_its_interval_at_k3():
    """At K > 1 the point is the question-level mean lift; the old interval
    came from sign counts and could sit away from it."""
    def pooled(prefix, pairs):
        ctrl = [[] for _ in range(3)]
        treat = [[] for _ in range(3)]
        for i, (h_ctrl, h_treat) in enumerate(pairs):
            for rep in range(3):
                ctrl[rep].append((f"{prefix}{i}", rep < h_ctrl))
                treat[rep].append((f"{prefix}{i}", rep < h_treat))
        return ablate(pool([_eval_report(r) for r in ctrl]),
                      pool([_eval_report(r) for r in treat]))

    curate = pooled("c", [(0, 1)] * 12 + [(1, 1)] * 20 + [(2, 1)] * 2)
    holdout = pooled("h", [(0, 1)] * 2 + [(1, 1)] * 10 + [(1, 0)] * 2)
    point, low, high = generalization_gap(curate, holdout)
    assert point == pytest.approx(curate.lift - holdout.lift)
    assert low <= point <= high
    assert (point - low) == pytest.approx(high - point)


def test_the_gap_at_k1_is_the_formula_it_replaced():
    curate = _paired("c", fixed=9, broke=2, right=10, wrong=9)
    holdout = _paired("h", fixed=3, broke=3, right=4, wrong=4)
    point, low, high = generalization_gap(curate, holdout)
    old_low, old_high = independent_difference_interval(
        (curate.defended.b, curate.defended.c, curate.n_defended),
        (holdout.defended.b, holdout.defended.c, holdout.n_defended))
    assert point == pytest.approx(curate.lift - holdout.lift)
    assert (low, high) == pytest.approx((old_low, old_high))


# --- the answer-side gates, wired into round ---------------------------------

def test_round_refuses_a_treatment_arm_that_is_a_copy_of_the_answer_key():
    control, treatment = _arms()
    result = run(_golds(60), control, treatment, _copies_the_key_with_context,
                 Rows(), force_underpowered=True)
    assert result.verdict.word == "INVALID"
    assert "predictions vs answer key (treatment)" in result.verdict.reason
    assert [g.name for g in result.checks if not g.passed] == [
        "predictions vs answer key (treatment)"]
    control_check = [g for g in result.checks
                     if g.name == "predictions vs answer key (control)"][0]
    assert control_check.passed and "0 of" in control_check.detail


def test_round_positive_control_allows_the_copy_and_says_so():
    control, treatment = _arms()
    result = run(_golds(60), control, treatment, _copies_the_key_with_context,
                 Rows(), force_underpowered=True, allow_answer_key=True)
    assert result.verdict.word == "REAL GAIN"
    assert any("ALLOWED" in g.detail for g in result.checks)


def test_round_records_the_control_rate_and_the_canary_reads_it():
    control, treatment = _arms()
    first = run(_golds(60), control, treatment, _writes_its_own_sql, Rows(),
                force_underpowered=True)
    assert first.verdict.word != "INVALID"
    rate = first.control_rate
    assert rate is not None and rate.n_questions == 60
    assert rate.rate.point == pytest.approx(0.5)
    assert ControlRate.from_dict(json.loads(json.dumps(rate.as_dict()))) == rate
    # No earlier rate given: no canary line at all, rather than a line that
    # compared nothing.
    assert not any(g.name == "model canary" for g in first.checks)

    same = run(_golds(60), control, treatment, _writes_its_own_sql, Rows(),
               force_underpowered=True, control_before=rate)
    canary = [g for g in same.checks if g.name == "model canary"][0]
    assert canary.passed and same.verdict.word != "INVALID"

    moved = ControlRate(rate=proportion(57, 60), n_questions=60,
                        questions_sha256=rate.questions_sha256)
    shifted = run(_golds(60), control, treatment, _writes_its_own_sql, Rows(),
                  force_underpowered=True, control_before=moved)
    assert shifted.verdict.word == "INVALID"
    assert "model canary" in shifted.verdict.reason

    elsewhere = ControlRate(rate=proportion(57, 60), n_questions=60,
                            questions_sha256="0" * 64)
    other = run(_golds(60), control, treatment, _writes_its_own_sql, Rows(),
                force_underpowered=True, control_before=elsewhere)
    canary = [g for g in other.checks if g.name == "model canary"][0]
    assert canary.passed and "different question set" in canary.detail


def test_the_control_rate_counts_questions_not_repetitions():
    """Three repetitions of one question are one trial for the interval, so
    the canary's interval is as wide as the question count allows."""
    one = question_rate({f"q{i}": [i % 2 == 0] for i in range(40)})
    three = question_rate({f"q{i}": [i % 2 == 0] * 3 for i in range(40)})
    assert one.rate.point == three.rate.point == pytest.approx(0.5)
    assert (one.rate.low, one.rate.high) == pytest.approx((three.rate.low, three.rate.high))
    assert question_rate({}) is None


# --- the answer-side gates, wired into ablate --------------------------------

def _all_wrong_then_all_right(n: int = 40):
    without = _eval_report([(f"q{i}", False) for i in range(n)])
    with_ = _eval_report([(f"q{i}", True) for i in range(n)])
    return without, with_


def test_ablate_answer_key_check_makes_the_word_invalid_everywhere():
    without, with_ = _all_wrong_then_all_right()
    pairs = {"with context": [(f"SELECT {i}", f"select  {i};") for i in range(40)]}
    report = ablate(without, with_, answer_pairs=pairs)
    assert verdict_word(report)[0] == "INVALID"
    assert isinstance(verdict_word(report)[1], float)
    text = report.summary()
    assert "[FAIL] predictions vs answer key (with context)" in text
    assert "ruling          : INVALID" in text
    assert report.verdict_sentences()[0].startswith("invalid: predictions vs answer key")
    # The JSON payload carries the gates, and bundle reads them back.
    payload = json.loads(json.dumps(dataclasses.asdict(report)))
    assert verdict_word(bundle._ablation_from_dict(payload))[0] == "INVALID"

    allowed = ablate(without, with_, answer_pairs=pairs, allow_answer_key=True)
    assert verdict_word(allowed)[0] == "REAL GAIN"
    assert ablate(without, with_).gates == ()


def test_ablate_model_canary_fires_when_the_control_arm_moved():
    without, with_ = _all_wrong_then_all_right()
    earlier = eval_report_rate(with_)   # an earlier control arm that was right on all 40
    report = ablate(without, with_, control_before=earlier)
    assert verdict_word(report)[0] == "INVALID"
    canary = [g for g in report.gates if g[0] == "model canary"][0]
    assert canary[1] is False
    assert control_rate(report).rate.point == 0.0
    steady = ablate(without, with_, control_before=eval_report_rate(without))
    assert verdict_word(steady)[0] == "REAL GAIN"


def _sqlite(tmp_path: pathlib.Path) -> str:
    path = tmp_path / "shop.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orders(id INT, amount INT)")
    con.executemany("INSERT INTO orders VALUES (?, ?)", [(i, 10 * i) for i in range(1, 6)])
    con.commit()
    con.close()
    return str(path)


def _predictions(path: pathlib.Path, rows: list[tuple[str, str, str, str]]) -> str:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql", "pred_sql"])
        writer.writerows(rows)
    return str(path)


def test_cli_ablate_refuses_an_arm_that_copied_the_key_and_honours_the_flags(tmp_path, capsys):
    db = _sqlite(tmp_path)
    golds = [(f"q{i}", f"total plus {i}?", f"SELECT SUM(amount) + {i} AS t FROM orders")
             for i in range(12)]
    base = _predictions(tmp_path / "base.csv",
                        [(q, text, gold, "SELECT 0 AS t") for q, text, gold in golds])
    copied = _predictions(tmp_path / "copied.csv",
                          [(q, text, gold, gold) for q, text, gold in golds])
    common = ["ablate", "--db", db, "--timeout", "60",
              "--without-context", base, "--with-context", copied]

    assert main(common) == 0
    out = capsys.readouterr().out
    assert "[FAIL] predictions vs answer key (with context)" in out
    assert "ruling          : INVALID" in out

    assert main(common + ["--positive-control"]) == 0
    out = capsys.readouterr().out
    assert "ALLOWED" in out
    assert "ruling          : INVALID" not in out

    # The canary from a saved score report of the earlier control arm.
    saved = tmp_path / "base_report.json"
    assert main(["score", "--db", db, "--timeout", "60", "--predictions", base,
                 "--save-report", str(saved)]) == 0
    capsys.readouterr()
    assert main(common + ["--positive-control", "--canary-baseline", str(saved),
                          "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    canary = [g for g in payload["gates"] if g[0] == "model canary"][0]
    assert canary[1] is True


# --- S1: verdict.html quotes d_bar --------------------------------------------

def _unequal_reps_ablation():
    """Three questions with 2, 1 and 3 repetitions: the pooled per-answer
    difference (0.0) and the question-level mean lift (+27.8) differ."""
    without = _eval_report([("q1#rep0", True), ("q1#rep1", False), ("q2#rep0", False),
                            ("q3#rep0", True), ("q3#rep1", True), ("q3#rep2", True)])
    with_ = _eval_report([("q1#rep0", True), ("q1#rep1", True), ("q2#rep0", True),
                          ("q3#rep0", False), ("q3#rep1", False), ("q3#rep2", True)])
    return ablate(without, with_)


def test_a_saved_reading_shows_the_question_level_lift_not_a_stale_pooled_one():
    report = _unequal_reps_ablation()
    d_bar = (0.5 + 1.0 - 2 / 3) / 3
    assert report.lift == pytest.approx(d_bar)
    assert question_level_lift(report.per_question) == pytest.approx(d_bar)
    pooled_difference = report.with_context.point - report.without_context.point
    assert pooled_difference == pytest.approx(0.0)

    payload = json.loads(json.dumps(dataclasses.asdict(report)))
    payload["lift"] = pooled_difference      # what an older file could hold
    reread = bundle._ablation_from_dict(payload)
    assert reread.lift == pytest.approx(d_bar)
    reading = bundle._ablate_reading(reread)
    assert reading["lift_text"] == f"{d_bar:+.1%}".replace("%", " pts")


def _import_and_score(workspace: pathlib.Path, db: str, predictions: str,
                      context: str | None = None) -> str:
    argv = ["--workspace", str(workspace), "import", "--predictions", predictions]
    if context:
        argv += ["--context", context]
    assert main(argv) == 0
    assert main(["--workspace", str(workspace), "score", "--db", db, "--timeout", "60",
                 "--predictions", predictions]) == 0
    index = json.loads((workspace / "index.json").read_text())
    return [r for r in index["runs"] if r["command"] == "import"][-1]["run_id"]


def test_verdict_html_prints_the_question_level_mean_lift_at_k2(tmp_path, capsys):
    db = _sqlite(tmp_path)
    workspace = tmp_path / "ws"
    golds = [(f"q{i}", f"total plus {i}?", f"SELECT SUM(amount) + {i} AS t FROM orders")
             for i in range(6)]

    def arm(name, right_ids):
        return _predictions(tmp_path / f"{name}.csv", [
            (q, text, gold,
             (f"SELECT SUM(amount) + {q[1:]} t FROM orders" if q in right_ids
              else "SELECT 0 AS t"))
            for q, text, gold in golds])

    rules = tmp_path / "rules.md"
    rules.write_text('- "total" -> SUM(orders.amount)\n')
    base_run = None
    for name, right in (("base1", {"q0"}), ("base2", {"q0", "q1"})):
        base_run = _import_and_score(workspace, db, arm(name, right))
    cand_run = None
    for name, right in (("cand1", {"q0", "q1", "q2"}), ("cand2", {"q1", "q2", "q3"})):
        cand_run = _import_and_score(workspace, db, arm(name, right), str(rules))
    assert main(["--workspace", str(workspace), "pin", "baseline", base_run]) == 0
    assert main(["--workspace", str(workspace), "pin", "candidate", cand_run]) == 0
    capsys.readouterr()

    assert main(["--workspace", str(workspace), "bundle"]) == 0
    verdict_json = json.loads((workspace / "verdict.json").read_text())
    page = (workspace / "verdict.html").read_text()
    d_bar = question_level_lift(verdict_json["ablation"]["per_question"])
    assert verdict_json["ablation"]["n_reps"] == 2
    assert verdict_json["ablation"]["lift"] == pytest.approx(d_bar)
    assert verdict_json["ablation"]["text"]["lift"] == f"{d_bar:+.1%}".replace("%", " pts")
    assert f"{d_bar * 100:+.1f} pts" in page


# --- S6: classes, Holm-Bonferroni ---------------------------------------------

def test_classes_adjust_every_p_value_and_a_marginal_class_is_not_called():
    """Three classes priced on one set of 30. Removing B breaks six, which at
    p = 0.031 would be called on its own; after Holm across the three it is
    0.0625 and the class is not called. A survives the correction."""
    full = _eval_report([(f"q{i}", True) for i in range(30)])

    def without(broken: int):
        return _eval_report([(f"q{i}", i >= broken) for i in range(30)])

    priced = price(full, {"A": (without(10), 4), "B": (without(6), 3), "C": (without(0), 2)})
    by_name = {p.name: p for p in priced}
    raw = [by_name[name].p_value for name in ("A", "B", "C")]
    assert [by_name[name].p_adjusted for name in ("A", "B", "C")] == pytest.approx(
        holm_bonferroni(raw))

    assert by_name["A"].carries
    marginal = by_name["B"]
    assert marginal.p_value < 0.05 and marginal.high_pp < 0, (
        "on its own interval B would be called")
    assert marginal.p_adjusted >= 0.05
    assert not marginal.carries and not marginal.costs

    text = priced_text(priced, 30)
    assert "Holm-Bonferroni adjusted" in text
    assert "Holm-adjusted p = " in text
    report = priced_report(priced, 30)
    assert report["multiplicity"] == "holm-bonferroni"
    row = [c for c in report["classes"] if c["name"] == "B"][0]
    assert row["p_value"] == pytest.approx(marginal.p_value)
    assert row["p_adjusted"] == pytest.approx(marginal.p_adjusted)
    assert row["carries"] is False


def _bisect_fixture(tmp_path: pathlib.Path):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders(id INT, amount INT)")
    con.executemany("INSERT INTO orders VALUES (?, ?)", [(1, 100), (2, 250)])
    con.commit()
    con.close()
    spec = tmp_path / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "rules" / "00-core.md").write_text(
        '- "revenue" -> SUM(orders.amount)\n'
        '- "count" -> COUNT(orders.id)\n'
        '- "average" -> AVG(orders.amount)\n', encoding="utf-8")
    (spec / "schema" / "proj.ds.orders.yaml").write_text(
        "description: Orders table\ncolumns:\n  id:\n    description: Order id\n"
        "  amount:\n    description: Order amount\n", encoding="utf-8")
    golds = tmp_path / "golds.csv"
    with golds.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql"])
        for i in range(6):
            writer.writerow([f"q{i:02d}", f"What is total order amount plus {i}?",
                             f"SELECT SUM(amount) + {i} AS total FROM orders"])
    run_csv = tmp_path / "run.csv"
    with run_csv.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "split", "arm", "arm_id", "question", "gold_sql",
                         "pred_sql", "verdict", "correct"])
        writer.writerow(["q00#rep0", "holdout", "control", "c1", "q?",
                         "SELECT SUM(amount) + 0 AS total FROM orders",
                         "SELECT SUM(amount) + 0 total FROM orders", "MATCH", "True"])
        writer.writerow(["q00#rep0", "holdout", "treatment", "t1", "q?",
                         "SELECT SUM(amount) + 0 AS total FROM orders",
                         "SELECT 0 AS total", "MISMATCH", "False"])
    module = tmp_path / "m3_fake_bisect_runner.py"
    module.write_text(textwrap.dedent('''
        from context_lift.runners import CostSheet, Prediction

        CALLS = []


        class Runner:
            """Answers right unless the "count" rule is in context."""

            name = "fake"
            retries = 0

            def cost_sheet(self, n_questions, n_arms, k=1):
                return CostSheet(n_questions * n_arms * k, 0.0, 0.0, "free fake runner")

            def answer(self, question_id, question, arm):
                CALLS.append((question_id, arm.arm_id))
                number = int(question_id.split("#")[0][1:])
                if '"count"' in (arm.system_instruction or ""):
                    sql = "SELECT 0 AS total"
                else:
                    sql = f"SELECT SUM(amount) + {number} total FROM orders"
                return Prediction(question_id=question_id, arm_id=arm.arm_id,
                                  pred_sql=sql)
    '''), encoding="utf-8")
    return str(db), spec, str(golds), str(run_csv)


def test_bisect_runs_on_a_non_ca_runner_with_three_answers_per_arm(tmp_path, monkeypatch, capsys):
    db, spec, golds, run_csv = _bisect_fixture(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    import m3_fake_bisect_runner as fake

    fake.CALLS.clear()
    code = main(["bisect", "--run", run_csv, "--golds", golds, "--spec", str(spec),
                 "--db", db, "--timeout", "60", "--runner", "m3_fake_bisect_runner:Runner",
                 "--yes", "--budget", "1"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "AttributeError" not in out
    assert "breaks q00" in out and '"count"' in out
    # Baseline empty-rule check, two halving arms, and one with the suspect removed, three answers each.
    arms = {arm for _qid, arm in fake.CALLS}
    assert len(arms) == 4
    assert len(fake.CALLS) == 4 * 3
    assert "4 arm(s) asked in total, 3 answer(s) each" in out


def test_bisect_estimate_prices_k_answers_and_refuses_the_csv_runner(tmp_path, monkeypatch, capsys):
    db, spec, golds, run_csv = _bisect_fixture(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    base = ["bisect", "--run", run_csv, "--golds", golds, "--spec", str(spec), "--db", db]
    assert main(base + ["--runner", "m3_fake_bisect_runner:Runner", "--estimate-only",
                        "--k", "5"]) == 0
    out = capsys.readouterr().out
    # 3 rules: one baseline empty-rule check, two halving arms, one to confirm, one to verify removal.
    assert "at most 5 arm(s) per question" in out
    assert "each asked 5 time(s)" in out
    assert "25 " in out, "the sheet prices 1 question x 5 arms x 5 answers"

    with pytest.raises(SystemExit) as refused:
        main(base + ["--runner", "csv", "--estimate-only"])
    assert "replayed-CSV runner" in str(refused.value)
    with pytest.raises(SystemExit) as no_project:
        main(base + ["--estimate-only"])
    assert "--project" in str(no_project.value)


# --- S11: score-routing --multi -------------------------------------------------

def test_score_routing_multi_honours_catalog_and_save_report(tmp_path, capsys):
    predictions = tmp_path / "routing.csv"
    with predictions.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_table", "pred_table"])
        writer.writerow(["r1", "q1", "sales.orders|sales.customers",
                         "sales.orders|sales.customer"])               # near miss, snaps
        writer.writerow(["r2", "q2", "sales.orders",
                         "sales.orders|sales.customers|hr.staff"])     # names everything
        writer.writerow(["r3", "q3", "hr.staff", "HR.Staff"])          # case only
    catalog = tmp_path / "catalog.txt"
    catalog.write_text("sales.orders\nsales.customers\nhr.staff\n", encoding="utf-8")
    saved = tmp_path / "multi.json"

    assert main(["score-routing", "--predictions", str(predictions), "--multi",
                 "--catalog", str(catalog), "--save-report", str(saved)]) == 0
    text = capsys.readouterr().out
    assert "table recall" in text and "table precision" in text and "table F1" in text
    assert "catalog snap   : 1 predicted name(s)" in text
    assert f"report -> {saved}" in text

    report = load_report(saved)
    assert {r.id: r.execution_correct for r in report.results} == {
        "r1": True, "r2": False, "r3": True}
    assert "precision 0.333" in [r for r in report.results if r.id == "r2"][0].detail

    assert main(["score-routing", "--predictions", str(predictions), "--multi",
                 "--catalog", str(catalog), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["n_snapped"] == 1 and payload["catalog_used"] is True
    assert payload["table_recall"]["point"] == pytest.approx(1.0)
    assert payload["table_precision"]["point"] < 1.0
    assert 0.0 < payload["table_f1"] < 1.0


# --- the README's headline interval is the one ablate prints -------------------

def test_the_readme_headline_interval_is_the_one_ablate_prints_today():
    spec = importlib.util.spec_from_file_location(
        "bird_run_m3", REPO / "examples" / "bird" / "run.py")
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    without = example.score(example.load(example.ROUNDS[0][1]))
    with_context = example.score(example.load(example.ROUNDS[-1][1]))
    low, high = example.ablate(without, with_context).lift_interval()

    text = (REPO / "README.md").read_text(encoding="utf-8")
    block = re.search(r"<!-- headline:example-bird -->\n```\n(.*?)```", text, re.S).group(1)
    assert f"[{low:+.1%}, {high:+.1%}]" in block
    row = json.loads((REPO / "docs" / "assets" / "results.json").read_text())["results"][0]
    assert row["lift_ci_points"] == [round(low * 100, 1), round(high * 100, 1)]
