# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Baseline persistence and paired statistical reporting using contextlift's own math."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import pathlib
from typing import Any, Sequence

from context_lift.ablate import ablate, safety, verdict_word
from context_lift.harness import VERDICT_MEANINGS, EvalReport, QuestionResult
from context_lift.io_atomic import atomic_write_json
from context_lift.metrics import proportion
from context_lift.power import smallest_resolvable

BASELINE_SCHEMA_VERSION = "1"
EXCLUDED_VERDICTS = frozenset({"EMPTY_BOTH", "GOLD_EMPTY", "GOLD_ERROR", "ROW_CAP_HIT"})


@dataclass
class RecordedCase:
    nodeid: str
    verdict: str
    ok: bool | None
    detail: str = ""
    gold_defects: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "nodeid": self.nodeid,
            "verdict": self.verdict,
            "ok": self.ok,
            "detail": self.detail,
            "gold_defects": list(self.gold_defects),
        }


@dataclass
class PairedSummary:
    baseline_path: str
    n_paired: int
    base_correct: int
    curr_correct: int
    regressions: list[tuple[str, str, str]] = field(default_factory=list)
    fixed: list[str] = field(default_factory=list)
    unchanged_right: int = 0
    unchanged_wrong: int = 0
    lift_pp: float = 0.0
    ci_low_pp: float = 0.0
    ci_high_pp: float = 0.0
    p_value: float = 1.0
    ruling: str = "NO CHANGE"
    safety: str = "SAFE"
    resolution_pp: float | None = None
    flagged_golds: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    max_regressions: int | None = None

    @property
    def policy_failed(self) -> bool:
        if self.max_regressions is None:
            return False
        if self.n_paired == 0:
            return True
        return len(self.regressions) > self.max_regressions


def _short_test_name(nodeid: str) -> str:
    return nodeid.split("::")[-1] if "::" in nodeid else nodeid


def save_baseline(path: str | pathlib.Path, cases: Sequence[RecordedCase]) -> pathlib.Path:
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        target,
        {
            "schema_version": BASELINE_SCHEMA_VERSION,
            "cases": [c.as_dict() for c in cases],
        },
        indent=2,
    )
    return target


def load_baseline(path: str | pathlib.Path) -> list[RecordedCase]:
    raw = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    items = raw.get("cases") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError(f"{path}: expected JSON baseline with a 'cases' list")
    out: list[RecordedCase] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("nodeid"):
            continue
        out.append(
            RecordedCase(
                nodeid=str(item["nodeid"]),
                verdict=str(item.get("verdict") or ""),
                ok=item.get("ok"),
                detail=str(item.get("detail") or ""),
                gold_defects=tuple(item.get("gold_defects") or ()),
            )
        )
    return out


def _to_eval_report(cases: Sequence[RecordedCase]) -> EvalReport:
    results: list[QuestionResult] = []
    for c in cases:
        correct = None if c.verdict in EXCLUDED_VERDICTS else c.ok
        results.append(
            QuestionResult(
                id=c.nodeid,
                question=c.nodeid,
                verdict=c.verdict,
                execution_correct=correct,
                adjusted_correct=correct,
                judged=False,
                judge_verdict="",
                detail=c.detail,
            )
        )
    scored = [r for r in results if r.execution_correct is not None]
    k = sum(1 for r in scored if r.execution_correct)
    rate = proportion(k, len(scored))
    return EvalReport(
        results=results,
        n_total=len(results),
        n_scored=len(scored),
        n_excluded=len(results) - len(scored),
        execution=rate,
        adjusted=rate,
    )


def build_paired_summary(
    baseline_cases: Sequence[RecordedCase],
    current_cases: Sequence[RecordedCase],
    *,
    baseline_path: str,
    max_regressions: int | None = None,
) -> PairedSummary:
    base_by_id = {c.nodeid: c for c in baseline_cases}
    curr_by_id = {c.nodeid: c for c in current_cases}
    common_ids = [c.nodeid for c in current_cases if c.nodeid in base_by_id]

    regressions: list[tuple[str, str, str]] = []
    fixed: list[str] = []
    unchanged_right = 0
    unchanged_wrong = 0
    paired_base: list[RecordedCase] = []
    paired_curr: list[RecordedCase] = []

    for cid in common_ids:
        bc = base_by_id[cid]
        cc = curr_by_id[cid]
        if bc.ok is None or cc.ok is None:
            continue
        paired_base.append(bc)
        paired_curr.append(cc)
        if bc.ok and not cc.ok:
            regressions.append((cid, bc.verdict, cc.verdict))
        elif not bc.ok and cc.ok:
            fixed.append(cid)
        elif bc.ok and cc.ok:
            unchanged_right += 1
        else:
            unchanged_wrong += 1

    flagged_golds = [
        (c.nodeid, c.gold_defects) for c in current_cases if c.gold_defects
    ]

    n_paired = len(paired_base)
    if n_paired == 0:
        return PairedSummary(
            baseline_path=baseline_path,
            n_paired=0,
            base_correct=0,
            curr_correct=0,
            flagged_golds=flagged_golds,
            max_regressions=max_regressions,
        )

    rep_base = _to_eval_report(paired_base)
    rep_curr = _to_eval_report(paired_curr)
    ab = ablate(rep_base, rep_curr, pair_common=True)
    word, p_val = verdict_word(ab)
    n_def = ab.n_defended or n_paired
    safe_obj = safety(ab)
    safe = safe_obj.word
    ci_lo, ci_hi = ab.lift_interval()
    res_pp = smallest_resolvable(n_def)

    return PairedSummary(
        baseline_path=baseline_path,
        n_paired=n_def,
        base_correct=rep_base.execution.k,
        curr_correct=rep_curr.execution.k,
        regressions=regressions,
        fixed=fixed,
        unchanged_right=unchanged_right,
        unchanged_wrong=unchanged_wrong,
        lift_pp=ab.lift * 100.0,
        ci_low_pp=ci_lo * 100.0,
        ci_high_pp=ci_hi * 100.0,
        p_value=p_val,
        ruling=word,
        safety=safe,
        resolution_pp=res_pp,
        flagged_golds=flagged_golds,
        max_regressions=max_regressions,
    )


