# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Curate-split-only context improvement suggestions (`contextlift suggest`).

Translates `triage` failure buckets and negative `attribute` blame into
candidate rule patches (deterministic templates or an optional `--proposer-cmd`),
screens every candidate through `lint` / `lint_with_db` and `check_leakage`, and
emits a reviewable unified diff and Steward patch pack.

HARD INVARIANTS:
1. Strictly curate-split-only: hard-refuses if ANY question ID in `--report`
   appears in `--holdout-ids` (or workspace `holdout_ids.txt`).
2. Never auto-applies changes to `--spec`; human review and holdout proof are
   always required.
"""
from __future__ import annotations

import difflib
import json
import os
import pathlib
import shlex
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .export import Spec, read_spec
from .harness import EvalReport, load_report
from .leakage import check_leakage
from .lint import lint, lint_with_db
from .runners.command import safe_subprocess_env
from .triage import triage as triage_report


@dataclass
class CandidatePatch:
    target_file: str
    title: str
    rationale: str
    proposed_line: str
    lint_passed: bool
    lint_findings: list[str] = field(default_factory=list)
    leak_clean: bool = True
    leak_findings: list[str] = field(default_factory=list)
    unified_diff: str = ""


@dataclass
class SuggestResult:
    curate_questions_analyzed: int
    triage_buckets: dict[str, int]
    candidates: list[CandidatePatch]
    filtered_out: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "curate_questions_analyzed": self.curate_questions_analyzed,
            "triage_buckets": dict(self.triage_buckets),
            "filtered_out": self.filtered_out,
            "candidates": [
                {
                    "target_file": c.target_file,
                    "title": c.title,
                    "rationale": c.rationale,
                    "proposed_line": c.proposed_line,
                    "lint_passed": c.lint_passed,
                    "lint_findings": c.lint_findings,
                    "leak_clean": c.leak_clean,
                    "leak_findings": c.leak_findings,
                    "unified_diff": c.unified_diff,
                }
                for c in self.candidates
            ],
        }

    def to_markdown(self) -> str:
        lines = [
            "# Suggested Context Patches (Curate Split Only)",
            "",
            f"Analyzed {self.curate_questions_analyzed} working-set question(s). "
            f"All proposals require human review before editing the spec and holdout verification.",
            "",
        ]
        if self.triage_buckets:
            lines.append("## Failure Buckets")
            for bucket, count in sorted(self.triage_buckets.items(), key=lambda kv: -kv[1]):
                lines.append(f"- `{bucket}`: {count}")
            lines.append("")
        if not self.candidates:
            lines.append("No lint-clean, leak-free candidate patches were proposed.")
            return "\n".join(lines) + "\n"
        lines.append("## Candidate Patches")
        for idx, c in enumerate(self.candidates, start=1):
            status = "PASS" if (c.lint_passed and c.leak_clean) else "NEEDS REVIEW"
            lines.append(f"### {idx}. {c.title} (`{c.target_file}` | screen: {status})")
            lines.append(f"- Rationale: {c.rationale}")
            lines.append(f"- Lint clean: {c.lint_passed}; Leak clean: {c.leak_clean}")
            if c.lint_findings:
                lines.append(f"- Lint notes: {'; '.join(c.lint_findings)}")
            if c.leak_findings:
                lines.append(f"- Leak notes: {'; '.join(c.leak_findings)}")
            if c.unified_diff:
                lines.append("")
                lines.append("```diff")
                lines.append(c.unified_diff.rstrip())
                lines.append("```")
            lines.append("")
        return "\n".join(lines) + "\n"


def _load_id_set(path: str | pathlib.Path | None, *, label: str = "id file") -> set[str]:
    if not path:
        return set()
    p = pathlib.Path(path)
    if not p.is_file():
        raise SystemExit(
            f"REFUSED: {label} not found: {p}. "
            "Cannot verify holdout/curate split boundary when the ID file is missing."
        )
    return {
        line.strip().split("#rep")[0]
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def _screen_candidate(
    spec: Spec,
    target_rel: str,
    proposed_line: str,
    *,
    db: str | None = None,
    executor: Any | None = None,
    holdout_golds: list[tuple[str, str, str]] | None = None,
) -> tuple[bool, list[str], bool, list[str], str]:
    """Screen a candidate rule line through lint (+ optional --db) and check_leakage."""
    existing_body = ""
    found_idx = None
    for idx, (fname, body) in enumerate(spec.rules):
        if fname == target_rel or fname.endswith("/" + target_rel):
            existing_body = body
            found_idx = idx
            break
    new_body = (existing_body.rstrip("\n") + "\n" + proposed_line + "\n") if existing_body else (proposed_line + "\n")

    trial_rules = list(spec.rules)
    if found_idx is not None:
        trial_rules[found_idx] = (trial_rules[found_idx][0], new_body)
    else:
        trial_rules.append((target_rel, new_body))

    trial_spec = Spec(
        root=spec.root,
        schemas=spec.schemas,
        rules=trial_rules,
        terms=spec.terms,
        examples=spec.examples,
        relationships=spec.relationships,
    )
    if executor is not None:
        lrep = lint_with_db(trial_spec, executor=executor, db=db)
    elif db:
        lrep = lint_with_db(trial_spec, db=db)
    else:
        lrep = lint(trial_spec)
    lint_notes = [f"[{f.severity}] {f.check}: {f.detail}" for f in lrep.findings]

    leak_clean = True
    leak_notes: list[str] = []
    if holdout_golds:
        leak_rep = check_leakage(holdout_golds, new_body)
        if leak_rep.findings:
            leak_clean = False
            leak_notes = [f"{lf.gold_id}: {lf.kind}" for lf in leak_rep.findings]

    diff = "".join(
        difflib.unified_diff(
            existing_body.splitlines(keepends=True),
            new_body.splitlines(keepends=True),
            fromfile=f"a/rules/{target_rel}",
            tofile=f"b/rules/{target_rel}",
        )
    )
    return lrep.passed, lint_notes, leak_clean, leak_notes, diff


def suggest_patches(
    report: EvalReport | str | pathlib.Path,
    spec_path: str | pathlib.Path,
    *,
    curate_ids_path: str | pathlib.Path | None = None,
    holdout_ids_path: str | pathlib.Path | None = None,
    attribution_path: str | pathlib.Path | None = None,
    holdout_golds: list[tuple[str, str, str]] | None = None,
    db: str | None = None,
    proposer_cmd: str | None = None,
    pass_env: Sequence[str] | None = None,
) -> SuggestResult:
    """Propose lint- and leak-screened context patches strictly from curate-set failures."""
    eval_rep = load_report(report) if isinstance(report, (str, pathlib.Path)) else report
    report_ids = {r.id.split("#rep")[0] for r in eval_rep.results}

    holdout_ids = _load_id_set(holdout_ids_path, label="--holdout-ids")
    overlap = sorted(report_ids & holdout_ids)
    if overlap:
        raise SystemExit(
            f"REFUSED: suggest is strictly curate-split-only, but --report contains "
            f"{len(overlap)} reserved holdout question id(s): {', '.join(overlap[:5])}. "
            "Never curate from held-out questions."
        )

    curate_ids = _load_id_set(curate_ids_path, label="--curate-ids")
    if curate_ids:
        outside = sorted(report_ids - curate_ids)
        if outside:
            raise SystemExit(
                f"REFUSED: --report contains {len(outside)} id(s) outside --curate-ids "
                f"({', '.join(outside[:5])}). Pass a curate-only report."
            )

    spec = read_spec(spec_path)
    target_file = spec.rules[0][0] if spec.rules else "00-definitions.md"
    first_table = next(iter(sorted(spec.schemas)), "table_name")
    first_col = (
        next(iter(sorted(spec.schemas[first_table].columns)), "status")
        if first_table in spec.schemas and spec.schemas[first_table].columns
        else "status"
    )

    tr = triage_report(eval_rep, adjusted=False)
    bucket_counts: dict[str, int] = {}
    for item in tr.classified:
        bucket_counts[item.bucket] = bucket_counts.get(item.bucket, 0) + 1

    raw_proposals: list[tuple[str, str, str]] = []  # (title, rationale, proposed_line)

    # 1. Optional pluggable proposer command (receives curate-only failures, NEVER holdout)
    if proposer_cmd:
        payload = {
            "triage_buckets": bucket_counts,
            "failures": [
                {"id": c.id, "bucket": c.bucket, "question": c.question, "evidence": c.evidence}
                for c in tr.classified[:25]
            ],
            "tables": sorted(spec.schemas),
        }
        try:
            proc = subprocess.run(
                shlex.split(proposer_cmd, posix=(os.name != "nt")),
                shell=False,
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=safe_subprocess_env(pass_env),
                timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise SystemExit(f"proposer command timed out after 60s: {exc.cmd}") from exc
        except OSError as exc:
            raise SystemExit(f"failed to launch proposer command: {exc}") from exc
        if proc.returncode != 0:
            err = (proc.stderr or "").strip()[:240]
            raise SystemExit(f"proposer command exited with code {proc.returncode}: {err}")
        if proc.stdout.strip():
            try:
                data = json.loads(proc.stdout)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"proposer command returned invalid JSON: {exc}") from exc
            for item in (data if isinstance(data, list) else data.get("proposals", [])):
                if isinstance(item, dict) and item.get("proposed_line"):
                    raw_proposals.append((
                        str(item.get("title") or "Proposed rule patch"),
                        str(item.get("rationale") or "from proposer command"),
                        str(item["proposed_line"]).strip(),
                    ))

    # 2. Attribution negative-blame tightening suggestions
    if attribution_path and pathlib.Path(attribution_path).is_file():
        attr_data = json.loads(pathlib.Path(attribution_path).read_text(encoding="utf-8"))
        for imp in (attr_data.get("impacts") or []):
            broke = imp.get("broke") or []
            if not broke:
                continue
            rule = imp.get("rule") or {}
            phrase = str(rule.get("phrase") or "rule").strip()
            broke_ids = ", ".join(str(b[0] if isinstance(b, list) else b) for b in broke[:3])
            raw_proposals.append((
                f"Narrow regressed rule '{phrase}'",
                f"Rule broke curate question(s) {broke_ids}; restrict scope explicitly to its metric.",
                f'- "{phrase} (scoped)" -> On `{first_table}`: apply `{first_col}` filter only when the question asks for {phrase}.',
            ))

    # 3. Deterministic triage-driven templates aligned to triage.py bucket names
    for bucket, count in sorted(bucket_counts.items(), key=lambda kv: -kv[1]):
        if bucket in ("COLUMN_COUNT", "SHAPE"):
            raw_proposals.append((
                "Clarify projection columns",
                f"{count} curate failure(s) returned extra or missing columns ({bucket}).",
                f'- "Default projection" -> On `{first_table}`: return only the requested metric and grouping columns (no extra helper columns).',
            ))
        elif bucket in ("EMPTY_RESULT", "FILTER", "DATE", "WRONG_FILTER", "WRONG_VALUES"):
            raw_proposals.append((
                f"Clarify filter / business exclusion ({bucket})",
                f"{count} curate failure(s) fell in {bucket}; state the exact filter column and exclusions.",
                f'- "Default filter" -> On `{first_table}`: filter `{first_col}` using the exact warehouse codes documented in schema.',
            ))
        elif bucket in ("DID_NOT_RUN", "SCHEMA", "DIALECT", "GRAIN", "ROW_COUNT", "TIMEOUT", "SQL_ERROR", "WRONG_JOIN"):
            raw_proposals.append((
                f"Document grain and join key ({bucket})",
                f"{count} curate failure(s) fell in {bucket}; state table grain, dialect, and join condition explicitly.",
                f'- "Reporting grain" -> On `{first_table}`: aggregate at the requested entity grain using `{first_col}` without fan-out.',
            ))

    shared_executor = None
    if db and raw_proposals:
        from .backends_db import make_executor
        shared_executor = make_executor(db, timeout_seconds=30.0)

    screened: list[CandidatePatch] = []
    filtered_out = 0
    try:
        for title, rationale, line in raw_proposals:
            l_ok, l_notes, leak_ok, leak_notes, diff = _screen_candidate(
                spec,
                target_file,
                line,
                db=db,
                executor=shared_executor,
                holdout_golds=holdout_golds,
            )
            if not leak_ok:
                filtered_out += 1
                continue
            screened.append(CandidatePatch(
                target_file=target_file,
                title=title,
                rationale=rationale,
                proposed_line=line,
                lint_passed=l_ok,
                lint_findings=l_notes,
                leak_clean=leak_ok,
                leak_findings=leak_notes,
                unified_diff=diff,
            ))
    finally:
        close_fn = getattr(shared_executor, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:  # noqa: BLE001
                pass

    return SuggestResult(
        curate_questions_analyzed=len(eval_rep.results),
        triage_buckets=bucket_counts,
        candidates=screened,
        filtered_out=filtered_out,
    )
