# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Whether a gold set can resolve anything, before a round is paid for.

The gap this fills. A round reports NOT PROVEN honestly and never says
whether it COULD have reported anything else. Five paid rounds on one
enterprise estate were unresolvable by construction, and the tool's only
comment on set size was a rule of thumb at `classes.py:46` -- a set resolves
a lift above about `100/sqrt(n)` points -- applied to item-level
leave-one-out and never to a round. At n = 29 that rule says 18.6 points and
the exact answer is 30, so it flatters a small set by about 1.6x.

The hard floor, which needs no assumptions at all. A round is scored with the
exact McNemar test: of the questions that DISAGREE between the two arms, how
lopsided is the split. A question right in both arms carries no information
and neither does one wrong in both. With `d` disagreements all falling one
way the two-sided p is `2 * (1/2)^d`:

    d = 4  ->  p = 0.1250   cannot reach 0.05, whatever happens
    d = 5  ->  p = 0.0625   cannot reach 0.05, whatever happens
    d = 6  ->  p = 0.0312   reaches 0.05, but only if ALL SIX agree

So six unanimous disagreements is the cheapest significant result that
exists, and a design whose EXPECTED disagreement count is under six is
hopeless however the context is written. That is what `gates.resolvable_lift`
refuses on, because it rests on arithmetic rather than on an assumed effect
size.

