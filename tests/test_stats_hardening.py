# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Statistical hardening tests for context-lift v0.2.0 (Milestone 3).

Covers defects S1, S2, S5, S6, S7, S11, F-15, and VM-02:
- S1 / F-15: K>1 cluster-level paired inference over per-question pass-rate
  differences d_i, zero sign-reversal invariant, even-K tie preservation, and
  strictly higher statistical power at K=4 than K=1.
- S2: Informative missingness fix for row-cap truncation (pred-only graded as
  PRED_ROW_CAP_EXCEEDED failure; gold-truncated excluded as ROW_CAP_HIT;
  Cartesian-join regressions never cleared as SAFE).
- S5: Consistent K=1 continuity-corrected Tango paired CI (>=95% coverage and
  agreement with exact McNemar at (0, 4, n), (0, 5, n), (0, 6, n)).
- S6: Holm-Bonferroni multiplicity adjustment in climb() and Round.clustered
  populated.
- S7: power.py break_rate=0.0, n=1500 runtime < 0.2s, guaranteed smallest-n
  search over discrete McNemar sawtooth, unified sample-size helpers, and
  gates.resolvable_lift monotonicity in break_rate.
- S11: metrics.py strict clamping & count validation & independent difference
  domain [-2, 2]; routing.py question-level clustered CI, Precision/F1,
  unified case handling, and multi-join extraction; perturb.py deterministic
  tie-breaking and multi-file distinct-replacement counter.
