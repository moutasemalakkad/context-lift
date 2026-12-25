# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Statistics for reporting eval results: proportions with confidence
intervals, and a paired significance test for comparing two systems.

Why this module exists: an accuracy like "19/35 = 54%" is a point estimate
from a noisy process. Reporting it bare invites over-reading a number that a
35-question sample can barely pin down. Every rate here ships with a Wilson
score interval, and two systems are compared with McNemar's exact test rather
than by eyeballing which number is bigger.

Why hand-rolled, not statsmodels/scipy:
- statsmodels.proportion_confint(method="wilson") and
  contingency_tables.mcnemar(exact=True) give the identical numbers, and for
  a one-off analysis script they'd be the right call.
- But this is a library others install. statsmodels pulls scipy + numpy +
  pandas to provide ~40 lines of math, which would make `make test` and
  `make example` require the whole scientific stack from a fresh clone (and
  in some locked-down environments that stack isn't even reachable). The
  pure-stdlib core keeps the install story to "Python 3.10+".
- The risk of hand-rolled stats is subtly-wrong math, so it's retired: the
  numbers are pinned to a published reference (Wilson 19/35 -> [0.382,
  0.695]) AND an optional parity test asserts equality with statsmodels when
  it happens to be installed (see tests/test_metrics.py). Trusted numbers,
  zero runtime deps.

The inverse-normal is a stdlib rational approximation; the McNemar p-value is
an exact binomial sum via math.comb. References: Wilson (1927) for the score
interval, McNemar (1947) for the paired test.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
import math
import random


@dataclass(frozen=True)
class Proportion:
    """A success rate k/n with a Wilson score confidence interval.

    point/low/high are in [0, 1]. Carry this instead of a bare float so a
    report can always show the interval next to the rate.
    """
    k: int
    n: int
    point: float
    low: float
    high: float

    @property
    def width(self) -> float:
        """Interval width: a one-number read on how much the sample pins
        the rate down. Wide width means 'too few questions to conclude'."""
        return self.high - self.low


@dataclass(frozen=True)
class McNemarResult:
    """Outcome of McNemar's exact paired test (or paired cluster inference) on
    two systems' per-item correctness. `b` = first right & second wrong (or
    clusters with net decrease), `c` = first wrong & second right (or clusters
    with net increase); concordant pairs carry no signal."""
    b: int
    c: int
    p_value: float


# Acklam's rational approximation to the inverse normal CDF, accurate to
# ~1.15e-9 over the open interval. Turns a confidence level into a z
# multiplier without SciPy. Constants are from the published algorithm.
_A = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
      1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
_B = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
      6.680131188771972e+01, -1.328068155288572e+01]
_C = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
      -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
_D = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
      3.754408661907416e+00]


def inverse_normal_cdf(p: float) -> float:
    """Return z such that the standard normal CDF Phi(z) == p.

    Defined on the open interval 0 < p < 1; the bounds map to +/-inf and are
    rejected so callers don't silently get a garbage z.
    """
    if not 0.0 < p < 1.0:
        raise ValueError(f"p must be in (0, 1), got {p}")
    plow, phigh = 0.02425, 1 - 0.02425
    if p < plow:
        q = math.sqrt(-2 * math.log(p))
        return ((((((_C[0] * q + _C[1]) * q + _C[2]) * q + _C[3]) * q + _C[4]) * q + _C[5])
                / ((((_D[0] * q + _D[1]) * q + _D[2]) * q + _D[3]) * q + 1))
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return ((((((_A[0] * r + _A[1]) * r + _A[2]) * r + _A[3]) * r + _A[4]) * r + _A[5]) * q
                / (((((_B[0] * r + _B[1]) * r + _B[2]) * r + _B[3]) * r + _B[4]) * r + 1))
    q = math.sqrt(-2 * math.log(1 - p))
    return -((((((_C[0] * q + _C[1]) * q + _C[2]) * q + _C[3]) * q + _C[4]) * q + _C[5])
             / ((((_D[0] * q + _D[1]) * q + _D[2]) * q + _D[3]) * q + 1))