`scripts/resolvable_lift.py` is the human-drivable view of the same maths and
imports from here, so the gate and the report cannot drift.
"""
from __future__ import annotations

import math
import threading
from functools import lru_cache

from .metrics import betainc, mcnemar_exact


def _log_choose(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def _binom_tail_low(d: int, k: int, prob: float) -> float:
    """P(X <= k) for X ~ Binomial(d, prob), computed in O(1) via the
    regularized incomplete beta function I_{1-p}(d - k, k + 1).

    Handles degenerate probabilities prob <= 0.0 and prob >= 1.0 cleanly so
    break_rate == 0.0 (or fix_rate == 0.0) never raises a domain error.
    """
    if k < 0:
        return 0.0
    if k >= d:
        return 1.0
    if prob <= 0.0:
        return 1.0
    if prob >= 1.0:
        return 0.0
    return betainc(float(d - k), float(k + 1), 1.0 - prob)


@lru_cache(maxsize=None)
def two_sided_p(fixed: int, broke: int) -> float:
    """The exact McNemar p, the same sign test `ablate` scores a round with.

    Up to 60 disagreements this delegates to `metrics.mcnemar_exact`.
    Above 60 it uses the O(1) regularized incomplete beta identity
    P(Binomial(d, 0.5) <= k) = I_{0.5}(d - k, k + 1), which matches the exact
    integer binomial sum to ~1e-14 without thousand-digit integer arithmetic.
    """
    if fixed < 0 or broke < 0:
        raise ValueError(f"require fixed >= 0 and broke >= 0, got ({fixed}, {broke})")
    d = fixed + broke
    if d == 0:
        return 1.0
    if d <= 60:
        return mcnemar_exact(fixed, broke).p_value
    k = min(fixed, broke)
    return min(1.0, 2.0 * _binom_tail_low(d, k, 0.5))


def floor_on_disagreements(alpha: float = 0.05) -> int:
    """Fewest disagreements that can reach strict `p < alpha` even when unanimous."""
    if not 0.0 < alpha < 1.0:
        raise ValueError(f"alpha must be in (0, 1), got {alpha}")
    d = 1
    while two_sided_p(d, 0) >= alpha:
        d += 1
    return d


# Cached incremental table of McNemar rejection thresholds k(d, alpha).
# Because k(d + 1) is always either k(d) or k(d) + 1, building the entire
# table up to max_d takes O(max_d) total time (each step is O(1) via betainc)
# instead of O(max_d^3). Guarded by a lock for multi-threaded callers.
_THRESHOLD_TABLES: dict[float, list[int]] = {}
_THRESHOLD_LOCK = threading.Lock()


def _reject_thresholds_up_to(max_d: int, alpha: float) -> list[int]:
    """Return cached list `t` where `t[d]` is the largest minority count
    `k <= d // 2` with strict `two_sided_p(k, d - k) < alpha`, or -1 if none."""
    if not 0.0 < alpha < 1.0:
        raise ValueError(f"alpha must be in (0, 1), got {alpha}")
    with _THRESHOLD_LOCK:
        table = _THRESHOLD_TABLES.setdefault(alpha, [-1])
        while len(table) <= max_d:
            d = len(table)
            prev = table[-1]
            cand = prev + 1
            if cand <= d // 2 and two_sided_p(cand, d - cand) < alpha:
                table.append(cand)
            elif prev >= 0 and prev <= d // 2 and two_sided_p(prev, d - prev) < alpha:
                table.append(prev)
            else:
                table.append(-1)
        return list(table)


def _reject_threshold(d: int, alpha: float) -> int:
    """Largest minority count that still reaches `alpha` with d disagreements."""
    if d < 0:
        return -1
    return _reject_thresholds_up_to(d, alpha)[d]


def _reject_given_d_with_k(d: int, k: int, share_fixed: float) -> float:
    """Chance a round with exactly d disagreements reaches `alpha`, given its
    cached rejection threshold `k`."""
    if k < 0:
        return 0.0
    low = _binom_tail_low(d, k, share_fixed)
    high = _binom_tail_low(d, k, 1.0 - share_fixed)
    return min(1.0, low + high)


def _reject_given_d(d: int, share_fixed: float, alpha: float) -> float:
    """Chance a round with exactly d disagreements reaches `alpha`.

    Both tails of one binomial: the split is lopsided enough toward fixed,
    or lopsided enough toward broke.
    """
    return _reject_given_d_with_k(d, _reject_threshold(d, alpha), share_fixed)


def power(n: int, fix_rate: float, break_rate: float,
          alpha: float = 0.05) -> float:
    """Chance a round of n questions reaches `alpha`, computed exactly.

    Split in two so it stays fast at large n: first how many questions
    disagree between the arms, then how lopsided that split is. Handles
    `break_rate == 0.0` (and `fix_rate == 0.0`) cleanly without domain errors.
    """
    if n < 0:
        raise ValueError(f"n must be >= 0, got {n}")
    if fix_rate < 0.0 or break_rate < 0.0:
        raise ValueError(
            f"fix_rate and break_rate must be >= 0, got ({fix_rate}, {break_rate})"
        )
    disagree = fix_rate + break_rate
    if disagree <= 0.0 or disagree > 1.0 + 1e-12:
        raise ValueError("fix_rate + break_rate must be in (0, 1]")
    if n == 0:
        return 0.0
    disagree = min(1.0, disagree)
    share_fixed = fix_rate / disagree
    thresh = _reject_thresholds_up_to(n, alpha)
    if disagree >= 1.0:
        # Every question moves, so the disagreement count is n with certainty.
        return _reject_given_d_with_k(n, thresh[n], share_fixed)

    # Restrict outer sum to the active binomial support around n * disagree.
    mu = n * disagree
    sd = math.sqrt(n * disagree * (1.0 - disagree))
    d_lo = max(0, int(math.floor(mu - 12.0 * sd - 20.0)))
    d_hi = min(n, int(math.ceil(mu + 12.0 * sd + 20.0)))
    log_dis = math.log(disagree)
    log_1m = math.log1p(-disagree)
    lg_n = math.lgamma(n + 1)
    out = 0.0
    for d in range(d_lo, d_hi + 1):
        k = thresh[d]
        if k < 0:
            continue
        log_p = (lg_n - math.lgamma(d + 1) - math.lgamma(n - d + 1)
                 + d * log_dis + (n - d) * log_1m)
        if log_p < -60.0:
            continue
        out += math.exp(log_p) * _reject_given_d_with_k(d, k, share_fixed)
    return min(1.0, out)


def rates_for(points: float, break_rate: float = 0.02, *, strict: bool = False) -> tuple[float, float]:
    """(fix rate, break rate) for a target lift in percentage points.

    A paired net lift of `points / 100` with break probability `break_rate`
    requires `fix_rate = points / 100 + break_rate`, which is feasible iff
    `points / 100 + 2 * break_rate <= 1`.
    - When `strict=True`, raises `ValueError` on mathematically infeasible
      `(points, break_rate)` pairs instead of silently altering either rate.
    - When `strict=False` (default, used for synthetic 100-point targets),
      caps `break_rate` at `(1 - points / 100) / 2` so `fix_rate - break_rate`
      never silently shrinks the requested `points`.
    """
    if break_rate < 0.0 or break_rate > 0.5:
        raise ValueError(f"break_rate must be in [0, 0.5], got {break_rate}")
    if points < 0.0 or points > 100.0:
        raise ValueError(f"points must be in [0, 100], got {points}")
    delta = points / 100.0
    if delta + 2.0 * break_rate > 1.0 + 1e-12:
        if strict:
            raise ValueError(
                f"infeasible target lift +{points:g} points with break_rate={break_rate}: "
                f"maximum achievable lift is +{(1.0 - 2.0 * break_rate) * 100:.1f} points"
            )
        clamped_break = max(0.0, (1.0 - delta) / 2.0)
        return min(1.0, delta + clamped_break), clamped_break
    return min(1.0, delta + break_rate), break_rate


def smallest_resolvable(n: int, break_rate: float = 0.02,
                        alpha: float = 0.05, want: float = 0.80) -> float | None:
    """Smallest lift, in points, this n reaches `want` power on.

    `break_rate` is the share of questions the context damages. 2% is a
    conservative rounded baseline informed by the BEAVER holdout
    (19 broken observations across 1,779 pooled holdout reps, ~1.1% per
    observation across 596 questions).
    """
    if break_rate < 0.0 or break_rate > 0.5:
        raise ValueError(f"break_rate must be in [0, 0.5], got {break_rate}")
    if n <= 0:
        return None
    for points in range(1, 101):
        fix_rate = points / 100.0 + break_rate
        if fix_rate + break_rate > 1.0 + 1e-12:
            return None
        if power(n, min(fix_rate, 1.0 - break_rate), break_rate, alpha) >= want:
            return float(points)
    return None


def questions_needed(points: float, break_rate: float = 0.02,
                     alpha: float = 0.05, want: float = 0.80,
                     cap: int = 1500) -> int | None:
    """Guaranteed smallest n <= cap that reaches `want` (default 80%) exact
    McNemar power on a lift of `points` percentage points.

    Returns `None` when `points / 100 + 2 * break_rate > 1` (impossible lift
    for that break rate) or when no `n <= cap` reaches `want` power.

    Uses a sliding-window binomial DP scan over n = 1..cap rather than binary
    search, because discrete exact McNemar power exhibits a non-monotone
    sawtooth (especially near disagree == 1.0) that causes binary search to
    miss the true smallest n or spuriously return None. Runs in O(cap * sqrt(cap))
    (< 0.1s for cap = 1500).
    """
    if points <= 0.0 or points > 100.0 or cap <= 0:
        return None
    if break_rate < 0.0 or break_rate > 0.5:
        raise ValueError(f"break_rate must be in [0, 0.5], got {break_rate}")
    if not 0.0 < want <= 1.0:
        raise ValueError(f"want must be in (0, 1], got {want}")
    if points / 100.0 + 2.0 * break_rate > 1.0 + 1e-12:
        return None
    fix_rate, br = rates_for(points, break_rate, strict=True)
    disagree = fix_rate + br
    if disagree <= 0.0 or fix_rate <= br:
        return None

    thresh = _reject_thresholds_up_to(cap, alpha)
    share_fixed = fix_rate / disagree
    rej = [_reject_given_d_with_k(d, thresh[d], share_fixed) for d in range(cap + 1)]

    if disagree >= 1.0:
        for n in range(1, cap + 1):
            if rej[n] >= want:
                return n
        return None

    # Sliding-window binomial DP: pmf[i] = P(Binomial(n, disagree) = lo_d + i).
    pmf = [1.0]
    lo_d = 0
    hi_d = 0
    q_dis = 1.0 - disagree
    for n in range(1, cap + 1):
        new_hi = hi_d + 1
        new_pmf = [0.0] * (new_hi - lo_d + 1)
        for i, val in enumerate(pmf):
            if val > 1e-18:
                new_pmf[i] += val * q_dis
                new_pmf[i + 1] += val * disagree
        new_lo = lo_d
        while new_lo < new_hi and new_pmf[0] < 1e-18:
            new_pmf.pop(0)
            new_lo += 1
        while new_hi > new_lo and new_pmf[-1] < 1e-18:
            new_pmf.pop()
            new_hi -= 1
        pmf, lo_d, hi_d = new_pmf, new_lo, new_hi

        pw = 0.0
        for i, val in enumerate(pmf):
            r = rej[lo_d + i]
            if r:
                pw += val * r
        if pw >= want - 1e-12 and power(n, fix_rate, br, alpha) >= want:
            return n
    return None


def min_questions_best_case(target_points: float, alpha: float = 0.05,
                            cap: int = 5000) -> int | None:
    """Single source of truth for the best-case question count floor: assumes
    every moved question is fixed and none breaks (break_rate = 0), so
    `floor_on_disagreements(alpha)` unanimous fixes is the absolute minimum
    needed to reach significance at `alpha`.
    """
    if target_points <= 0.0:
        return None
    floor = floor_on_disagreements(alpha)
    size = int(math.ceil(floor / (target_points / 100.0)))
    return size if size <= cap else None


def questions_to_prove_rates(b: int, c: int, n: int, alpha: float = 0.05,
                             cap: int = 5000) -> int | None:
    """Single source of truth for the ~50%-power threshold sample size: scales
    observed discordant counts `(b, c)` out of `n` questions until the exact
    McNemar test on the scaled point counts `(round(b*size/n), round(c*size/n))`
    crosses strict `p < alpha`.

    Note: this is the minimum sample size at which an observed swing of the
    same rates becomes barely significant (roughly 50% power at the boundary).
    For 80% design power before running an evaluation, use `questions_needed`.

    Scans sequentially from n..cap using the cached O(1) rejection threshold
    table so discrete rounding sawtooths in round(b * size / n) vs
    round(c * size / n) never fool a binary search into skipping the true
    smallest size.
    """
    if n <= 0 or b == c or cap < n:
        return None
    if b < 0 or c < 0 or b + c > n:
        raise ValueError(
            f"require b >= 0, c >= 0, n > 0, and b + c <= n; got ({b}, {c}, {n})"
        )
    max_d = round((b + c) * cap / n) + 2
    thresh = _reject_thresholds_up_to(max_d, alpha)
    for size in range(n, cap + 1):
        rb = round(b * size / n)
        rc = round(c * size / n)
        d = rb + rc
        if d <= 0:
            continue
        k = thresh[d]
        if k >= 0 and min(rb, rc) <= k:
            # Verify strict `< alpha` (matching exact McNemar p < 0.05 convention)
            if two_sided_p(rb, rc) < alpha:
                return size
    return None


def expected_disagreements(n: int, points: float,
                           break_rate: float = 0.02) -> float:
    """How many questions are expected to move at all (fixed + broken).

    Reported for transparency beside exact power. Do NOT gate resolvability on
    raw disagreement count alone: increasing break_rate inflates raw
    disagreements while DECREASING statistical power. Use `can_resolve`
    instead.
    """
    fix_rate, br = rates_for(points, break_rate)
    return n * (fix_rate + br)


# The effect a round is assumed to be paying to see, unless it says otherwise.
# From `docs/CASE_STUDY.md`: the leak-checked worked-example bank moved an
# enterprise warehouse 13.3% to 20.2% on a 596-question reserved half.
DEFAULT_TARGET_POINTS = 6.9

# Conservative rounded break-rate baseline (~1.1% observed across 1,779 pooled
# holdout reps on the 596-question BEAVER holdout: 19 broken observations).
DEFAULT_BREAK_RATE = 0.02

# Minimum exact McNemar power required by the `resolvable_lift` gate before
# paying for a round. Checked at BOTH break_rate=0.0 (best-case ceiling) and
# the assumed break_rate so increasing break_rate can never perversely turn a
# failing gate into a passing one.
MIN_RESOLVABLE_POWER = 0.20


def can_resolve(n: int, target_points: float = DEFAULT_TARGET_POINTS,
                break_rate: float = DEFAULT_BREAK_RATE, alpha: float = 0.05,
                min_power: float = MIN_RESOLVABLE_POWER) -> tuple[bool, float, float]:
    """Single source of truth for whether `n` questions can resolve
    `target_points` at `break_rate`.

    Returns `(resolvable, power_at_break_rate, best_case_power_at_zero_breaks)`.
    Requiring BOTH `best_case_power >= min_power` and
    `power_at_break_rate >= min_power` guarantees monotonicity in `break_rate`:
    more broken questions can never make an underpowered set pass.
    """
    if n <= 0 or target_points <= 0.0 or target_points > 100.0:
        return False, 0.0, 0.0
    if break_rate < 0.0 or break_rate > 0.5:
        raise ValueError(f"break_rate must be in [0, 0.5], got {break_rate}")
    best_case = power(n, *rates_for(target_points, 0.0), alpha=alpha)
    # Infeasible target/break_rate combination (fix_rate + break_rate > 1):
    # allow only synthetic total-effect target_points == 100 at the default
    # break_rate (where zero breaks is the unique physically feasible rate).
    if target_points / 100.0 + 2.0 * break_rate > 1.0 + 1e-12:
        if target_points >= 100.0 and break_rate <= DEFAULT_BREAK_RATE:
            reached = best_case
        else:
            return False, 0.0, best_case
    else:
        reached = power(n, *rates_for(target_points, break_rate, strict=True), alpha=alpha)
    resolvable = best_case >= min_power and reached >= min_power
    return resolvable, reached, best_case