- VM-02: K=1 pooled single-run reports never print the copies warning.
"""
from __future__ import annotations

import json
import math
import pathlib
import random
import subprocess
import sys
import time

import pytest

from context_lift.ablate import (
    ablate,
    climb,
    holm_bonferroni,
    pool,
    questions_for_target,
    questions_to_prove,
    safety,
    verdict,
    verdict_word,
)
from context_lift.executor import ExecResult
from context_lift.export import Spec, TableSchema
from context_lift.gates import resolvable_lift
from context_lift.harness import (
    EvalReport,
    PRED_ROW_CAP_EXCEEDED,
    QuestionResult,
    ROW_CAP_HIT,
    _Answers,
    _evaluate_one,
    evaluate,
)
from context_lift.metrics import (
    cluster_paired_interval,
    cluster_sign_flip_p,
    independent_difference_interval,
    mcnemar_exact,
    newcombe_paired_interval,
    paired_difference_interval,
    proportion,
    wilson_interval,
)
from context_lift.perturb import Perturbation, _rename_a_column
from context_lift.power import (
    can_resolve,
    floor_on_disagreements,
    min_questions_best_case,
    power,
    questions_needed,
    questions_to_prove_rates,
    rates_for,
    smallest_resolvable,
)
from context_lift.routing import (
    evaluate_routing,
    evaluate_routing_sets,
    load_routing_golds,
    normalize_table_name,
    routing_gate,
    snap_to_catalog,
)


def _eval_report(
    outcomes: list[tuple[str, bool | None]],
    answers: dict[str, str] | None = None,
) -> EvalReport:
    answers = answers or {}
    results = [
        QuestionResult(
            id=qid,
            question=f"q {qid}",
            verdict="MATCH" if ok else ("ROW_CAP_HIT" if ok is None else "MISMATCH"),
            execution_correct=ok,
            adjusted_correct=ok,
            judged=False,
            judge_verdict="",
            detail="",
            answer=answers.get(qid),
        )
        for qid, ok in outcomes
    ]
    scored = [ok for _, ok in outcomes if ok is not None]
    rate = proportion(sum(1 for ok in scored if ok), len(scored))
    return EvalReport(
        results=results,
        n_total=len(outcomes),
        n_scored=len(scored),
        n_excluded=len(outcomes) - len(scored),
        execution=rate,
        adjusted=rate,
    )


def _pooled_from_counts(
    pairs: list[tuple[int, int]], k_reps: int
) -> tuple[EvalReport, EvalReport]:
    """Build paired pooled K-rep reports from per-question (ctrl_hits, treat_hits)."""
    ctrl_reps: list[list[tuple[str, bool]]] = [[] for _ in range(k_reps)]
    treat_reps: list[list[tuple[str, bool]]] = [[] for _ in range(k_reps)]
    for i, (h_ctrl, h_treat) in enumerate(pairs):
        qid = f"q{i}"
        for r in range(k_reps):
            ctrl_reps[r].append((qid, r < h_ctrl))
            treat_reps[r].append((qid, r < h_treat))
    return (
        pool([_eval_report(rep) for rep in ctrl_reps]),
        pool([_eval_report(rep) for rep in treat_reps]),
    )


# ---------------------------------------------------------------------------
# S1 / F-15: K>1 clustered inference, zero sign-reversal, even-K power
# ---------------------------------------------------------------------------

def test_s1_f15_sign_reversal_plus_7_fixed_zero_broke_never_declared_real_loss():
    """Reproduces the F-15 sign-reversal defect:
    7 questions move 0/3 -> 2/3 (majority fixed: +7 fixed / 0 broke under old
    majority vote, giving p = 0.0156), while 15 questions drop 3/3 -> 2/3
    (majority stayed True in both arms). Overall mean lift d_bar = -1/66 < 0.
    Under old majority-vote McNemar, verdict() declared REAL LOSS with p=0.0156.
    Under cluster-level paired inference over d_i, point estimate, CI, p-value,
    and verdict() agree and NEVER declare REAL LOSS.
    """
    pairs = [(0, 2)] * 7 + [(3, 2)] * 15
    without, with_ = _pooled_from_counts(pairs, k_reps=3)
    report = ablate(without, with_)

    expected_d_bar = (7 * (2 / 3) + 15 * (-1 / 3)) / 22
    assert report.lift == pytest.approx(expected_d_bar, abs=1e-12)
    assert report.clustered is not None
    assert report.clustered.p_value > 0.5
    lo, hi = report.lift_interval()
    assert lo <= report.lift <= hi
    assert lo <= 0.0 <= hi
    word, p_val = verdict_word(report)
    assert word not in ("REAL LOSS", "REAL GAIN")
    assert p_val == report.clustered.p_value


def test_s1_f15_zero_sign_reversal_randomized_stress_test():
    """Across 300 random K-rep experiments (K in {2, 3, 4, 5}), point estimate
    d_bar, 95% CI, clustered p-value, and verdict() must never disagree on sign
    or significance.
    """
    rng = random.Random(202603)
    for trial in range(300):
        k_reps = rng.choice([2, 3, 4, 5])
        n_q = rng.choice([12, 20, 30, 60])
        p0 = rng.uniform(0.1, 0.8)
        p1 = min(1.0, max(0.0, p0 + rng.uniform(-0.35, 0.35)))
        pairs = [
            (
                sum(1 for _ in range(k_reps) if rng.random() < p0),
                sum(1 for _ in range(k_reps) if rng.random() < p1),
            )
            for _ in range(n_q)
        ]
        without, with_ = _pooled_from_counts(pairs, k_reps=k_reps)
        report = ablate(without, with_)
        diffs = [(h1 - h0) / k_reps for h0, h1 in pairs]
        d_bar = sum(diffs) / n_q

        assert report.lift == pytest.approx(d_bar, abs=1e-12)
        lo, hi = report.lift_interval()
        assert -1.0 <= lo <= d_bar + 1e-12
        assert d_bar - 1e-12 <= hi <= 1.0

        v = verdict(report)
        p_val = report.clustered.p_value
        if v.word == "REAL GAIN":
            assert d_bar > 0.0 and p_val < 0.05 and hi > 0.0
        elif v.word == "REAL LOSS":
            assert d_bar < 0.0 and p_val < 0.05 and lo < 0.0
        else:
            # When not significant, CI must include 0 (no false exclusion)
            assert p_val >= 0.05 or d_bar == 0.0
            assert lo <= 0.0 <= hi


def test_s1_even_k4_ties_preserved_and_power_exceeds_k1():
    """Even-K ties (2/4 pass = 0.50 vs 0/4 = 0.00) must not be discarded as
    abstentions, and statistical power at K=4 must strictly exceed K=1.
    """
    # 10 questions move 0/4 -> 2/4 (100% ties under old majority vote -> p=1.0).
    tie_pairs = [(0, 2)] * 10 + [(0, 0)] * 20
    without, with_ = _pooled_from_counts(tie_pairs, k_reps=4)
    tie_report = ablate(without, with_)
    assert tie_report.lift == pytest.approx(10 * 0.5 / 30, abs=1e-12)
    assert tie_report.clustered.c == 10
    assert tie_report.clustered.b == 0
    assert tie_report.clustered.p_value < 0.01
    assert verdict_word(tie_report)[0] == "REAL GAIN"

    # Monte Carlo power comparison: n=30, p0=0.35, p1=0.55 (+20pp lift).
    def empirical_power(k_reps: int, trials: int = 250) -> float:
        rng = random.Random(100 + k_reps)
        detected = 0
        for _ in range(trials):
            pairs = [
                (
                    sum(1 for _ in range(k_reps) if rng.random() < 0.35),
                    sum(1 for _ in range(k_reps) if rng.random() < 0.55),
                )
                for _ in range(30)
            ]
            diffs = [(h1 - h0) / k_reps for h0, h1 in pairs]
            if sum(diffs) > 0 and cluster_sign_flip_p(diffs) < 0.05:
                detected += 1
        return detected / trials

    power_k1 = empirical_power(1)
    power_k4 = empirical_power(4)
    assert power_k4 > power_k1 + 0.30, (power_k1, power_k4)


def test_s1_unequal_reps_reports_question_level_mean_lift_consistently():
    """When pair_common drops one rep of one question, lift must equal the
    question-level mean d_bar = (1/n) * sum(d_i) in both fields and summary.
    """
    # q0 has 2 paired reps (0/2 -> 2/2, d_0 = +1.0);
    # q1 has 1 paired rep after rep1 is excluded in one arm (0/1 -> 0/1, d_1 = 0.0).
    # Question-level mean d_bar = 0.5 (not observation-level 2/3 = 0.667).
    without = _eval_report([
        ("q0#rep0", False), ("q0#rep1", False),
        ("q1#rep0", False), ("q1#rep1", None),
        ("q2#rep0", True), ("q2#rep1", True),
        ("q3#rep0", True), ("q3#rep1", True),
        ("q4#rep0", True), ("q4#rep1", True),
    ])
    with_ = _eval_report([
        ("q0#rep0", True), ("q0#rep1", True),
        ("q1#rep0", False), ("q1#rep1", False),
        ("q2#rep0", True), ("q2#rep1", True),
        ("q3#rep0", True), ("q3#rep1", True),
        ("q4#rep0", True), ("q4#rep1", True),
    ])
    report = ablate(without, with_, pair_common=True)
    # 5 questions: q0 has d=+1.0, q1..q4 have d=0.0 -> d_bar = +0.20 (20.0%)
    assert report.lift == pytest.approx(0.20, abs=1e-12)
    assert "+20.0%" in report.summary()


# ---------------------------------------------------------------------------
# S5: K=1 paired CI coverage >= 95% and consistency with exact McNemar
# ---------------------------------------------------------------------------

def test_s5_k1_paired_ci_consistent_with_exact_mcnemar_at_0_4_n():
    """At (b=0, c=4, n) exact McNemar gives p = 0.125 (not significant); the
    95% CI must include 0 (never contradicting McNemar like unadjusted Wald).
    At (b=0, c=6, n) exact McNemar gives p = 0.03125 < 0.05 and the CI must
    exclude 0 on the positive side.
    """
    for n in (4, 10, 16, 20, 50, 100):
        p4 = mcnemar_exact(0, 4).p_value
        lo4, hi4 = paired_difference_interval(0, 4, n)
        assert p4 == 0.125
        assert lo4 <= 0.0 <= hi4, f"(0, 4, {n}): [{lo4}, {hi4}]"

        p5 = mcnemar_exact(0, 5).p_value
        lo5, hi5 = paired_difference_interval(0, 5, n) if n >= 5 else (-1.0, 1.0)
        assert p5 == 0.0625
        assert lo5 <= 0.0 <= hi5, f"(0, 5, {n}): [{lo5}, {hi5}]"

        if n >= 6:
            p6 = mcnemar_exact(0, 6).p_value
            lo6, hi6 = paired_difference_interval(0, 6, n)
            assert p6 < 0.05
            assert lo6 > 0.0 and hi6 <= 1.0, f"(0, 6, {n}): [{lo6}, {hi6}]"

    # Symmetric check: never falsely excludes 0 whenever exact McNemar p >= 0.05.
    for total in range(0, 41):
        for b in range(total + 1):
            c = total - b
            if mcnemar_exact(b, c).p_value >= 0.05:
                lo, hi = paired_difference_interval(b, c, 50)
                assert lo <= 0.0 <= hi, (b, c, lo, hi)


def test_s5_k1_paired_ci_monte_carlo_coverage_at_least_95_percent():
    """Monte Carlo check across challenging small-n and sparse-discordant
    regimes where unadjusted Wald drops to ~80.85%: empirical 95% CI coverage
    must be >= 95% in every regime.
    """
    regimes = [
        (16, 0.00, 0.25),
        (20, 0.02, 0.12),
        (20, 0.00, 0.10),
        (30, 0.05, 0.25),
        (30, 0.10, 0.10),
        (50, 0.02, 0.10),
    ]
    trials = 1500
    for idx, (n, p_b, p_c) in enumerate(regimes):
        rng = random.Random(500 + idx)
        delta = p_c - p_b
        covered = 0
        for _ in range(trials):
            b = c = 0
            for _ in range(n):
                u = rng.random()
                if u < p_b:
                    b += 1
                elif u < p_b + p_c:
                    c += 1
            lo, hi = paired_difference_interval(b, c, n)
            if lo - 1e-12 <= delta <= hi + 1e-12:
                covered += 1
        rate = covered / trials
        assert rate >= 0.95, f"regime (n={n}, p_b={p_b}, p_c={p_c}) coverage={rate:.4f}"


# ---------------------------------------------------------------------------
# S2: ROW_CAP_HIT informative missingness fix
# ---------------------------------------------------------------------------

def test_s2_pred_row_cap_exceeded_is_graded_wrong_and_gold_truncated_excluded():
    """When pred.truncated and not gold.truncated -> PRED_ROW_CAP_EXCEEDED
    (execution_correct=False, adjusted_correct=False).
    When gold.truncated (with or without pred.truncated) -> ROW_CAP_HIT
    (excluded, execution_correct=None).
    """
    class _StubExecutor:
        def execute(self, sql: str) -> ExecResult:
            if "GOLD_CUT" in sql:
                return ExecResult(rows=[{"n": 1}], truncated=True)
            if "PRED_CUT" in sql:
                return ExecResult(rows=[{"n": 1}] * 10, truncated=True)
            return ExecResult(rows=[{"n": 1}], truncated=False)

    ex = _StubExecutor()
    pred_only = _evaluate_one(
        _Answers(ex, None),
        ("q1", "count?", "SELECT 1", "SELECT 1 -- PRED_CUT"),
        None,
    )
    assert pred_only.verdict == PRED_ROW_CAP_EXCEEDED
    assert pred_only.execution_correct is False
    assert pred_only.adjusted_correct is False
    assert pred_only.rows_preview is not None

    gold_only = _evaluate_one(
        _Answers(ex, None),
        ("q2", "count?", "SELECT 1 -- GOLD_CUT", "SELECT 1"),
        None,
    )
    assert gold_only.verdict == ROW_CAP_HIT
    assert gold_only.execution_correct is None
    assert gold_only.adjusted_correct is None

    both_cut = _evaluate_one(
        _Answers(ex, None),
        ("q3", "count?", "SELECT 1 -- GOLD_CUT", "SELECT 1 -- PRED_CUT"),
        None,
    )
    assert both_cut.verdict == ROW_CAP_HIT
    assert both_cut.execution_correct is None
    assert "the answer key and the prediction" in both_cut.detail


def test_s2_cartesian_join_regression_hitting_row_cap_is_never_cleared_as_safe():
    """If context causes a Cartesian join that explodes past the row cap on a
    question the baseline answered correctly, it must be graded as a failure
    (broke=1) and safety() must report REGRESSION, never SAFE.
    """
    class _CartesianExecutor:
        def execute(self, sql: str) -> ExecResult:
            if "CROSS JOIN" in sql:
                return ExecResult(rows=[{"n": i} for i in range(5)], truncated=True)
            return ExecResult(rows=[{"n": 1}], truncated=False)

    ex = _CartesianExecutor()
    base_preds = [
        ("q1", "revenue?", "SELECT 1", "SELECT 1"),
        ("q2", "orders?", "SELECT 1", "SELECT 1"),
    ]
    ctx_preds = [
        ("q1", "revenue?", "SELECT 1", "SELECT * FROM a CROSS JOIN b"),
        ("q2", "orders?", "SELECT 1", "SELECT 1"),
    ]
    base_report = evaluate(ex, base_preds)
    ctx_report = evaluate(ex, ctx_preds)

    assert ctx_report.n_scored == 2 and ctx_report.n_excluded == 0
    assert ctx_report.results[0].verdict == PRED_ROW_CAP_EXCEEDED
    assert ctx_report.results[0].execution_correct is False

    ablation = ablate(base_report, ctx_report, pair_common=True)
    assert ablation.unpaired_ids == ()
    assert ablation.mcnemar.b == 1
    assert ablation.broke_ids == ("q1",)
    s = safety(ablation)
    assert s.word == "REGRESSION"
    assert not s.safe
    assert s.broke == 1 and s.broke_ids == ("q1",)


# ---------------------------------------------------------------------------
# S6: Holm-Bonferroni in climb() and Round.clustered populated
# ---------------------------------------------------------------------------

def test_s6_holm_bonferroni_matches_exact_step_down_formula():
    assert holm_bonferroni([]) == []
    assert holm_bonferroni([0.03]) == [0.03]
    adj = holm_bonferroni([0.01, 0.04, 0.03, 0.005])
    assert adj == pytest.approx([0.03, 0.06, 0.06, 0.02], abs=1e-12)
    # Invalid inputs rejected
    with pytest.raises(ValueError):
        holm_bonferroni([-0.01])
    with pytest.raises(ValueError):
        holm_bonferroni([1.01])
    with pytest.raises(ValueError):
        holm_bonferroni([float("nan")])


def test_s6_climb_populates_round_clustered_and_applies_holm_bonferroni():
    """Across multiple sequential rounds in climb():
    - Round.clustered is populated on pooled reports (not left None).
    - Holm-Bonferroni adjusted p-values are attached to every post-baseline
      round and to ClimbReport.adjusted_p_values.
    - A borderline round with raw p = 0.03125 (6/0) tested as one of 3 rounds
      has Holm-Bonferroni adjusted p >= 0.05 and is NOT declared REAL GAIN in
      ClimbReport.summary().
    """
    n = 60
    base = pool([_eval_report([(f"q{i}", False) for i in range(n)])] * 3)
    # r1: 2 fixed (p = 0.50), r2: 3 fixed (p = 0.25), r3: 6 fixed (raw p = 0.03125)
    r1 = pool([_eval_report([(f"q{i}", i < 2) for i in range(n)])] * 3)
    r2 = pool([_eval_report([(f"q{i}", i < 3) for i in range(n)])] * 3)
    r3 = pool([_eval_report([(f"q{i}", i < 6) for i in range(n)])] * 3)

    report = climb([("base", base), ("r1", r1), ("r2", r2), ("r3", r3)])

    # Round.clustered populated for every post-baseline pooled round
    for entry in report.rounds[1:]:
        assert entry.clustered is not None
        assert entry.n_questions == n
        assert entry.n_reps == 3
        assert entry.p_vs_baseline_adjusted is not None
        assert entry.p_vs_previous_adjusted is not None

    raw_ps = [entry.clustered.p_value for entry in report.rounds[1:]]
    assert raw_ps == pytest.approx([0.5, 0.25, 0.03125], abs=1e-12)
    expected_adj = holm_bonferroni(raw_ps)
    assert list(report.adjusted_p_values) == pytest.approx(expected_adj, abs=1e-12)
    # 3 * 0.03125 = 0.09375 >= 0.05 -> Holm-Bonferroni blocks premature REAL GAIN
    assert report.rounds[-1].p_vs_baseline_adjusted == pytest.approx(0.09375, abs=1e-12)
    text = report.summary()
    assert "Holm-Bonferroni" in text
    assert "ruling (r3 vs base): NOT PROVEN" in text


# ---------------------------------------------------------------------------
# S7: power.py speed, break_rate=0.0, sawtooth smallest-n, unified helpers,
#     and gates.resolvable_lift break-rate monotonicity
# ---------------------------------------------------------------------------

def test_s7_power_handles_break_rate_zero_cleanly():
    p = power(60, 0.10, 0.0)
    assert 0.0 < p < 1.0
    assert smallest_resolvable(60, break_rate=0.0) is not None
    need = questions_needed(10.0, break_rate=0.0)
    assert need is not None and need > 0
    assert power(need, 0.10, 0.0) >= 0.80
    assert power(need - 1, 0.10, 0.0) < 0.80


def test_s7_power_n1500_runs_under_0_2_seconds():
    t0 = time.perf_counter()
    pw = power(1500, 0.05, 0.02)
    n_req = questions_needed(3.0, break_rate=0.02, cap=1500)
    elapsed = time.perf_counter() - t0
    assert 0.9 < pw <= 1.0
    assert n_req is not None and 1 <= n_req <= 1500
    assert elapsed < 0.2, f"power + questions_needed at n=1500 took {elapsed:.3f}s (>= 0.2s)"


def test_s7_questions_needed_finds_guaranteed_smallest_n_over_sawtooth():
    """At points=40, break_rate=0.30 (disagree=1.0), exact McNemar power has a
    discrete sawtooth: power(49) >= 0.80, power(50) < 0.80, power(53) < 0.80,
    power(54) >= 0.80. Old binary search missed 49 (returning 54, or None when
    cap=50). Guaranteed smallest-n search must return 49 for both cap=80 and
    cap=50.
    """
    assert power(49, 0.70, 0.30) >= 0.80
    assert power(50, 0.70, 0.30) < 0.80
    assert power(48, 0.70, 0.30) < 0.80
    assert questions_needed(40, break_rate=0.30, cap=80) == 49
    assert questions_needed(40, break_rate=0.30, cap=50) == 49

    # Also verify questions_to_prove finds true smallest n over rounding sawtooth
    assert questions_to_prove(3, 8, 60) == 109
    assert mcnemar_exact(round(3 * 109 / 60), round(8 * 109 / 60)).p_value < 0.05
    assert mcnemar_exact(round(3 * 108 / 60), round(8 * 108 / 60)).p_value >= 0.05


def test_s7_unified_sample_size_helpers_single_source_of_truth():
    for target in (5.0, 10.0, 20.0, 25.0):
        assert questions_for_target(target) == min_questions_best_case(target)
    for b, c, n in [(1, 3, 20), (3, 8, 60), (2, 2, 10), (0, 1, 12)]:
        assert questions_to_prove(b, c, n) == questions_to_prove_rates(b, c, n)
    assert floor_on_disagreements(0.05) == 6


def test_s7_resolvable_lift_is_monotonic_in_break_rate():
    """Higher break_rate adds noise and lowers statistical power, so
    gates.resolvable_lift must NEVER flip from FAIL to PASS as break_rate
    increases (the perverse inversion bug), and must handle break_rate=0.0.
    """
    # The exact inversion case: n=29, target=6.9 failed at br=0.02 but
    # perversely PASSED at br=0.10 and br=0.20 under old expected_disagreements.
    for br in (0.0, 0.02, 0.05, 0.10, 0.20, 0.30):
        assert not resolvable_lift(29, target_points=6.9, break_rate=br).passed, br

    # Broad monotonicity sweep: once a gate fails at some break_rate, it must
    # stay failed for every higher break_rate.
    for n in (18, 29, 60, 104, 200, 596):
        for pts in (5.0, 6.9, 10.0, 20.0, 50.0):
            seen_fail = False
            for br in (0.0, 0.01, 0.02, 0.05, 0.10, 0.15, 0.20, 0.30):
                passed = resolvable_lift(n, target_points=pts, break_rate=br).passed
                if seen_fail:
                    assert not passed, (
                        f"perverse break_rate inversion at n={n}, pts={pts}, br={br}"
                    )
                if not passed:
                    seen_fail = True
                ok_direct, _, _ = can_resolve(n, pts, br)
                assert passed == ok_direct


# ---------------------------------------------------------------------------
# VM-02: K=1 never prints "copies, not samples"
# ---------------------------------------------------------------------------

def test_vm02_k1_pooled_single_rep_never_prints_copy_warning():
    """CLI pools even a single repetition via pool([single]), tagging ids with
    #rep0. For max_reps <= 1, both reps_identical and reps_correctness_stable
    must return None and summary() must NEVER print the copy warning.
    """
    base = _eval_report(
        [("q1", False), ("q2", True)],
        answers={"q1": "SELECT 1", "q2": "SELECT 2"},
    )
    cand = _eval_report(
        [("q1", True), ("q2", True)],
        answers={"q1": "SELECT 10", "q2": "SELECT 2"},
    )
    pooled_k1 = ablate(pool([base]), pool([cand]))
    assert pooled_k1.n_reps == 1
    assert pooled_k1.reps_identical is None
    assert pooled_k1.reps_correctness_stable is None
    assert "copies, not samples" not in pooled_k1.summary()

    # Genuine K=3 copies still warn as intended.
    pooled_k3 = ablate(pool([base, base, base]), pool([cand, cand, cand]))
    assert pooled_k3.n_reps == 3
    assert pooled_k3.reps_identical is True
    assert pooled_k3.reps_correctness_stable == 1.0
    assert "copies, not samples" in pooled_k3.summary()


# ---------------------------------------------------------------------------
# S11: metrics clamping, validation, and independent_difference_interval domain
# ---------------------------------------------------------------------------

def test_s11_metrics_clamping_validation_and_independent_difference_domain():
    # Strict [0.0, 1.0] clamping across boundary k=0 and k=n
    for n in (1, 2, 10, 100, 10000):
        lo0, hi0 = wilson_interval(0, n)
        lon, hin = wilson_interval(n, n)
        assert 0.0 <= lo0 <= hi0 <= 1.0 and lo0 == 0.0
        assert 0.0 <= lon <= hin <= 1.0 and hin == 1.0

    # Validation rejects invalid counts
    for bad_k, bad_n in [(-1, 5), (6, 5), (0, -1), (1, 0)]:
        with pytest.raises(ValueError):
            wilson_interval(bad_k, bad_n)
    for bad_b, bad_c in [(-1, 0), (0, -1), (-2, -3)]:
        with pytest.raises(ValueError):
            mcnemar_exact(bad_b, bad_c)
    for bad_args in [(-1, 0, 5), (0, -1, 5), (3, 3, 5), (0, 0, -1)]:
        with pytest.raises(ValueError):
            paired_difference_interval(*bad_args)

    # Newcombe helper sanity
    nl, nh = newcombe_paired_interval(5, 1, 6, 8)
    assert -1.0 <= nl <= (6 - 1) / 20 <= nh <= 1.0

    # independent_difference_interval domain is [-2.0, 2.0]:
    # +0.8 on curate minus -0.8 on holdout = +1.6 (must NOT invert to (low > 1.0, 1.0)!)
    lo, hi = independent_difference_interval((0, 8, 10), (8, 0, 10))
    assert -2.0 <= lo <= 1.6 <= hi <= 2.0
    assert lo < hi
    # Opposite direction: -0.9 minus +0.9 = -1.8
    lo2, hi2 = independent_difference_interval((9, 0, 10), (0, 9, 10))
    assert -2.0 <= lo2 <= -1.8 <= hi2 <= 2.0
    assert lo2 < hi2
    # Empty arm returns maximal [-2.0, 2.0]
    assert independent_difference_interval((0, 0, 0), (0, 2, 10)) == (-2.0, 2.0)


# ---------------------------------------------------------------------------
# S11: routing clustered CI, Precision/F1, unified case, multi-join extraction
# ---------------------------------------------------------------------------

def test_s11_routing_clustered_ci_wider_than_pooled_wilson():
    """10 questions each needing 5 tables (50 total gold tables). 5 questions
    hit all 5 tables and 5 questions miss all 5 (intra-cluster correlation = 1).
    Question-level clustered CI must reflect n=10 questions, not n=50 tables.
    """
    gold_tables = "|".join(f"ds.t{j}" for j in range(5))
    rows = [
        (f"q{i}", "?", gold_tables, gold_tables if i < 5 else "ds.wrong")
        for i in range(10)
    ]
    report = evaluate_routing_sets(rows)
    pooled_lo, pooled_hi = wilson_interval(25, 50)
    q_lo, q_hi = wilson_interval(5, 10)

    assert report.table_recall.point == pytest.approx(0.5)
    assert report.table_recall.width > (pooled_hi - pooled_lo) * 1.5
    assert report.table_recall.width >= (q_hi - q_lo)


def test_s11_routing_precision_f1_penalize_dumping_all_tables():
    """A router that dumps all 20 warehouse tables scores 100% recall/coverage
    but terrible Precision and F1, exposing the degenerate strategy.
    """
    all_tables = "|".join(f"ds.t{i}" for i in range(20))
    rows = [
        ("q1", "?", "ds.t0|ds.t1", all_tables),
        ("q2", "?", "ds.t2|ds.t3", all_tables),
    ]
    report = evaluate_routing_sets(rows)
    assert report.coverage.point == 1.0
    assert report.table_recall.point == 1.0
    assert report.table_precision.point == pytest.approx(4 / 40)
    assert report.table_f1 == pytest.approx(2 * 0.1 * 1.0 / 1.1)
    assert report.macro_precision == pytest.approx(0.1)
    assert report.macro_f1 == pytest.approx(2 * 0.1 * 1.0 / 1.1)
    text = report.summary()
    assert "table precision" in text
    assert "table F1" in text


def test_s11_routing_unified_case_sensitivity_and_multi_join_extraction(tmp_path):
    # Single-table routing, snapping, and multi-table routing all normalize lowercase.
    assert normalize_table_name("`Proj`.`Sales`.`Orders`") == "sales.orders"
    single = evaluate_routing(
        [("q1", "?", "Sales.Orders", "SALES.ORDERS")],
        catalog={"Sales.Orders"},
    )
    assert single.results[0].table_correct is True
    assert snap_to_catalog("Sales.Order", {"Sales.Orders"}) == ("sales.orders", True)

    multi = evaluate_routing_sets([("q1", "?", "Sales.Orders|Sales.Items", "SALES.ITEMS|sales.orders")])
    assert multi.results[0].exact is True
    assert multi.results[0].gold_tables == ("sales.items", "sales.orders")

    # load_routing_golds extracts ALL joined tables and strips CTE aliases.
    golds_csv = tmp_path / "golds.csv"
    golds_csv.write_text(
        "id,question,gold_sql\n"
        'q1,"?",'
        '"WITH recent AS (SELECT * FROM sales.orders) '
        'SELECT * FROM recent r JOIN sales.items i ON r.id = i.order_id '
        'LEFT JOIN `proj`.`crm`.`users` u ON r.user_id = u.id"\n'
        'q2,"?","SELECT COUNT(*) FROM ops.jobs"\n'
    )
    loaded = load_routing_golds(str(golds_csv))
    assert loaded == [
        ("q1", "sales.orders|sales.items|crm.users"),
        ("q2", "ops.jobs"),
    ]
    # routing_gate checks every joined table against the catalog
    gate_missing = routing_gate(loaded, catalog={"sales.orders", "ops.jobs"})
    assert gate_missing["uncatalogued"]["golds"] == ["crm.users", "sales.items"]
    assert gate_missing["uncatalogued"]["questions"] == 1
    gate_complete = routing_gate(
        loaded, catalog={"Sales.Orders", "sales.items", "crm.users", "ops.jobs"}
    )
    assert gate_complete["uncatalogued"]["golds"] == []


# ---------------------------------------------------------------------------
# S11: perturb.py multi-file distinct replacement counter & deterministic ties
# ---------------------------------------------------------------------------

def test_s11_perturb_multifile_counter_catches_unmatched_replacement():
    """If replacement 0 matches in two files while replacement 1 matches
    nowhere, Perturbation.apply must fail (matched 1 of 2) instead of counting
    the duplicate match of replacement 0 as 2 hits.
    """
    spec = Spec(root=pathlib.Path("(test)"))
    spec.schemas["shop.orders"] = TableSchema(columns={})
    spec.rules.append(("00-a.md", "- Revenue uses sale_price."))
    spec.rules.append(("01-b.md", "- Revenue uses sale_price too."))

    p = Perturbation(
        name="two-replacements",
        breaks="requires both replacements",
        replacements=(
            ("sale_price", "net_price"),
            ("NONEXISTENT_TOKEN", "something"),
        ),
    )
    with pytest.raises(SystemExit) as exc:
        p.apply(spec)
    assert "matched 1 of 2" in str(exc.value)

    # When both distinct replacements match across different files, it succeeds.
    spec.rules.append(("02-c.md", "- Has NONEXISTENT_TOKEN here."))
    damaged = p.apply(spec)
    assert "net_price" in damaged.rules[0][1]
    assert "something" in damaged.rules[2][1]


def test_s11_perturb_rename_column_tie_breaking_deterministic_across_hash_seeds():
    """On an exact frequency tie between snake_case columns, _rename_a_column
    must pick the exact same column across different PYTHONHASHSEED values.
    """
    text = "- zebra_col maps to x\n- alpha_col maps to y\n- middle_col maps to z\n"
    assert "alpha_col_code" in _rename_a_column(text)

    outputs = set()
    for seed in ("1", "2", "42", "99999"):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from context_lift.perturb import _rename_a_column; "
                f"print(_rename_a_column({text!r}))",
            ],
            env={"PYTHONHASHSEED": seed, "PYTHONPATH": str(pathlib.Path(__file__).resolve().parents[1] / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.add(proc.stdout.strip())
    assert len(outputs) == 1
    assert "alpha_col_code" in next(iter(outputs))