def z_for_confidence(confidence: float = 0.95) -> float:
    """Two-sided z multiplier for a confidence level (0.95 -> ~1.95996).

    Two-sided splits the leftover mass across both tails, so it looks up the
    (1 + confidence)/2 quantile, not the `confidence` quantile.
    """
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")
    return inverse_normal_cdf((1 + confidence) / 2)


def _betacf(a: float, b: float, x: float) -> float:
    """Lentz's continued fraction for the regularized incomplete beta function."""
    max_iter = 200
    eps = 3e-15
    fpmin = 1e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b) in pure stdlib Python.

    Accurate to ~1e-14 across the domain; feeds both exact binomial CDFs
    (power.py) and Student's t CDFs (cluster-level paired inference).
    """
    if not (math.isfinite(a) and math.isfinite(b)) or a <= 0.0 or b <= 0.0:
        raise ValueError(f"betainc requires finite a > 0 and b > 0, got a={a}, b={b}")
    if math.isnan(x):
        raise ValueError("betainc requires non-NaN x")
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = (
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log1p(-x)
    )
    bt = 0.0 if log_bt < -745.0 else math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return min(1.0, max(0.0, bt * _betacf(a, b, x) / a))
    return min(1.0, max(0.0, 1.0 - bt * _betacf(b, a, 1.0 - x) / b))


def student_t_two_sided_p(t_stat: float, df: float) -> float:
    """Exact two-sided p-value for Student's t distribution with `df` degrees of freedom."""
    if math.isnan(t_stat) or math.isnan(df):
        raise ValueError(f"student_t_two_sided_p requires non-NaN inputs, got t_stat={t_stat}, df={df}")
    if df <= 0.0:
        return 1.0
    if math.isinf(t_stat):
        return 0.0
    if math.isinf(df):
        return min(1.0, max(0.0, math.erfc(abs(t_stat) / math.sqrt(2.0))))
    x = df / (df + t_stat * t_stat)
    return min(1.0, max(0.0, betainc(df / 2.0, 0.5, x)))


def student_t_critical(df: float, confidence: float = 0.95) -> float:
    """Two-sided critical value t_{1 - alpha/2, df} via monotone bisection."""
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")
    if math.isnan(df) or df <= 0.0:
        raise ValueError(f"df must be positive, got {df}")
    if math.isinf(df):
        return z_for_confidence(confidence)
    alpha = 1.0 - confidence
    lo, hi = 0.0, 1.0
    while student_t_two_sided_p(hi, df) > alpha:
        hi *= 2.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if student_t_two_sided_p(mid, df) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def wilson_interval_rate(p: float, n_eff: float,
                         confidence: float = 0.95) -> tuple[float, float]:
    """Wilson score interval for a rate `p` in [0, 1] with effective sample
    size `n_eff >= 0`. Strictly clamped to [0.0, 1.0]."""
    if not (0.0 <= p <= 1.0):
        raise ValueError(f"rate p must be in [0, 1], got {p}")
    if n_eff < 0.0 or not math.isfinite(n_eff):
        raise ValueError(f"n_eff must be finite and >= 0, got {n_eff}")
    if n_eff == 0.0:
        return (0.0, 1.0)
    z = z_for_confidence(confidence)
    z2 = z * z
    denom = 1.0 + z2 / n_eff
    center = (p + z2 / (2.0 * n_eff)) / denom
    margin = (z * math.sqrt(max(0.0, p * (1.0 - p) / n_eff + z2 / (4.0 * n_eff * n_eff)))) / denom
    low = 0.0 if p == 0.0 else max(0.0, min(1.0, center - margin))
    high = 1.0 if p == 1.0 else max(0.0, min(1.0, center + margin))
    return (low, high)