def format_paired_summary(summary: PairedSummary) -> list[str]:
    lines: list[str] = []
    if summary.n_paired == 0:
        lines.append(
            f"  no paired tests matched baseline {summary.baseline_path} "
            "(ensure test names match between runs)"
        )
        if summary.max_regressions is not None:
            lines.append(
                "  policy      : FAIL (0 paired tests matched baseline under --sql-max-regressions)"
            )
        return lines

    # Regressions always print first.
    if summary.regressions:
        first_id, base_v, curr_v = summary.regressions[0]
        meaning = VERDICT_MEANINGS.get(curr_v, "")
        meaning_note = f" ({meaning})" if meaning else ""
        lines.append(
            f"  regressions : {len(summary.regressions):<4} {_short_test_name(first_id):<26} "
            f"was {base_v}, now {curr_v}{meaning_note}"
        )
        for rid, b_v, c_v in summary.regressions[1:5]:
            lines.append(f"                     {_short_test_name(rid):<26} was {b_v}, now {c_v}")
        if len(summary.regressions) > 5:
            lines.append(f"                     ... {len(summary.regressions) - 5} more regressions")
    else:
        lines.append("  regressions : 0")

    if summary.fixed:
        shown_fixed = ", ".join(_short_test_name(fid) for fid in summary.fixed[:3])
        extra = f", ... {len(summary.fixed) - 3} more" if len(summary.fixed) > 3 else ""
        lines.append(f"  fixed       : {len(summary.fixed):<4} {shown_fixed}{extra}")
    else:
        lines.append("  fixed       : 0")

    unchanged = summary.unchanged_right + summary.unchanged_wrong
    lines.append(
        f"  unchanged   : {unchanged:<4} "
        f"{summary.unchanged_right} right both times, {summary.unchanged_wrong} wrong both times"
    )

    base_pct = 100.0 * summary.base_correct / summary.n_paired
    curr_pct = 100.0 * summary.curr_correct / summary.n_paired
    lines.append(
        f"  baseline {summary.base_correct}/{summary.n_paired} ({base_pct:.1f}%)   "
        f"current {summary.curr_correct}/{summary.n_paired} ({curr_pct:.1f}%)   "
        f"lift {summary.lift_pp:+.1f} pts [{summary.ci_low_pp:+.1f}, {summary.ci_high_pp:+.1f}]   "
        f"McNemar p = {summary.p_value:.4f}"
    )
    lines.append(
        f"  ruling      : {summary.ruling}   "
        f"safety: {summary.safety} ({len(summary.fixed)} fixed, {len(summary.regressions)} broke, "
        f"of {summary.n_paired})"
    )
    if summary.resolution_pp is not None:
        reg_hint = " Read the regression first." if summary.regressions else ""
        lines.append(
            f"  resolution  : at {summary.n_paired} questions only lifts above about "
            f"{summary.resolution_pp:.0f} points are reliably detectable.{reg_hint}"
        )
    if summary.flagged_golds:
        parts = [
            f"{'+'.join(defs)} {_short_test_name(gid)}"
            for gid, defs in summary.flagged_golds[:4]
        ]
        more = f" (+{len(summary.flagged_golds) - 4} more)" if len(summary.flagged_golds) > 4 else ""
        lines.append(
            f"  answer key  : {len(summary.flagged_golds)} gold(s) flagged before scoring   "
            + "   ".join(parts) + more
        )
    if summary.max_regressions is not None:
        if summary.policy_failed:
            lines.append(
                f"  policy      : FAIL ({len(summary.regressions)} regression(s) > "
                f"--sql-max-regressions {summary.max_regressions})"
            )
        else:
            lines.append(
                f"  policy      : PASS ({len(summary.regressions)} regression(s) <= "
                f"--sql-max-regressions {summary.max_regressions})"
            )
    return lines
