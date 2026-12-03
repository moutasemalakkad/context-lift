# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Format GitHub pull-request summaries for contextlift evaluation gates.

Pure Python 3.10+ stdlib. Produces either a GitHub-flavored Markdown PR comment
(with an HTML marker for idempotent comment updates) or structured JSON for
downstream automation. Reports six sections in a consistent layout:

1. Verdict (ruling, lift with confidence interval, fixed/broke counts, caveats)
2. Safety (lint refusals/warnings, leakage status, holdout looks, gate count)
3. Accuracy comparison (strict vs `--extra-columns tolerate`)
4. Conflict Radar findings (same-domain and cross-domain collisions)
5. Cost efficiency (`$/correct answer` baseline, candidate, and delta)
6. AST-attributed rule diffs (changed rules, fixed/broke IDs, referenced schema)
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import sys
from typing import Any, Mapping, Sequence

PR_COMMENT_MARKER = "<!-- contextlift-pr-summary -->"


def _to_plain(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return obj


def _pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:.1f}%"


def _signed_pts(value: float | None) -> str:
    if value is None:
        return "n/a"
    pts = value * 100
    sign = "+" if pts >= 0 else ""
    return f"{sign}{pts:.1f} pts"


def _usd(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"${value:.4f}"


def _signed_usd(value: float | None) -> str:
    if value is None:
        return "n/a"
    if value < 0:
        return f"-${abs(value):.4f}"
    return f"+${value:.4f}"


def _escape_cell(text: Any) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _normalize_accuracy_pair(data: Mapping[str, Any] | None) -> dict[str, float | None] | None:
    if not data:
        return None
    without = data.get("without", data.get("without_rate", data.get("baseline")))
    with_ = data.get("with", data.get("with_rate", data.get("candidate")))
    lift = data.get("lift")
    if lift is None and without is not None and with_ is not None:
        lift = float(with_) - float(without)
    return {
        "without": float(without) if without is not None else None,
        "with": float(with_) if with_ is not None else None,
        "lift": float(lift) if lift is not None else None,
    }


def _normalize_cost(cost: Mapping[str, Any] | None) -> dict[str, float | int | None]:
    if not cost:
        return {
            "without_usd": None,
            "with_usd": None,
            "without_correct": None,
            "with_correct": None,
            "without_usd_per_correct": None,
            "with_usd_per_correct": None,
            "delta_usd_per_correct": None,
        }
    without_usd = cost.get("without_usd")
    with_usd = cost.get("with_usd")
    without_correct = cost.get("without_correct")
    with_correct = cost.get("with_correct")

    without_cpc = cost.get("without_usd_per_correct")
    if without_cpc is None and without_usd is not None and without_correct:
        without_cpc = float(without_usd) / int(without_correct)

    with_cpc = cost.get("with_usd_per_correct")
    if with_cpc is None and with_usd is not None and with_correct:
        with_cpc = float(with_usd) / int(with_correct)

    delta_cpc = cost.get("delta_usd_per_correct")
    if delta_cpc is None and without_cpc is not None and with_cpc is not None:
        delta_cpc = float(with_cpc) - float(without_cpc)

    return {
        "without_usd": float(without_usd) if without_usd is not None else None,
        "with_usd": float(with_usd) if with_usd is not None else None,
        "without_correct": int(without_correct) if without_correct is not None else None,
        "with_correct": int(with_correct) if with_correct is not None else None,
        "without_usd_per_correct": float(without_cpc) if without_cpc is not None else None,
        "with_usd_per_correct": float(with_cpc) if with_cpc is not None else None,
        "delta_usd_per_correct": float(delta_cpc) if delta_cpc is not None else None,
    }


def _normalize_conflicts(conflicts: Sequence[Any] | None) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for raw in conflicts or []:
        plain = _to_plain(raw)
        if not isinstance(plain, Mapping):
            continue
        items.append({
            "check": str(plain.get("check") or "conflict"),
            "severity": str(plain.get("severity") or "WARN"),
            "where": str(plain.get("where") or ""),
            "detail": str(plain.get("detail") or ""),
            "basis": str(plain.get("basis") or ""),
        })
    return items


def _normalize_rule_diffs(rule_diffs: Sequence[Any] | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for raw in rule_diffs or []:
        plain = _to_plain(raw)
        if not isinstance(plain, Mapping):
            continue
        items.append({
            "file": str(plain.get("file") or ""),
            "action": str(plain.get("action") or "changed"),
            "rule": str(plain.get("rule") or ""),
            "fixed": [str(x) for x in (plain.get("fixed") or [])],
            "broke": [str(x) for x in (plain.get("broke") or [])],
            "tables": [str(x) for x in (plain.get("tables") or [])],
            "columns": [str(x) for x in (plain.get("columns") or [])],
            "ast_impact": str(plain.get("ast_impact") or ""),
        })
    return items


def build_pr_summary(
    *,
    verdict: Mapping[str, Any] | str | None = None,
    safety: Mapping[str, Any] | None = None,
    strict_accuracy: Mapping[str, Any] | None = None,
    tolerate_accuracy: Mapping[str, Any] | None = None,
    conflicts: Sequence[Any] | None = None,
    cost: Mapping[str, Any] | None = None,
    rule_diffs: Sequence[Any] | None = None,
    domain: str | None = None,
    title: str = "Context-Lift PR Summary",
) -> dict[str, Any]:
    """Build a canonical JSON-serializable PR summary payload."""
    verdict_plain = _to_plain(verdict)
    if isinstance(verdict_plain, str):
        verdict_dict: dict[str, Any] = {"ruling": verdict_plain}
    elif isinstance(verdict_plain, Mapping):
        verdict_dict = dict(verdict_plain)
    else:
        verdict_dict = {}

    normalized_verdict = {
        "ruling": str(verdict_dict.get("ruling") or verdict_dict.get("verdict") or "NOT RUN"),
        "without_rate": (
            float(verdict_dict["without_rate"])
            if verdict_dict.get("without_rate") is not None
            else None
        ),
        "with_rate": (
            float(verdict_dict["with_rate"])
            if verdict_dict.get("with_rate") is not None
            else None
        ),
        "lift": (
            float(verdict_dict["lift"])
            if verdict_dict.get("lift") is not None
            else None
        ),
        "ci_low": (
            float(verdict_dict["ci_low"])
            if verdict_dict.get("ci_low") is not None
            else None
        ),
        "ci_high": (
            float(verdict_dict["ci_high"])
            if verdict_dict.get("ci_high") is not None
            else None
        ),
        "n_questions": (
            int(verdict_dict["n_questions"])
            if verdict_dict.get("n_questions") is not None
            else None
        ),
        "fixed_ids": [str(x) for x in (verdict_dict.get("fixed_ids") or [])],
        "broke_ids": [str(x) for x in (verdict_dict.get("broke_ids") or [])],
        "caveats": [str(x) for x in (verdict_dict.get("caveats") or [])],
    }

    strict_pair = _normalize_accuracy_pair(strict_accuracy)
    if strict_pair is None and (
        normalized_verdict["without_rate"] is not None
        or normalized_verdict["with_rate"] is not None
    ):
        strict_pair = _normalize_accuracy_pair(normalized_verdict)
    tolerate_pair = _normalize_accuracy_pair(tolerate_accuracy)

    safety_in = dict(safety or {})
    normalized_safety = {
        "lint_passed": safety_in.get("lint_passed"),
        "lint_refusals": int(safety_in.get("lint_refusals", 0)),
        "lint_warnings": int(safety_in.get("lint_warnings", 0)),
        "leakage_clean": safety_in.get("leakage_clean"),
        "leaked_ids": [str(x) for x in (safety_in.get("leaked_ids") or [])],
        "holdout_looks": safety_in.get("holdout_looks"),
        "gate_flagged": safety_in.get("gate_flagged"),
    }

    return {
        "title": title,
        "domain": domain,
        "verdict": normalized_verdict,
        "safety": normalized_safety,
        "accuracy": {
            "strict": strict_pair,
            "tolerate": tolerate_pair,
        },
        "conflicts": _normalize_conflicts(conflicts),
        "cost": _normalize_cost(cost),
        "rule_diffs": _normalize_rule_diffs(rule_diffs),
    }


def _render_markdown(payload: Mapping[str, Any]) -> str:
    title = payload.get("title") or "Context-Lift PR Summary"
    domain = payload.get("domain")
    heading = f"## {title}" + (f" (domain: `{domain}`)" if domain else "")

    lines = [PR_COMMENT_MARKER, heading, ""]

    # 1. Verdict
    verdict = payload.get("verdict") or {}
    ruling = verdict.get("ruling") or "NOT RUN"
    lines.append("### Verdict")
    summary_parts = [f"**{ruling}**"]
    if verdict.get("lift") is not None:
        lift_str = _signed_pts(verdict["lift"])
        if verdict.get("ci_low") is not None and verdict.get("ci_high") is not None:
            lift_str += (
                f" (95% CI: [{_signed_pts(verdict['ci_low'])}, "
                f"{_signed_pts(verdict['ci_high'])}])"
            )
        summary_parts.append(f"lift {lift_str}")
    if verdict.get("n_questions") is not None:
        summary_parts.append(f"over {verdict['n_questions']} question(s)")
    lines.append("- Result: " + ", ".join(summary_parts))

    fixed_ids = verdict.get("fixed_ids") or []
    broke_ids = verdict.get("broke_ids") or []
    if fixed_ids or broke_ids:
        broke_note = (
            f" ({', '.join(broke_ids[:10])}"
            + (f" and {len(broke_ids) - 10} more" if len(broke_ids) > 10 else "")
            + ")"
            if broke_ids
            else ""
        )
        lines.append(
            f"- Question flips: fixed {len(fixed_ids)}, broke {len(broke_ids)}{broke_note}"
        )
    for caveat in verdict.get("caveats") or []:
        lines.append(f"- Caveat: {caveat}")
    lines.append("")

    # 2. Safety
    safety = payload.get("safety") or {}
    lines.append("### Safety")
    lint_passed = safety.get("lint_passed")
    lint_status = (
        "not run"
        if lint_passed is None
        else ("PASS" if lint_passed else "REFUSED")
    )
    lines.append(
        f"- Context lint: {lint_status} "
        f"({safety.get('lint_refusals', 0)} refusal(s), {safety.get('lint_warnings', 0)} warning(s))"
    )
    leak_clean = safety.get("leakage_clean")
    if leak_clean is None:
        lines.append("- Leakage check: not run")
    elif leak_clean:
        lines.append("- Leakage check: PASS (0 leaked golds)")
    else:
        leaked = safety.get("leaked_ids") or []
        lines.append(
            f"- Leakage check: FAIL ({len(leaked)} leaked: {', '.join(leaked[:8])})"
        )
    if safety.get("holdout_looks") is not None:
        lines.append(f"- Holdout looks recorded: {safety['holdout_looks']}")
    if safety.get("gate_flagged") is not None:
        lines.append(f"- Answer-key gate defects flagged: {safety['gate_flagged']}")
    lines.append("")

    # 3. Accuracy (Strict vs --extra-columns tolerate)
    accuracy = payload.get("accuracy") or {}
    strict_acc = accuracy.get("strict")
    tol_acc = accuracy.get("tolerate")
    lines.append("### Accuracy (Strict vs `--extra-columns tolerate`)")
    if strict_acc or tol_acc:
        lines.append("| Mode | Baseline | Candidate | Lift |")
        lines.append("| --- | ---: | ---: | ---: |")
        if strict_acc:
            lines.append(
                f"| Strict | {_pct(strict_acc.get('without'))} | "
                f"{_pct(strict_acc.get('with'))} | {_signed_pts(strict_acc.get('lift'))} |"
            )
        else:
            lines.append("| Strict | not measured | not measured | n/a |")
        if tol_acc:
            lines.append(
                f"| `--extra-columns tolerate` | {_pct(tol_acc.get('without'))} | "
                f"{_pct(tol_acc.get('with'))} | {_signed_pts(tol_acc.get('lift'))} |"
            )
        else:
            lines.append("| `--extra-columns tolerate` | not measured | not measured | n/a |")
        if (
            strict_acc
            and tol_acc
            and strict_acc.get("with") is not None
            and tol_acc.get("with") is not None
        ):
            gap = tol_acc["with"] - strict_acc["with"]
            lines.append(
                f"\nExtra-column formatting gap on candidate arm: {_signed_pts(gap)}."
            )
    else:
        lines.append("No accuracy comparison measured in this run.")
    lines.append("")

    # 4. Conflict Radar
    conflicts = payload.get("conflicts") or []
    lines.append("### Conflict Radar")
    if conflicts:
        n_refuse = sum(1 for c in conflicts if c.get("severity") == "REFUSE")
        n_warn = len(conflicts) - n_refuse
        lines.append(
            f"{len(conflicts)} conflict finding(s): {n_refuse} refusal(s), {n_warn} warning(s)."
        )
        lines.append("")
        lines.append("| Severity | Check | Scope / Location | Detail |")
        lines.append("| --- | --- | --- | --- |")
        for item in conflicts:
            lines.append(
                f"| {_escape_cell(item.get('severity'))} "
                f"| {_escape_cell(item.get('check'))} "
                f"| {_escape_cell(item.get('where'))} "
                f"| {_escape_cell(item.get('detail'))} |"
            )
    else:
        lines.append("No same-domain or cross-domain conflicts detected.")
    lines.append("")

    # 5. Cost Efficiency ($/correct answer)
    cost = payload.get("cost") or {}
    lines.append("### Cost Efficiency (`$/correct answer`)")
    if (
        cost.get("without_usd_per_correct") is not None
        or cost.get("with_usd_per_correct") is not None
    ):
        lines.append("| Arm | Spend (USD) | Correct | `$/correct answer` |")
        lines.append("| --- | ---: | ---: | ---: |")
        lines.append(
            f"| Baseline | {_usd(cost.get('without_usd'))} | "
            f"{cost.get('without_correct') if cost.get('without_correct') is not None else 'n/a'} | "
            f"{_usd(cost.get('without_usd_per_correct'))} |"
        )
        lines.append(
            f"| Candidate | {_usd(cost.get('with_usd'))} | "
            f"{cost.get('with_correct') if cost.get('with_correct') is not None else 'n/a'} | "
            f"{_usd(cost.get('with_usd_per_correct'))} |"
        )
        if cost.get("delta_usd_per_correct") is not None:
            lines.append(
                f"\nDelta: **{_signed_usd(cost['delta_usd_per_correct'])} per correct answer**."
            )
    else:
        lines.append("Cost per correct answer not measured in this run.")
    lines.append("")

    # 6. AST-Attributed Rule Diffs
    rule_diffs = payload.get("rule_diffs") or []
    lines.append("### AST-Attributed Rule Diffs")
    if rule_diffs:
        lines.append("| File | Action | Rule | Fixed / Broke | Referenced Schema |")
        lines.append("| --- | --- | --- | --- | --- |")
        for diff in rule_diffs:
            fixed_txt = ", ".join(diff.get("fixed") or []) or "none"
            broke_txt = ", ".join(diff.get("broke") or []) or "none"
            schema_bits = list(diff.get("tables") or []) + list(diff.get("columns") or [])
            schema_txt = ", ".join(schema_bits) if schema_bits else "none"
            lines.append(
                f"| {_escape_cell(diff.get('file'))} "
                f"| {_escape_cell(diff.get('action'))} "
                f"| {_escape_cell(diff.get('rule'))} "
                f"| fixed: {_escape_cell(fixed_txt)}; broke: {_escape_cell(broke_txt)} "
                f"| {_escape_cell(schema_txt)} |"
            )
    else:
        lines.append("No AST-attributed rule diffs recorded.")

    return "\n".join(lines) + "\n"


def format_pr_summary(
    summary: Mapping[str, Any] | None = None,
    *,
    fmt: str = "markdown",
    verdict: Mapping[str, Any] | str | None = None,
    safety: Mapping[str, Any] | None = None,
    strict_accuracy: Mapping[str, Any] | None = None,
    tolerate_accuracy: Mapping[str, Any] | None = None,
    conflicts: Sequence[Any] | None = None,
    cost: Mapping[str, Any] | None = None,
    rule_diffs: Sequence[Any] | None = None,
    domain: str | None = None,
    title: str = "Context-Lift PR Summary",
) -> str:
    """Render a PR summary as GitHub Markdown (`fmt='markdown'`) or JSON (`fmt='json'`)."""
    norm_fmt = (fmt or "markdown").strip().lower()
    if norm_fmt not in ("markdown", "json"):
        raise ValueError(f"unsupported PR summary format {fmt!r}: expected 'markdown' or 'json'")

    if summary is not None and all(
        arg is None
        for arg in (
            verdict,
            safety,
            strict_accuracy,
            tolerate_accuracy,
            conflicts,
            cost,
            rule_diffs,
            domain,
        )
    ):
        payload = build_pr_summary(
            verdict=summary.get("verdict"),
            safety=summary.get("safety"),
            strict_accuracy=(summary.get("accuracy") or {}).get("strict")
            if isinstance(summary.get("accuracy"), Mapping)
            else summary.get("strict_accuracy"),
            tolerate_accuracy=(summary.get("accuracy") or {}).get("tolerate")
            if isinstance(summary.get("accuracy"), Mapping)
            else summary.get("tolerate_accuracy"),
            conflicts=summary.get("conflicts"),
            cost=summary.get("cost"),
            rule_diffs=summary.get("rule_diffs"),
            domain=summary.get("domain"),
            title=str(summary.get("title") or title),
        )
    else:
        base = dict(summary or {})
        base_acc = base.get("accuracy") if isinstance(base.get("accuracy"), Mapping) else {}
        payload = build_pr_summary(
            verdict=verdict if verdict is not None else base.get("verdict"),
            safety=safety if safety is not None else base.get("safety"),
            strict_accuracy=(
                strict_accuracy
                if strict_accuracy is not None
                else base_acc.get("strict", base.get("strict_accuracy"))
            ),
            tolerate_accuracy=(
                tolerate_accuracy
                if tolerate_accuracy is not None
                else base_acc.get("tolerate", base.get("tolerate_accuracy"))
            ),
            conflicts=conflicts if conflicts is not None else base.get("conflicts"),
            cost=cost if cost is not None else base.get("cost"),
            rule_diffs=rule_diffs if rule_diffs is not None else base.get("rule_diffs"),
            domain=domain if domain is not None else base.get("domain"),
            title=str(title or base.get("title") or "Context-Lift PR Summary"),
        )

    if norm_fmt == "json":
        return json.dumps(payload, indent=2, sort_keys=True)
    return _render_markdown(payload)


def load_pr_summary_inputs(
    *,
    report_path: str | pathlib.Path | None = None,
    tolerate_report_path: str | pathlib.Path | None = None,
    lint_path: str | pathlib.Path | None = None,
    attribution_path: str | pathlib.Path | None = None,
    cost_path: str | pathlib.Path | None = None,
    safety_path: str | pathlib.Path | None = None,
    domain: str | None = None,
) -> dict[str, Any]:
    """Load saved JSON outputs from `ablate`, `lint`, and `attribute` into a summary dict."""
    def _read_json(path: str | pathlib.Path | None) -> dict[str, Any]:
        if not path:
            return {}
        p = pathlib.Path(path)
        if not p.is_file():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    report = _read_json(report_path)
    tolerate = _read_json(tolerate_report_path)
    lint_data = _read_json(lint_path)
    attr_data = _read_json(attribution_path)
    cost_data = _read_json(cost_path)
    safety_data = _read_json(safety_path)

    findings = lint_data.get("findings") or []
    conflict_checks = {
        "conflicting rule",
        "cross-domain conflict",
        "cross-domain divergence",
    }
    conflicts = [
        f for f in findings
        if isinstance(f, Mapping) and f.get("check") in conflict_checks
    ]
    if lint_data:
        safety_data.setdefault("lint_passed", lint_data.get("passed"))
        safety_data.setdefault(
            "lint_refusals",
            sum(1 for f in findings if isinstance(f, Mapping) and f.get("severity") == "REFUSE"),
        )
        safety_data.setdefault(
            "lint_warnings",
            sum(1 for f in findings if isinstance(f, Mapping) and f.get("severity") == "WARN"),
        )

    rule_diffs = (
        attr_data.get("rule_diffs")
        or attr_data.get("rules")
        or attr_data.get("suspects")
        or []
    )
    return build_pr_summary(
        verdict=report or None,
        safety=safety_data or None,
        strict_accuracy=report or None,
        tolerate_accuracy=tolerate or None,
        conflicts=conflicts,
        cost=cost_data or None,
        rule_diffs=rule_diffs,
        domain=domain,
    )


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="contextlift pr-summary",
        description="Format evaluation and lint outputs as a GitHub PR comment or JSON.",
    )
    parser.add_argument("--format", dest="fmt", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--report", help="Saved ablate/round JSON report (strict mode)")
    parser.add_argument("--tolerate-report", help="Saved ablate/round JSON report (--extra-columns tolerate)")
    parser.add_argument("--lint", help="Saved `contextlift lint --json` output")
    parser.add_argument("--attribution", help="Saved `contextlift attribute --json` output")
    parser.add_argument("--cost", help="JSON file with baseline/candidate spend and correct counts")
    parser.add_argument("--safety", help="JSON file with leakage/gate/holdout safety metadata")
    parser.add_argument("--domain", help="Domain scope evaluated in this PR")
    parser.add_argument("--out", help="Write formatted summary to this file instead of stdout")
    args = parser.parse_args(argv)

    summary = load_pr_summary_inputs(
        report_path=args.report,
        tolerate_report_path=args.tolerate_report,
        lint_path=args.lint,
        attribution_path=args.attribution,
        cost_path=args.cost,
        safety_path=args.safety,
        domain=args.domain,
    )
    rendered = format_pr_summary(summary, fmt=args.fmt)
    if args.out:
        pathlib.Path(args.out).write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