def wilson_interval(k: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Wilson score interval for k successes in n trials.

    Preferred over the normal approximation p +/- z*sqrt(p(1-p)/n): that one
    produces impossible bounds (<0 or >1) near the extremes and is too narrow
    at small n. Wilson inverts the score test instead, so it stays inside
    [0, 1] and behaves at small n. n == 0 returns the maximally-ignorant
    [0, 1] rather than dividing by zero.

    Validates 0 <= k <= n and clamps bounds strictly to [0.0, 1.0] against
    IEEE-754 floating-point drift at k == 0 or k == n.
    """
    if n < 0 or k < 0 or k > n:
        raise ValueError(f"require 0 <= k <= n, got k={k}, n={n}")
    if n == 0:
        return (0.0, 1.0)
    return wilson_interval_rate(k / n, float(n), confidence)


def proportion(k: int, n: int, confidence: float = 0.95) -> Proportion:
    """Build a Proportion: the rate k/n with its Wilson interval.

    The single call a report uses to turn raw counts into a rate-with-CI.
    """
    low, high = wilson_interval(k, n, confidence)
    point = k / n if n else 0.0
    return Proportion(k=k, n=n, point=point, low=low, high=high)


def clustered_proportion(
    hits_per_cluster: Sequence[int],
    sizes_per_cluster: Sequence[int],
    confidence: float = 0.95,
) -> Proportion:
    """Ratio-estimator proportion with a cluster-level Rao-Scott Wilson CI.

    Repeated observations within one question (either K repetitions or multiple
    table mentions) are correlated, so a pooled Wilson interval over total
    observations understates CI width by up to sqrt(K). Computes Cochran's
    cluster-robust ratio variance to derive an effective sample size
    `n_eff <= total_size`, then builds a Wilson interval at `n_eff` (strictly
    in [0, 1], falling back to `n_clusters` effective trials at boundary rates
    0 or 1).
    """
    active = [(int(h), int(m)) for h, m in zip(hits_per_cluster, sizes_per_cluster) if int(m) > 0]
    total_hits = sum(h for h, _ in active)
    total_size = sum(m for _, m in active)
    if total_size == 0 or not active:
        return Proportion(k=0, n=0, point=0.0, low=0.0, high=1.0)
    p_hat = total_hits / total_size
    n_clusters = len(active)
    if n_clusters == 1:
        n_eff = 1.0
    else:
        v_srs = p_hat * (1.0 - p_hat) / total_size
        if v_srs <= 0.0:
            # Boundary rate (0 or 1): worst-case rho = 1 gives 1 effective
            # trial per cluster rather than per observation.
            n_eff = float(n_clusters)
        else:
            sum_sq = sum((h - p_hat * m) ** 2 for h, m in active)
            v_cluster = (n_clusters / ((n_clusters - 1) * total_size * total_size)) * sum_sq
            deff = max(1.0, v_cluster / v_srs)
            n_eff = min(float(total_size), total_size / deff)
    low, high = wilson_interval_rate(min(1.0, max(0.0, p_hat)), n_eff, confidence)
    return Proportion(k=total_hits, n=total_size, point=p_hat, low=low, high=high)


def mcnemar_exact(b: int, c: int) -> McNemarResult:
    """McNemar's exact paired test from the two discordant counts.

    Under the null 'on a disagreement, either system is equally likely to be
    the one that's right', each of the b + c discordant items is a fair coin
    flip. The two-sided p-value is the exact binomial tail doubled, clamped to
    1.0. b + c == 0 means the systems never disagreed -> p = 1.0.

    Exact (not the chi-square approximation) because eval disagreement counts
    are usually small, where the approximation is unreliable.
    """
    if b < 0 or c < 0:
        raise ValueError(f"require b >= 0 and c >= 0, got b={b}, c={c}")
    n = b + c
    if n == 0:
        return McNemarResult(b=b, c=c, p_value=1.0)
    k = min(b, c)
    # integer over integer, not `* 0.5 ** n`: 0.5 ** 1075 is 0.0 in a float,
    # so every test past 1,074 disagreements came back p = 0 (three pooled
    # repetitions of a 596-question holdout get there)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (1 << n)
    return McNemarResult(b=b, c=c, p_value=min(1.0, 2 * tail))


def _validate_paired_counts(b: int, c: int, n: int) -> None:
    if b < 0 or c < 0 or n < 0 or b + c > n:
        raise ValueError(
            f"require b >= 0, c >= 0, n >= 0, and b + c <= n; got b={b}, c={c}, n={n}"
        )


def paired_difference_interval(b: int, c: int, n: int,
                               confidence: float = 0.95) -> tuple[float, float]:
    """Confidence interval for the difference of two paired proportions,
    from the discordant counts alone: `b` first right and second wrong, `c`
    the reverse, `n` pairs in all.

    Uses Tango's (1998) asymptotic score interval with an Edwards-style 1/n
    continuity correction for paired binary proportions (see Fagerland et al.,
    Stat Med 2014 for comparative evaluation of paired score intervals). Adding
    the 1/n correction avoids severe finite-sample undercoverage (~80.85% at
    small n under unadjusted Wald) and guarantees consistency with exact
    McNemar's test (never falsely excluding 0 when exact McNemar does not
    reject, e.g., at (0, 4, n) or (0, 5, n), while maintaining >= 95% exact
    coverage across the parameter space).

    n == 0 returns (-1.0, 1.0).
    """
    _validate_paired_counts(b, c, n)
    if n == 0:
        return (-1.0, 1.0)
    z = z_for_confidence(confidence)
    d_hat = (c - b) / n
    corr = 1.0 / n

    def q_hat(delta: float) -> float:
        if delta >= 1.0:
            return 0.0
        if delta <= -1.0:
            return 1.0
        a_coef = 2.0 * n
        b_coef = (2.0 * n + b - c) * delta - (b + c)
        c_coef = -b * delta * (1.0 - delta)
        disc = max(0.0, b_coef * b_coef - 4.0 * a_coef * c_coef)
        q = (-b_coef + math.sqrt(disc)) / (2.0 * a_coef)
        return max(max(0.0, -delta), min((1.0 - delta) / 2.0, q))

    def score_low(delta: float) -> float:
        num = d_hat - delta - corr
        if num <= 0.0:
            return 0.0
        q = q_hat(delta)
        var = (2.0 * q + delta * (1.0 - delta)) / n
        if var <= 0.0:
            return float("inf")
        return num / math.sqrt(var)

    def score_high(delta: float) -> float:
        num = delta - d_hat - corr
        if num <= 0.0:
            return 0.0
        q = q_hat(delta)
        var = (2.0 * q + delta * (1.0 - delta)) / n
        if var <= 0.0:
            return float("inf")
        return num / math.sqrt(var)

    if d_hat - corr <= -1.0 or score_low(-1.0) <= z:
        low = -1.0
    else:
        lo, hi = -1.0, d_hat - corr
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if score_low(mid) > z:
                lo = mid
            else:
                hi = mid
        low = hi

    if d_hat + corr >= 1.0 or score_high(1.0) <= z:
        high = 1.0
    else:
        lo, hi = d_hat + corr, 1.0
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if score_high(mid) > z:
                hi = mid
            else:
                lo = mid
        high = lo

    return (max(-1.0, low), min(1.0, high))


def newcombe_paired_interval(n11: int, b: int, c: int, n00: int,
                             confidence: float = 0.95) -> tuple[float, float]:
    """Newcombe (1998) Method 10 hybrid Wilson score CI for paired proportions
    from the full 2x2 contingency table (n11 both right, b first right only,
    c second right only, n00 both wrong).
    """
    if min(n11, b, c, n00) < 0:
        raise ValueError(
            f"table counts must be non-negative, got ({n11}, {b}, {c}, {n00})"
        )
    n = n11 + b + c + n00
    if n == 0:
        return (-1.0, 1.0)
    k1 = n11 + b
    k2 = n11 + c
    p1 = k1 / n
    p2 = k2 / n
    l1, u1 = wilson_interval(k1, n, confidence)
    l2, u2 = wilson_interval(k2, n, confidence)
    denom = math.sqrt((n11 + b) * (c + n00) * (n11 + c) * (b + n00))
    if denom == 0.0:
        phi = 0.0
    else:
        num = n11 * n00 - b * c
        phi = (max(0.0, num - n / 2.0) / denom) if num > 0 else (num / denom)
    diff = p2 - p1
    dl = math.sqrt(max(0.0, (p2 - l2) ** 2 - 2.0 * phi * (p2 - l2) * (u1 - p1) + (u1 - p1) ** 2))
    du = math.sqrt(max(0.0, (p1 - l1) ** 2 - 2.0 * phi * (p1 - l1) * (u2 - p2) + (u2 - p2) ** 2))
    return (max(-1.0, diff - dl), min(1.0, diff + du))


def _exact_sign_flip_tail_count(weights: list[float], target: float) -> int:
    """Count sign assignments on `weights[1:]` (fixing `s_0 = +1`) with
    `|w_0 + sum_{i>=1} s_i w_i| >= target - 1e-12`, using branch-and-bound
    suffix pruning. By symmetry of `+S` and `-S`, fixing `s_0 = +1` counts
    exact half-space tail outcomes so `p = count / 2^(m - 1)`.
    """
    m = len(weights)
    ordered = sorted(weights, reverse=True)
    suffix = [0.0] * (m + 1)
    for idx in range(m - 1, -1, -1):
        suffix[idx] = suffix[idx + 1] + ordered[idx]
    eps = 1e-12
    threshold = target - eps

    def dfs(idx: int, cur: float) -> int:
        rem = suffix[idx]
        if abs(cur) + rem < threshold:
            return 0
        if abs(cur) - rem >= threshold:
            return 1 << (m - idx)
        if idx == m:
            return 1 if abs(cur) >= threshold else 0
        w = ordered[idx]
        return dfs(idx + 1, cur + w) + dfs(idx + 1, cur - w)

    return dfs(1, ordered[0])


def cluster_sign_flip_p(diffs: Sequence[float]) -> float:
    """Exact two-sided paired cluster sign-flip permutation p-value over
    per-question paired differences d_i = y_bar_{i,treat} - y_bar_{i,ctrl}.

    Under H0 (treatment and control exchangeable within each question), the
    sign of each cluster's difference is an independent fair coin flip.
    - When all |d_i| are equal (including K=1 or identical copies across K),
      this reduces identically to exact McNemar's test.
    - When K > 1 with exact small-denominator fractional pass rates, exact
      K-binomial convolution computes the exact finite-sample null tail
      deterministically in O(K * n * S).
    - When exact convolution does not apply (large denominators, tiny non-zero
      magnitudes, or high support), uses exact branch-and-bound enumeration
      for m <= 18 non-zero clusters, and deterministic seeded Monte Carlo
      sign-flip permutation (B = 10,000, Phipson-Smyth (k + 1) / (B + 1))
      for m > 18 so small-n or high-leverage sets never suffer CLT Type I
      error inflation.
    """
    raw = [float(d) for d in diffs]
    if any(not math.isfinite(d) for d in raw):
        raise ValueError("cluster_sign_flip_p requires all differences to be finite")
    nz = [d for d in raw if abs(d) > 1e-12]
    if not nz:
        return 1.0
    total_obs = sum(nz)
    obs_abs = abs(total_obs)
    if obs_abs <= 1e-12:
        return 1.0
    abs_vals = [abs(d) for d in nz]
    if max(abs_vals) - min(abs_vals) <= 1e-12:
        b = sum(1 for d in nz if d < 0.0)
        c = sum(1 for d in nz if d > 0.0)
        return mcnemar_exact(b, c).p_value

    fracs = [Fraction(d).limit_denominator(1000) for d in nz]
    exact_rational = all(
        f != 0 and abs(float(f) - d) <= 1e-12
        for f, d in zip(fracs, nz)
    )
    lcm_den = 1
    if exact_rational:
        for f in fracs:
            lcm_den = math.lcm(lcm_den, f.denominator)
            if lcm_den > 100:
                break

    if exact_rational and lcm_den <= 100:
        scaled = [int(f * lcm_den) for f in fracs]
        obs_int = abs(sum(scaled))
        if obs_int == 0:
            return 1.0
        weights = [abs(w) for w in scaled]
        if all(w > 0 for w in weights):
            s_max = sum(weights)
            thresh = (s_max - obs_int) // 2
            if thresh <= 25000:
                counts = Counter(weights)
                dist = [0.0] * (thresh + 1)
                dist[0] = 1.0
                for v, cv in sorted(counts.items()):
                    max_k = min(cv, thresh // v)
                    log2_cv = cv * math.log(2.0)
                    lg_cv = math.lgamma(cv + 1)
                    nz_pmf: list[tuple[int, float]] = []
                    for k in range(max_k + 1):
                        lp = lg_cv - math.lgamma(k + 1) - math.lgamma(cv - k + 1) - log2_cv
                        if lp > -700.0:
                            nz_pmf.append((k * v, math.exp(lp)))
                    new_dist = [0.0] * (thresh + 1)
                    for s, ps in enumerate(dist):
                        if ps == 0.0:
                            continue
                        for kv, pk in nz_pmf:
                            ns = s + kv
                            if ns <= thresh:
                                new_dist[ns] += ps * pk
                            else:
                                break
                    dist = new_dist
                return min(1.0, max(0.0, 2.0 * sum(dist)))

    m = len(abs_vals)
    if m <= 18:
        tail_count = _exact_sign_flip_tail_count(abs_vals, obs_abs)
        return min(1.0, max(0.0, tail_count / (1 << (m - 1))))

    # Deterministic Monte Carlo sign-flip permutation with Phipson-Smyth
    # (k + 1) / (B + 1) correction (guarantees valid exact-level Type I control).
    n_draws = 10_000
    rng = random.Random(20260401)
    threshold = obs_abs - 1e-12
    exceed = 0
    for _ in range(n_draws):
        bits = rng.getrandbits(m)
        s = 0.0
        for idx, w in enumerate(abs_vals):
            if (bits >> idx) & 1:
                s += w
            else:
                s -= w
        if abs(s) >= threshold:
            exceed += 1
    p_mc = (exceed + 1) / (n_draws + 1)
    min_exact = 2.0 * (0.5 ** m) if m < 1074 else 0.0
    return min(1.0, max(min_exact, p_mc))


def cluster_paired_interval(diffs: Sequence[float],
                            confidence: float = 0.95) -> tuple[float, float]:
    """Question-level paired confidence interval over cluster differences
    d_i = y_bar_{i,treat} - y_bar_{i,ctrl} in [-1, 1].

    - When all d_i are in {-1, 0, +1} (K=1 or identical copies across reps),
      delegates to `paired_difference_interval` (continuity-corrected Tango
      score CI), so duplicating identical runs never narrows the CI.
    - When K > 1 with zero empirical variance at an interior constant
      0 < |mean| < 1, maps u = (mean + 1) / 2 through `wilson_interval_rate`
      at n clusters and maps back to [-1, 1], keeping non-zero upper and lower
      margins instead of clamping the outer bound onto `mean`.
    - When K > 1 with positive within-question variance, uses the Obuchowski /
      paired cluster Student-t CI with df = n - 1 over {d_i}, clamped to
      [-1, 1], with exact sign-flip consistency so the CI never excludes 0
      when `cluster_sign_flip_p >= alpha` and never disagrees in sign with
      d_bar.
    """
    vals = [float(d) for d in diffs]
    if any(not math.isfinite(d) for d in vals):
        raise ValueError("cluster_paired_interval requires all differences to be finite")
    n = len(vals)
    if n == 0:
        return (-1.0, 1.0)
    if all(abs(d) <= 1e-12 or abs(abs(d) - 1.0) <= 1e-12 for d in vals):
        b = sum(1 for d in vals if d < -0.5)
        c = sum(1 for d in vals if d > 0.5)
        return paired_difference_interval(b, c, n, confidence)
    if n < 2:
        return (-1.0, 1.0)

    mean = sum(vals) / n
    var = sum((d - mean) ** 2 for d in vals) / (n - 1)
    if var <= 1e-24:
        if abs(mean) <= 1e-12:
            return paired_difference_interval(0, 0, n, confidence)
        # Affine map [-1, 1] -> [0, 1]: Wilson score bounds at n clusters stay
        # strictly inside [-1, 1] with non-zero margins on both sides of mean.
        u_hat = min(1.0, max(0.0, 0.5 * (mean + 1.0)))
        u_lo, u_hi = wilson_interval_rate(u_hat, float(n), confidence)
        low = max(-1.0, 2.0 * u_lo - 1.0)
        high = min(1.0, 2.0 * u_hi - 1.0)
    else:
        se = math.sqrt(var / n)
        tc = student_t_critical(n - 1, confidence)
        low = max(-1.0, mean - tc * se)
        high = min(1.0, mean + tc * se)

    # Guarantee consistency with the exact paired cluster sign-flip test:
    # never exclude 0 when the exact test does not reject at alpha = 1 - confidence.
    alpha = 1.0 - confidence
    if cluster_sign_flip_p(vals) >= alpha:
        if low > 0.0:
            low = 0.0
        elif high < 0.0:
            high = 0.0
    return (low, high)


def holm_bonferroni(p_values: Sequence[float]) -> list[float]:
    """Holm-Bonferroni step-down multiplicity-adjusted p-values.

    Controls family-wise error rate (FWER) across m sequential or parallel
    hypothesis tests without assuming independence. Preserves input order.
    """
    m = len(p_values)
    if m == 0:
        return []
    vals: list[float] = []
    for p in p_values:
        pf = float(p)
        if not math.isfinite(pf) or pf < 0.0 or pf > 1.0:
            raise ValueError(f"p-values must be finite and in [0, 1], got {p}")
        vals.append(pf)
    order = sorted(range(m), key=lambda i: vals[i])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, idx in enumerate(order):
        scaled = (m - rank) * vals[idx]
        if scaled > running_max:
            running_max = scaled
        adjusted[idx] = min(1.0, running_max)
    return adjusted


def mcnemar_from_vectors(
    a_correct: list[bool], b_correct: list[bool]
) -> McNemarResult:
    """McNemar from two aligned per-item correctness vectors.

    The vectors must be index-aligned over the same items in the same order
    (the harness's correctness_vector guarantees this). Concordant items
    (both right or both wrong) carry no signal and drop out.
    """
    if len(a_correct) != len(b_correct):
        raise ValueError("correctness vectors must be the same length")
    b = sum(1 for a, bb in zip(a_correct, b_correct) if a and not bb)
    c = sum(1 for a, bb in zip(a_correct, b_correct) if not a and bb)
    return mcnemar_exact(b, c)


def mover_difference_interval(
    theta1: float,
    ci1: tuple[float, float],
    theta2: float,
    ci2: tuple[float, float],
    *,
    bounds: tuple[float, float] = (-2.0, 2.0),
) -> tuple[float, float]:
    """MOVER (Method of Variance Estimates Recovery; Zou & Donner, Stat Med 2008)
    confidence interval for the difference `theta1 - theta2` of two independent
    estimates given their individual intervals `ci1 = (l1, u1)` and `ci2 = (l2, u2)`.

    Recovers asymmetric score/t-interval variances from each side separately,
    avoiding zero-width Wald collapse at boundary counts and preserving nominal
    coverage on small disjoint samples.
    """
    l1, u1 = ci1
    l2, u2 = ci2
    diff = theta1 - theta2
    dl = math.sqrt(max(0.0, (theta1 - l1) ** 2 + (u2 - theta2) ** 2))
    du = math.sqrt(max(0.0, (u1 - theta1) ** 2 + (theta2 - l2) ** 2))
    lo_bound, hi_bound = bounds
    low = max(lo_bound, min(hi_bound, diff - dl))
    high = max(lo_bound, min(hi_bound, diff + du))
    return (low, high)


def independent_difference_interval(
        first: tuple[int, int, int], second: tuple[int, int, int],
        confidence: float = 0.95) -> tuple[float, float]:
    """Interval for the difference of two paired differences measured on
    DISJOINT question sets. Each argument is `(b, c, n)`.

    This is the generalization gap: the working-set lift minus the held-out
    lift. Each lift sits in [-1.0, 1.0], so their difference has mathematical
    domain [-2.0, 2.0]. Combines each set's continuity-corrected Tango paired
    score interval via Zou & Donner's (2008) MOVER method so zero-variance
    boundary counts (e.g. (0, 6, 6) vs (0, 0, 6)) never collapse to a
    zero-width interval and H0 false-positive rates stay controlled.
    """
    b1, c1, n1 = first
    b2, c2, n2 = second
    _validate_paired_counts(b1, c1, n1)
    _validate_paired_counts(b2, c2, n2)
    if n1 == 0 or n2 == 0:
        return (-2.0, 2.0)
    d1 = (c1 - b1) / n1
    d2 = (c2 - b2) / n2
    ci1 = paired_difference_interval(b1, c1, n1, confidence)
    ci2 = paired_difference_interval(b2, c2, n2, confidence)
    return mover_difference_interval(d1, ci1, d2, ci2, bounds=(-2.0, 2.0))
