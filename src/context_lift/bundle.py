# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""The pinned comparison as one static file: verdict.html plus verdict.json.

`collect` reads a workspace (index, manifests, saved reports, prediction
copies), checks that the two pinned arms differ only in context, and runs
the library's own ablate / triage / attribute in-process. `render` turns
that into HTML with inline CSS and no script, so the file opens from
file:// in any mail client or locked-down browser. Numbers are computed
here, by the CLI, never by a page. Exports: collect, render, write_bundle,
bundle_inventory.

The page reads in three bands, each for a different reader. The summary
says the word in plain English, whether anything broke, what a correct
answer cost and whether the number is the one to report, with no test
names on it. The steward view says what to check before repeating the
number, which questions moved, strict against tolerant scoring, and which
rules can be traced at all. The engineer forensics fold away the test
behind the word, every question, SQL and rule diffs, timing and spend.

What leaves with the file: every question, the answer key's SQL and the
model's, the first rows of both result sets for each wrong answer, the
rules file, and in verdict.json the --db spec (the billing project on
BigQuery, the path on SQLite). `include_rows=False` (`bundle --no-rows`)
drops the row previews; `bundle_inventory` counts the rest so the CLI can
say what is inside before anyone sends it on.
"""
from __future__ import annotations

import csv
import dataclasses
import difflib
import hmac
import html
import json
import os
import pathlib
import re
import string
from collections import Counter

from . import __version__
from .ablate import (UNGATED_WORD, AblationReport, ablate, pool,
                     question_level_lift, questions_for_target, safety_word,
                     verdict_word)
from .attest import certification_status, sha256_path, verify_attestation
from .attribute import attribute, parse_rules
from .backends_db import parse_db_spec
from .harness import EvalReport, load_report
from .io_atomic import atomic_write_text
from .metrics import McNemarResult, Proportion, proportion
from .review import NO, YES, answer_key_caveat
from .triage import BUCKET_MEANINGS, triage
from .workspace import (answer_key_review, fully_scored, has_context, input_paths,
                        only_holdout, rebuild_index, redact_uri_secrets, reserved_pair)

GATE_MEANINGS = {
    "NON_SELECT": "not a read-only SELECT/WITH",
    "PLACEHOLDER_COMMENT": "the SQL is a placeholder or comment, not a query",
    "EXEC_FAIL": "the gold raises when executed; fix the SQL",
    "OVER_BUDGET": "the byte ceiling turned the query away before it ran; "
                   "raise --max-bytes or narrow the question",
    "NO_ACCESS": "the platform refused the call (403); whoever owns the policy fixes it, "
                 "not the query's author",
    "TABLE_GONE": "the query names a table that no longer exists; drop the gold or "
                  "point it at the replacement",
    "TIMEOUT": "the gold ran past the time bound",
    "ZERO_ROWS": "the gold returns no rows; often a wrong filter or stale data",
    "DEGENERATE": "the gold returns a single trivial cell (NULL or 0)",
    "TRUNCATED": "the gold hit the row cap",
    "UNSTABLE": "two runs returned different rows (non-deterministic gold)",
    "TEXT_AGGREGATE": "sums or averages a text column; the ranking is meaningless",
}


# the luck sentence when the defended p is 1: the terminal report and
# verdict.html all print this one
EVEN_SWING = ("This swing is exactly what chance produces: as many questions moved one way "
              "as the other, or too few moved to tell.")


def fmt_p(p: float) -> str:
    """Two significant figures, formatted once here so the terminal and the
    file never disagree (0.625 printed as 0.63 on one and 0.62 on the other)."""
    return f"{p:.2g}"


def _safe_run_copy(workspace: pathlib.Path, run_id: str, rel_copy: str) -> pathlib.Path:
    """Resolve a manifest `copy` path strictly inside `<workspace>/runs/<run_id>`."""
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise ValueError(f"invalid run_id: {run_id!r}")
    run_root = (workspace / "runs" / run_id).resolve()
    target = (run_root / rel_copy).resolve()
    if not target.is_relative_to(run_root):
        raise ValueError(f"manifest copy path escapes run directory: {rel_copy!r}")
    return target


def _manifest(workspace: pathlib.Path, run_id: str) -> dict:
    return json.loads(_safe_run_copy(workspace, run_id, "manifest.json").read_text(encoding="utf-8"))


def _predictions_file(workspace: pathlib.Path, runs: dict, run_id: str) -> str:
    """Which predictions FILE a score run read: the path it was given,
    normalised. Never the file's content hash: `generate --reps 3` at
    temperature 0 writes three identical files, and keying by hash folded
    the three repetitions into one, so the arm reported one run (or the
    bundle refused a pairing of 3 against 1)."""
    try:
        record = _manifest(workspace, run_id).get("inputs", {}).get("predictions") or {}
    except (OSError, ValueError):
        record = {}
    path = record.get("path") if isinstance(record, dict) else None
    return os.path.normpath(path) if path else f"run:{run_id}"


def _arm_material(workspace: pathlib.Path, index: dict, arm: dict) -> dict:
    """Every scored rep of one arm: the report, and its predictions by id."""
    runs = {r["run_id"]: r for r in index["runs"]}
    # One score per predictions file, the newest: re-scoring the same file
    # is a duplicate observation, not a new repetition. Two files with the
    # same bytes are two repetitions (a deterministic agent repeats itself),
    # so the key is the file, not its hash.
    newest_by_file: dict[str, str] = {}
    for run_id in sorted(arm["score_runs"], key=lambda rid: runs[rid]["started_at"] or ""):
        newest_by_file[_predictions_file(workspace, runs, run_id)] = run_id
    score_runs = sorted(newest_by_file.values(),
                        key=lambda rid: runs[rid]["started_at"] or "")
    if not score_runs:
        raise SystemExit(f"arm {arm['arm_id']} ({arm['label']}) has no scored run; "
                         "run `contextlift score` on its predictions first")
    reports: list[EvalReport] = []
    predictions: list[dict[str, tuple[str, str, str]]] = []
    db_hashes: set[str] = set()
    for run_id in score_runs:
        manifest = _manifest(workspace, run_id)
        report_copy = manifest["outputs"]["save_report"][0]["copy"]
        reports.append(load_report(_safe_run_copy(workspace, run_id, report_copy)))
        preds_copy = manifest["inputs"]["predictions"]["copy"]
        with open(_safe_run_copy(workspace, run_id, preds_copy), newline="", encoding="utf-8") as handle:
            predictions.append({
                row["id"]: (row["question"], row["gold_sql"], row["pred_sql"])
                for row in csv.DictReader(handle)
            })
        db_rec = manifest["inputs"].get("db") or {}
        db_sha = db_rec.get("sha256")
        if db_sha:
            db_hashes.add(db_sha)
        elif db_rec.get("kind") in ("bigquery", "postgres", "snowflake", "databricks") and db_rec.get("path"):
            db_hashes.add(f"{db_rec['kind']}:{redact_uri_secrets(str(db_rec['path']))}")
    context_text = None
    context_file = ""
    first = _manifest(workspace, arm["generate_runs"][0])
    context_record = first["inputs"].get("context")
    if context_record and context_record.get("copy"):
        context_text = _safe_run_copy(
            workspace, first["run_id"], context_record["copy"]
        ).read_text(encoding="utf-8")
    if context_record and context_record.get("path"):
        context_file = pathlib.Path(context_record["path"]).name
    on_holdout = bool(score_runs) and all(runs[rid]["on_holdout"] for rid in score_runs)
    return {"arm": arm, "score_runs": score_runs, "reports": reports,
            "predictions": predictions, "db_hashes": db_hashes,
            "context_text": context_text, "context_file": context_file,
            "on_holdout": on_holdout,
            "retrieval": _retrieval_of(workspace, first, predictions)}


def _retrieval_of(workspace: pathlib.Path, manifest: dict,
                  predictions: list[dict]) -> dict | None:
    """What a retriever served the arm, or None when nothing was retrieved:
    the input file's hash (a leak run is matched by it), how many scored
    questions got text and how many got nothing. The counts come from the
    manifest's telemetry when generate recorded them, else from the file
    copy against the ids that were scored."""
    record = manifest.get("inputs", {}).get("context_per_question")
    if not record or not record.get("copy"):
        return None
    ids = list(predictions[0]) if predictions else []
    counts = (manifest.get("telemetry") or {}).get("retrieval")
    if not (isinstance(counts, dict) and {"served", "nothing"} <= set(counts)):
        mapping = json.loads((workspace / "runs" / manifest["run_id"] / record["copy"]).read_text(encoding="utf-8"))
        served = sum(1 for qid in ids if mapping.get(qid))
        counts = {"served": served, "nothing": len(ids) - served}
    return {"input_sha256": record["sha256"], "path": record["path"],
            "n_questions": len(ids), "served": counts["served"], "nothing": counts["nothing"]}


def _luck_text(p: float) -> str:
    """How often luck alone would do this, in 100 tries, as words. Below half a
    percent there is no honest integer: "0 in 100" says it cannot happen."""
    if p >= 0.995:
        return "about 100"
    if p < 0.005:
        return "fewer than 1"
    return str(round(p * 100))


def _identity_check(base: dict, cand: dict) -> str:
    """The sentence a paired test needs, or a refusal naming what differs."""
    differences = []
    b_arm, c_arm = base["arm"], cand["arm"]
    if b_arm["questions_sha256"] and c_arm["questions_sha256"] \
            and b_arm["questions_sha256"] != c_arm["questions_sha256"]:
        differences.append("questions file")
    if b_arm["model"] != c_arm["model"]:
        differences.append(f"model ({b_arm['model']} vs {c_arm['model']})")
    # an agent run through --backend command: the same program, the same
    # version, on both sides, or the difference is the agent and not the context
    for field, name in (("backend", "backend"), ("runner_version", "agent version")):
        if b_arm.get(field) != c_arm.get(field):
            differences.append(f"{name} ({b_arm.get(field)} vs {c_arm.get(field)})")
    if len(base["db_hashes"] | cand["db_hashes"]) > 1:
        differences.append("database")
    if differences:
        raise SystemExit("cannot compare: the arms differ in "
                         + ", ".join(differences)
                         + ", not only in context; the paired test would be invalid")
    who = "agent" if c_arm.get("backend") == "command" else "model"
    return ("the two arms differ only in the context given to the model: "
            f"{b_arm['label']} vs {c_arm['label']}; same questions, same {who}, "
            "same database")


def _newest(index: dict, command: str, predicate=lambda run, manifest: True,
            workspace: pathlib.Path | None = None):
    runs = [r for r in index["runs"] if r["command"] == command and r["finished"]]
    for run in sorted(runs, key=lambda r: r["started_at"] or "", reverse=True):
        manifest = _manifest(workspace, run["run_id"]) if workspace else {}
        if predicate(run, manifest):
            return run, manifest
    return None, None


def _normalize_round_gates(raw_gates) -> list[dict]:
    """Normalize round gate entries from telemetry dicts or [name, passed, detail] sequences."""
    normalized: list[dict] = []
    for item in (raw_gates or ()):
        if isinstance(item, dict) and item.get("name"):
            normalized.append({
                "name": str(item["name"]),
                "passed": bool(item.get("passed")),
                "detail": str(item.get("detail") or ""),
            })
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            normalized.append({
                "name": str(item[0]),
                "passed": bool(item[1]),
                "detail": str(item[2]) if len(item) >= 3 and item[2] is not None else "",
            })
    return normalized


def _round_context_info(workspace: pathlib.Path, index: dict, cand_arm: dict) -> dict | None:
    """Return recorded round/gate metadata when the candidate arm came from `contextlift round`."""
    from_round = False
    for gid in cand_arm.get("generate_runs") or []:
        try:
            gen_manifest = _manifest(workspace, gid)
        except (OSError, ValueError):
            continue
        if (gen_manifest.get("options") or {}).get("source_round"):
            from_round = True
            break

    cand_ctx_sha = cand_arm.get("context_sha256")
    round_runs = sorted(
        (r for r in index["runs"] if r["command"] == "round" and r["finished"]),
        key=lambda r: (r.get("started_at") or "", r.get("run_id") or ""),
        reverse=True,
    )

    matched_run = None
    matched_manifest = None
    if cand_ctx_sha:
        for run in round_runs:
            try:
                manifest = _manifest(workspace, run["run_id"])
            except (OSError, ValueError):
                continue
            if (manifest.get("telemetry") or {}).get("context_sha256") == cand_ctx_sha:
                matched_run, matched_manifest = run, manifest
                break
    if matched_run is None and from_round and round_runs:
        for run in round_runs:
            try:
                matched_manifest = _manifest(workspace, run["run_id"])
                matched_run = run
                break
            except (OSError, ValueError):
                continue

    if matched_run is None:
        if not from_round:
            return None
        return {
            "run_id": None,
            "verdict": None,
            "reason": "",
            "gates": [],
            "n_golds": None,
            "n_curate": None,
            "n_holdout": None,
            "gold_errors": 0,
            "gold_error_ids": [],
            "allow_lint_refusals": False,
            "lint_refusals": [],
        }

    telemetry = matched_manifest.get("telemetry") or {}
    gates = _normalize_round_gates(telemetry.get("gates"))
    verdict_word_val = telemetry.get("verdict")
    reason = str(telemetry.get("reason") or "")
    n_golds = telemetry.get("n_golds")
    n_curate = telemetry.get("n_curate")
    n_holdout = telemetry.get("n_holdout")
    gold_errors = int(telemetry.get("gold_errors") or 0)
    gold_error_ids = [str(i) for i in (telemetry.get("gold_error_ids") or [])]
    allow_lint_refusals = bool(telemetry.get("allow_lint_refusals"))
    lint_refusals = list(telemetry.get("lint_refusals") or [])

    if not gates:
        out_rec = (matched_manifest.get("outputs", {}).get("out") or [{}])[0]
        if out_rec.get("copy"):
            try:
                out_data = json.loads(
                    (workspace / "runs" / matched_run["run_id"] / out_rec["copy"]).read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                out_data = {}
            if isinstance(out_data, dict):
                gates = _normalize_round_gates(out_data.get("gates"))
                round_obj = out_data.get("round") or {}
                if verdict_word_val is None:
                    verdict_word_val = round_obj.get("verdict")
                if not reason:
                    reason = str(round_obj.get("reason") or "")
                if n_curate is None:
                    n_curate = round_obj.get("n_curate")
                if n_holdout is None:
                    n_holdout = round_obj.get("n_holdout")
                if n_golds is None and n_curate is not None and n_holdout is not None:
                    n_golds = int(n_curate) + int(n_holdout)
                lint_obj = round_obj.get("lint") or {}
                if not lint_refusals and lint_obj.get("refusals"):
                    lint_refusals = list(lint_obj.get("refusals") or [])
                    allow_lint_refusals = bool(lint_obj.get("allow_lint_refusals"))

    return {
        "run_id": matched_run["run_id"],
        "verdict": verdict_word_val,
        "reason": reason,
        "gates": gates,
        "n_golds": n_golds,
        "n_curate": n_curate,
        "n_holdout": n_holdout,
        "gold_errors": gold_errors,
        "gold_error_ids": gold_error_ids,
        "allow_lint_refusals": allow_lint_refusals,
        "lint_refusals": lint_refusals,
        "spec_path": (matched_manifest.get("options") or {}).get("spec"),
    }


def _ablation_from_dict(data: dict) -> AblationReport:
    """An ablate run's saved report (`--json` payload) back as the dataclass,
    so a reading saved by the CLI prints through the same summary, word and
    sentences as a fresh one.

    The lift is recomputed from `per_question` when the file carries it: the
    question-level mean d_bar is the number `ablate` prints, and a report
    saved by an older version could hold a pooled per-answer difference that
    would put a second, different lift on the page. Its integrity checks come
    back too, so a reading the answer-key check refused stays INVALID.
    """
    per_question = tuple(data.get("per_question") or ())
    lift = question_level_lift(per_question)
    return AblationReport(
        without_context=Proportion(**data["without_context"]),
        with_context=Proportion(**data["with_context"]),
        lift=data["lift"] if lift is None else lift,
        mcnemar=McNemarResult(**data["mcnemar"]),
        n_paired=data["n_paired"], adjusted=data.get("adjusted", False),
        broke_ids=tuple(data.get("broke_ids") or ()), fixed_ids=tuple(data.get("fixed_ids") or ()),
        n_questions=data.get("n_questions"), n_reps=data.get("n_reps"),
        clustered=McNemarResult(**data["clustered"]) if data.get("clustered") else None,
        per_question=per_question,
        churn=data.get("churn"), reps_identical=data.get("reps_identical"),
        gates=tuple(tuple(g) for g in (data.get("gates") or ())))


def _ablate_reading(ablation: AblationReport) -> dict:
    """One ablation as the texts a page prints, so no caller rounds twice."""
    low, high = ablation.lift_interval()
    word, p_defended = verdict_word(ablation)
    test = ablation.defended
    n_needed = None
    if word == "NOT PROVEN" and abs(ablation.lift) > 0:
        n_needed = questions_for_target(round(abs(ablation.lift) * 100.0, 1))
    return {"word": word, "p_text": fmt_p(p_defended),
            "lift": ablation.lift,
            "without_text": f"{ablation.without_context.point:.1%}",
            "with_text": f"{ablation.with_context.point:.1%}",
            "lift_text": f"{ablation.lift:+.1%}".replace("%", " pts"),
            "lift_interval_text": f"[{low:+.1%}, {high:+.1%}]".replace("%", ""),
            "fixed": test.c, "broke": test.b,
            "n_questions": ablation.n_defended, "n_reps": ablation.n_reps or 1,
            "n_needed": n_needed,
            "sentences": ablation.verdict_sentences(),
            "broke_ids": list(ablation.broke_ids), "fixed_ids": list(ablation.fixed_ids)}


def _safe_broke_shapes(
    workspace: pathlib.Path,
    manifest: dict,
    broke_ids: list[str],
) -> dict[str, int]:
    """Count non-leaking failure shapes on broken holdout IDs without exposing
    any holdout question text, SQL, or answer rows."""
    if not broke_ids:
        return {}
    base_broke = {qid.split("#rep")[0] for qid in broke_ids}
    with_inputs = manifest.get("inputs", {}).get("with_report")
    records = with_inputs if isinstance(with_inputs, list) else ([with_inputs] if isinstance(with_inputs, dict) else [])
    run_id = manifest.get("run_id") or ""
    counts: Counter = Counter()
    seen: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        candidate_path = None
        if rec.get("copy") and run_id:
            try:
                p = _safe_run_copy(workspace, run_id, rec["copy"])
            except ValueError:
                p = None
            if p is not None and p.is_file():
                candidate_path = p
        if candidate_path is None:
            continue
        try:
            rep = load_report(candidate_path)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        for res in rep.results:
            bid = res.id.split("#rep")[0]
            if bid not in base_broke or bid in seen or res.execution_correct:
                continue
            seen.add(bid)
            verdict = (res.verdict or "").upper()
            detail = res.detail or ""
            if verdict == "MISMATCH" and _more_columns(detail):
                counts["extra-column mismatch"] += 1
            elif verdict in ("ERROR", "EXEC_ERROR", "SQL_ERROR", "TIMEOUT", "REFUSED"):
                counts["execution or syntax error"] += 1
            elif verdict == "EMPTY":
                counts["empty result"] += 1
            else:
                counts["value mismatch"] += 1
    return dict(counts.most_common())


def _values(value) -> list:
    """A manifest input hash, written as one value or as a list, always a list."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _report_hashes(workspace: pathlib.Path, score_runs: list[str]) -> set[str]:
    shas = set()
    for run_id in score_runs:
        record = (_manifest(workspace, run_id)["outputs"].get("save_report") or [{}])[0]
        if record.get("sha256"):
            shas.add(record["sha256"])
    return shas


def reserved_reading_run(workspace: pathlib.Path, index: dict) -> dict | None:
    """The `ablate` that read the two twins answered over holdout.csv against
    each other: the end of the loop. Matched by the report hashes the run was
    given, so a reading is the one over exactly those two arms; the command
    carries no `--ids`, because each twin holds reserved rows only."""
    baseline, candidate = reserved_pair(index)
    if not (baseline and candidate):
        return None
    without = _report_hashes(workspace, baseline[1]["score_runs"])
    with_context = _report_hashes(workspace, candidate[1]["score_runs"])
    if not (without and with_context):
        return None
    ablates = [r for r in index["runs"] if r["command"] == "ablate"
               and r["finished"] and r["exit_code"] == 0]
    for run in sorted(ablates, key=lambda r: r["started_at"] or "", reverse=True):
        given_without = set(_values(run["inputs"].get("without_report")))
        given_with = set(_values(run["inputs"].get("with_report")))
        if (given_without and given_with
                and given_without <= without and given_with <= with_context):
            return run
    return None


def holdout_readings(workspace: pathlib.Path, index: dict) -> list[dict]:
    """Every reading of the reserved questions, oldest first: the plain
    `ablate` over the two twins answered over holdout.csv, and any `ablate
    --ids` / `climb --ids` run over the split's reserved id list (reports that
    hold both halves). One run is one look, both arms included. An ablate run
    carries its report's numbers as text; a climb run the rate of each round."""
    readings = []
    looks = [r for r in index["runs"] if r["command"] in ("ablate", "climb")
             and r["on_holdout"] and r["finished"] and r["exit_code"] == 0]
    twin = reserved_reading_run(workspace, index)
    if twin and twin["run_id"] not in {r["run_id"] for r in looks}:
        looks.append(twin)
    for run in sorted(looks, key=lambda r: r["started_at"] or ""):
        manifest = _manifest(workspace, run["run_id"])
        entry = {"run_id": run["run_id"], "command": run["command"],
                 "started_at": run["started_at"], "argv": manifest.get("argv", [])}
        record = (manifest.get("outputs", {}).get("save_report") or [{}])[0]
        data = None
        if record.get("copy"):
            try:
                data = json.loads((workspace / "runs" / run["run_id"] / record["copy"]).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
        if data and run["command"] == "ablate":
            reading_dict = _ablate_reading(_ablation_from_dict(data))
            if reading_dict.get("broke_ids"):
                reading_dict["broke_shapes"] = _safe_broke_shapes(
                    workspace, manifest, reading_dict["broke_ids"]
                )
            entry.update(reading_dict)
        elif data and run["command"] == "climb":
            entry["rounds"] = [{"label": r["label"], "rate_text": f"{r['rate']['point']:.1%}"}
                               for r in data.get("rounds", [])]
        readings.append(entry)
    return readings


# --- the slide sections: computed from what the workspace already holds ----

def _heading(text: str | None, fallback: str) -> str:
    """The "# heading" line of a rules file, else the fallback; the same
    rule the rounds ledger uses for a version's name."""
    for line in (text or "").splitlines():
        if line.startswith("# "):
            return line[2:].strip() or fallback
    return fallback


def _failure_shapes(base_pooled: EvalReport, cand_pooled: EvalReport) -> dict:
    """Failures by shape in both arms, side by side. Counted per question,
    not per repetition: a question that failed in any run counts once, in
    the bucket of its first failing run, the way the per-question table
    names a bucket. Largest bucket first."""
    def per_question(pooled: EvalReport) -> Counter:
        bucket_of: dict[str, str] = {}
        for item in triage(pooled).classified:
            bucket_of.setdefault(item.id.split("#rep")[0], item.bucket)
        return Counter(bucket_of.values())
    without, with_ = per_question(base_pooled), per_question(cand_pooled)
    names = sorted(set(without) | set(with_), key=lambda b: (-(without[b] + with_[b]), b))
    return {"buckets": [{"bucket": b, "meaning": BUCKET_MEANINGS.get(b, ""),
                         "without": without.get(b, 0), "with": with_.get(b, 0)} for b in names],
            "n_failed": {"without": sum(without.values()), "with": sum(with_.values())}}


def _context_notes(workspace: pathlib.Path, index: dict) -> dict[str, str]:
    """The `context-write --note` behind each version of the rules, by the
    hash of the bytes it wrote: the one line a person gave on why. The
    rounds table showed "rules v2" and dropped the reason, which is the part
    a reader of the ledger actually wants. The newest note for a hash wins."""
    notes: dict[str, str] = {}
    runs = [r for r in index["runs"] if r["command"] == "context-write"
            and r["finished"] and r["exit_code"] == 0]
    for run in sorted(runs, key=lambda r: r["started_at"] or ""):
        try:
            manifest = _manifest(workspace, run["run_id"])
        except (OSError, ValueError):
            continue
        record = (manifest.get("outputs", {}).get("to") or [{}])[0]
        note = str((manifest.get("options") or {}).get("note") or "").strip()
        if not note:
            version = (manifest.get("outputs", {}).get("version_out") or [{}])[0]
            if version.get("copy"):
                try:
                    note = str(json.loads((workspace / "runs" / run["run_id"]
                                           / version["copy"]).read_text(encoding="utf-8")).get("note") or "").strip()
                except (OSError, ValueError, AttributeError):
                    note = ""
        if record.get("sha256") and note:
            notes[record["sha256"]] = note
    return notes


def _rounds_table(workspace: pathlib.Path, index: dict, base_pooled: EvalReport) -> list[dict]:
    """Every fully scored context arm against the pinned baseline, in the
    order the versions first appeared: the ledger a slide shows. The same
    arithmetic as the verdict card (ablate over the pooled reports); an arm
    that cannot be paired says why instead of showing a number. Not
    loop.api_rounds, which calls collect and would call this again."""
    # a twin answered over the reserved questions is not a round: it belongs
    # to the reading at the end, and pairing it with the baseline would
    # compare two different question sets
    versions = sorted((a for a in index["arms"]
                       if has_context(a) and fully_scored(a) and not only_holdout(a)),
                      key=lambda a: a["first_seen"])
    notes = _context_notes(workspace, index)
    rows = []
    for n, arm in enumerate(versions, start=1):
        retrieved = arm.get("retrieved_sha256")
        row = {"n": n, "arm_id": arm["arm_id"], "label": arm["label"], "runs": None,
               "rule_lines": 0, "context": "no context file", "error": None,
               "note": notes.get(arm.get("context_sha256") or "", "")}
        try:
            material = _arm_material(workspace, index, arm)
            row["label"] = _heading(material["context_text"],
                                    f"retrieved {retrieved[:12]}" if retrieved else f"rules v{n}")
            row["runs"] = len(material["reports"])
            row.update(_context_used(material, arm))
            reading = _ablate_reading(ablate(base_pooled, pool(material["reports"])))
        except (SystemExit, ValueError) as refusal:
            row["error"] = str(refusal)
            rows.append(row)
            continue
        for key in ("sentences", "broke_ids", "fixed_ids"):
            reading.pop(key)
        row.update(reading)
        rows.append(row)
    return rows


def _count_rule_lines(context_text: str | None) -> int:
    return sum(1 for line in (context_text or "").splitlines() if line.startswith("- "))


def _context_used(material: dict, arm: dict) -> dict:
    """What one round gave the model, in words and as a rule-line count.

    The rounds table showed a rules round with 8 lines beside a retrieval
    round, and the page said "the rules file (0 lines)" for both, because the
    only context it described was the candidate's.
    """
    lines = _count_rule_lines(material["context_text"])
    if lines:
        used = f"{lines} rule lines"
    elif material["retrieval"]:
        retrieval = material["retrieval"]
        used = (f"retrieved text for {retrieval['served']} of "
                f"{retrieval['n_questions']} questions")
    elif material["context_text"]:
        used = "a context file with no rule lines"
    elif arm.get("examples_sha256"):
        used = "worked examples only"
    else:
        used = "no context file"
    return {"rule_lines": lines, "context": used}


def _routing_accuracy(workspace: pathlib.Path, index: dict) -> list[dict]:
    """Table accuracy per routing arm, from the score-routing runs that saved
    a report. A run is matched to the arm whose generate run wrote the
    routing sidecar it scored (by hash, the index's lineage); a run over a
    file no arm produced is grouped by that file's name. Repetitions pool by
    adding their counts. Empty when no routing report exists."""
    arms = {a["arm_id"]: a for a in index["arms"]}
    groups: dict[str, dict] = {}
    runs = [r for r in index["runs"] if r["command"] == "score-routing"
            and r["finished"] and r["exit_code"] == 0]
    for run in sorted(runs, key=lambda r: r["started_at"] or ""):
        manifest = _manifest(workspace, run["run_id"])
        record = (manifest.get("outputs", {}).get("save_report") or [{}])[0]
        if not record.get("copy"):
            continue
        try:
            report = load_report(workspace / "runs" / run["run_id"] / record["copy"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        arm = arms.get(run["arm_id"]) if run.get("arm_id") else None
        source = (manifest.get("inputs", {}).get("predictions") or {}).get("path") or run["run_id"]
        key = run["arm_id"] or pathlib.Path(source).name
        group = groups.setdefault(key, {
            "arm_id": run.get("arm_id"), "label": arm["label"] if arm else pathlib.Path(source).name,
            "role": ("baseline" if run.get("arm_id") == index["pins"].get("baseline") else
                     "candidate" if run.get("arm_id") == index["pins"].get("candidate") else None),
            "runs": [], "k": 0, "n": 0})
        group["runs"].append(run["run_id"])
        group["k"] += report.execution.k
        group["n"] += report.execution.n
    for group in groups.values():
        rate = proportion(group["k"], group["n"])
        group.update(rate_text=f"{rate.point:.1%}", low_text=f"{rate.low:.1%}",
                     high_text=f"{rate.high:.1%}")
    return list(groups.values())


def _question_funnel(workspace: pathlib.Path, index: dict, gate: dict | None) -> dict:
    """Where the answer key came from, as counts: mine's candidates and how
    many were gate-clean, the review's kept and rejected-by-reason (read
    from the sheet the finishing run took in), the gate's flagged count,
    the split's sizes. None for a stage that did not run here."""
    def newest(command: str, predicate=lambda manifest: True):
        runs = [r for r in index["runs"] if r["command"] == command
                and r["finished"] and r["exit_code"] == 0]
        for run in sorted(runs, key=lambda r: r["started_at"] or "", reverse=True):
            manifest = _manifest(workspace, run["run_id"])
            if predicate(manifest):
                return run, manifest
        return None, None

    def rows_of(run_id: str, copy: str) -> list[dict]:
        with open(workspace / "runs" / run_id / copy, newline="") as handle:
            return list(csv.DictReader(handle))

    mined = None
    run, manifest = newest("mine", lambda m: bool((m.get("outputs", {}).get("out") or [{}])[0].get("copy")))
    if run:
        rows = rows_of(run["run_id"], manifest["outputs"]["out"][0]["copy"])
        mined = {"run_id": run["run_id"], "candidates": len(rows),
                 "clean": sum(1 for r in rows if (r.get("gate_status") or "ok") == "ok"),
                 "source": input_paths(manifest, "queries")}
    reviewed = None
    run, manifest = newest("review", lambda m: bool((m.get("inputs", {}).get("sheet") or {}).get("copy")))
    if run:
        rows = rows_of(run["run_id"], manifest["inputs"]["sheet"]["copy"])
        decisions = [(r.get("keep") or "").strip().lower() for r in rows]
        rejected = Counter((r.get("reason") or "(no reason given)").strip()
                           for r, keep in zip(rows, decisions) if keep in NO)
        reviewed = {"run_id": run["run_id"], "total": len(rows),
                    "kept": sum(1 for keep in decisions if keep in YES),
                    "rejected": dict(rejected.most_common())}
    split = None
    run, manifest = newest("split")
    if run:
        def count(flag: str) -> int:
            record = (manifest.get("outputs", {}).get(flag) or [{}])[0]
            if not record.get("copy"):
                return 0
            return len((workspace / "runs" / run["run_id"] / record["copy"]).read_text(encoding="utf-8").split())
        split = {"run_id": run["run_id"], "curate": count("out_curate"), "holdout": count("out_holdout")}
    return {"mined": mined, "reviewed": reviewed,
            "gate": {"run_id": gate["run_id"], "n": gate["n"], "flagged": gate["flagged"]} if gate else None,
            "split": split}


def _spend(workspace: pathlib.Path, index: dict) -> dict:
    """Total spend over the recorded runs: model calls (telemetry
    `estimated_cost_usd`: generate, mine --write-questions) and warehouse
    scans (telemetry `usd`: every BigQuery command). The Usage screen shows
    the same figures per run."""
    model = warehouse = 0.0
    counted = 0
    for run in index["runs"]:
        telemetry = _manifest(workspace, run["run_id"]).get("telemetry") or {}
        model_usd = telemetry.get("estimated_cost_usd") or 0.0
        warehouse_usd = telemetry.get("usd") or 0.0
        if model_usd or warehouse_usd:
            counted += 1
        model += model_usd
        warehouse += warehouse_usd
    return {"model_usd": round(model, 4), "warehouse_usd": round(warehouse, 4),
            "total_usd": round(model + warehouse, 4), "runs_with_spend": counted,
            "text": f"${model + warehouse:.4f}"}


def _slide_keys(workspace: pathlib.Path, index: dict, ablation: AblationReport,
                base_pooled: EvalReport, cand_pooled: EvalReport, gate: dict | None) -> dict:
    """The keys a slide is built from, beside the verdict card's."""
    low, high = ablation.lift_interval()
    return {
        "verdict_sentences": ablation.verdict_sentences(),
        "lift_interval_text": f"[{low:+.1%}, {high:+.1%}]".replace("%", " pts"),
        "holdout_readings": holdout_readings(workspace, index),
        "failure_shapes": _failure_shapes(base_pooled, cand_pooled),
        "rounds": _rounds_table(workspace, index, base_pooled),
        "routing": _routing_accuracy(workspace, index),
        "funnel": _question_funnel(workspace, index, gate),
        "spend": _spend(workspace, index),
    }


def _more_columns(detail: str) -> bool:
    """True when a strict MISMATCH's shape note says the prediction returned
    more columns than the answer key on the same number of rows: the shape a
    harmless display column takes under strict scoring."""
    match = re.search(r"different column count: gold (\d+), prediction (\d+)", detail or "")
    return bool(match) and int(match.group(2)) > int(match.group(1))


def _strict_tolerate(base_reports: list[EvalReport], cand_reports: list[EvalReport]) -> dict:
    """Strict accuracy (exact columns) beside accuracy that tolerates extra
    columns, per setup, counted per answer like the rates in the lead.

    A report scored with `--extra-columns tolerate` marks an answer that only
    matched after dropping extra columns as MATCH_EXTRA_COLUMNS: right under
    the tolerant rule, wrong under the strict one, so both rates are known.
    A strictly scored report cannot say what tolerating would have given, so
    it counts the strict misses whose only recorded difference is more
    columns than the answer key, the ones worth re-scoring.
    """
    def tally(reports: list[EvalReport]) -> dict:
        n = strict = tolerate = extra_matched = extra_missed = 0
        for report in reports:
            for result in report.results:
                if result.execution_correct is None:
                    continue
                n += 1
                if result.verdict == "MATCH_EXTRA_COLUMNS":
                    tolerate += 1
                    extra_matched += 1
                elif result.execution_correct:
                    strict += 1
                    tolerate += 1
                elif result.verdict == "MISMATCH" and _more_columns(result.detail):
                    extra_missed += 1
        def rate(k: int) -> float:
            return (k / n) if n else 0.0
        return {"n": n, "strict": strict, "tolerate": tolerate,
                "extra_matched": extra_matched, "extra_missed": extra_missed,
                "strict_text": f"{rate(strict):.1%}", "tolerate_text": f"{rate(tolerate):.1%}"}
    without, with_ = tally(base_reports), tally(cand_reports)
    return {"without": without, "with": with_,
            "tolerated": bool(without["extra_matched"] or with_["extra_matched"])}


def _cost_per_correct(base_arm: dict, cand_arm: dict, ablation: AblationReport) -> dict:
    """Model spend per correct answer, per setup, or None with the reason.

    None whenever nothing measured the spend: imported predictions and an
    offline backend record no cost, and the customer's own agent run through
    --backend command keeps its spend to itself. A zero recorded spend is
    reported as not measured too, because "$0.0000 per correct answer" reads
    as free when it means nobody counted.
    """
    def per(arm: dict, correct: int) -> float | None:
        cost = arm.get("cost_usd")
        if cost is None or cost <= 0 or correct <= 0:
            return None
        return cost / correct
    if cand_arm.get("backend") == "command":
        reason = "your own agent's spend is not visible here, so there is no cost to divide"
        return {"without": None, "with": None, "text": "N/A", "reason": reason}
    without = per(base_arm, ablation.without_context.k)
    with_ = per(cand_arm, ablation.with_context.k)
    if with_ is None and without is None:
        return {"without": None, "with": None, "text": "N/A",
                "reason": ("no model spend was recorded for these runs (imported "
                           "predictions or an offline backend), so there is no cost to divide")}
    text = f"${with_:.4f}" if with_ is not None else "N/A"
    reason = (f"with the context, against ${without:.4f} without it" if without is not None
              else "with the context; the run without it recorded no spend")
    return {"without": without, "with": with_, "text": text, "reason": reason}


def _arm_forensics(workspace: pathlib.Path, runs: dict, arm: dict,
                   score_runs: list[str]) -> dict:
    """Wall-clock time and warehouse bytes one setup cost, from the recorded
    runs. None means not recorded, which is not the same as zero."""
    def seconds(run_ids: list[str]) -> float | None:
        values = [runs[r]["duration_seconds"] for r in run_ids
                  if r in runs and runs[r].get("duration_seconds") is not None]
        return round(sum(values), 3) if values else None
    billed = []
    for run_id in score_runs:
        try:
            telemetry = _manifest(workspace, run_id).get("telemetry") or {}
        except (OSError, ValueError):
            continue
        if telemetry.get("bytes_billed") is not None:
            billed.append(int(telemetry["bytes_billed"]))
    return {"generate_seconds": seconds(arm.get("generate_runs") or []),
            "score_seconds": seconds(score_runs),
            "runs": len(score_runs),
            "bytes_billed": sum(billed) if billed else None}


def _rule_diff(base_text: str | None, cand_text: str | None,
               base_label: str, cand_label: str) -> str:
    """The rules the candidate was given against the rules the baseline was
    given, as a unified diff. The workspace keys rules by hash, not by git
    commit, so this is the diff the comparison actually measured."""
    return "\n".join(difflib.unified_diff(
        (base_text or "").splitlines(), (cand_text or "").splitlines(),
        fromfile=f"without context ({base_label})", tofile=f"with {cand_label}",
        lineterm=""))


def _mask_rows_preview(rows_preview: dict | None) -> dict | None:
    """Mask PII and credential values in scorer row previews before embedding in bundle outputs."""
    if not isinstance(rows_preview, dict):
        return rows_preview
    from .steward_review import _mask_cell_value

    masked = dict(rows_preview)
    for side in ("gold", "pred"):
        side_rows = masked.get(side)
        if isinstance(side_rows, list):
            clean_rows = []
            for row in side_rows:
                if isinstance(row, dict):
                    clean_rows.append(
                        {str(k): _mask_cell_value(str(k), v, format_numbers=False) for k, v in row.items()}
                    )
                else:
                    clean_rows.append(row)
            masked[side] = clean_rows
    return masked


def collect(workspace: str | pathlib.Path, baseline: str | None = None,
            candidate: str | None = None, include_rows: bool = True,
            sign_key: str | None = None,
            attestation_path: str | pathlib.Path | None = None) -> dict:
    """Everything verdict.html shows, as one JSON-serializable dict.

    With include_rows off, each `scorer_saw` keeps the verdict and the
    shape note (row and column counts, no values) and its `rows` is None.
    """
    workspace = pathlib.Path(workspace)
    index = rebuild_index(workspace)
    pins = index["pins"]
    baseline = baseline or pins.get("baseline")
    candidate = candidate or pins.get("candidate")
    if not baseline or not candidate:
        raise SystemExit("no baseline/candidate: the index picks the version without rules "
                         "and the newest fully scored version with rules by itself, so score "
                         "both first; `contextlift pin baseline ARM` / `pin candidate ARM` "
                         "overrides that choice")
    arms = {a["arm_id"]: a for a in index["arms"]}
    for name, arm_id in (("baseline", baseline), ("candidate", candidate)):
        if arm_id not in arms:
            raise SystemExit(f"{name} arm {arm_id} is not in index.json")
    base = _arm_material(workspace, index, arms[baseline])
    cand = _arm_material(workspace, index, arms[candidate])
    if len(base["reports"]) != len(cand["reports"]):
        raise SystemExit(
            f"cannot compare: baseline has {len(base['reports'])} scored "
            f"predictions file(s), candidate {len(cand['reports'])}; the paired "
            "test lines runs up one to one, so score the same number per arm")
    identity = _identity_check(base, cand)

    try:
        ablation = ablate(pool(base["reports"]), pool(cand["reports"]))
    except ValueError as exc:
        raise SystemExit(f"cannot compare: {exc}") from exc
    # The page's "difference" is the question-level mean lift d_bar, the
    # number `ablate` prints on the terminal. Recomputed from the
    # per-question entries the page also lists, so the figure and the rows
    # under it are one computation.
    d_bar = question_level_lift(ablation.per_question)
    if d_bar is not None and d_bar != ablation.lift:
        ablation = dataclasses.replace(ablation, lift=d_bar)
    word, p_defended = verdict_word(ablation)

    cand_pooled = pool(cand["reports"])
    buckets: dict[str, tuple[str, str]] = {}
    for item in triage(cand_pooled).classified:
        buckets.setdefault(item.id.split("#rep")[0], (item.bucket, item.evidence))

    def sql_by_observation(material: dict) -> dict[str, str]:
        return {f"{qid}#rep{i}": pred
                for i, preds in enumerate(material["predictions"])
                for qid, (_q, _g, pred) in preds.items()}

    questions_by_obs = {
        f"{qid}#rep{i}": qtext
        for i, preds in enumerate(cand["predictions"])
        for qid, (qtext, _g, _p) in preds.items()
    }
    failure_details_by_obs = {
        f"{result.id}#rep{i}": result.detail or ""
        for i, report in enumerate(cand["reports"])
        for result in report.results
    }

    attribution = None
    suspects: dict[str, list[str]] = {}
    credited: dict[str, list[tuple[str, int]]] = {}
    rules = (
        parse_rules(cand["context_text"], source_file=cand.get("context_file") or "")
        if cand["context_text"]
        else []
    )
    if rules:
        attribution = attribute(
            ablation,
            sql_by_observation(base),
            sql_by_observation(cand),
            rules,
            questions=questions_by_obs,
            failure_details=failure_details_by_obs,
        )
        for impact in attribution.impacts:
            for qid, _n in impact.broke:
                suspects.setdefault(qid, []).append(impact.rule.id)
            for qid, n in impact.fixed:
                credited.setdefault(qid, []).append((impact.rule.id, n))

    previews = {}
    for report in cand["reports"]:
        for result in report.results:
            if result.rows_preview and result.id not in previews:
                previews[result.id] = {
                    "verdict": result.verdict,
                    "detail": result.detail,
                    "rows": _mask_rows_preview(result.rows_preview) if include_rows else None,
                }

    questions = []
    for entry in ablation.per_question:
        qid = entry["id"]
        text, gold = "", ""
        for preds in base["predictions"] + cand["predictions"]:
            if qid in preds:
                text, gold, _ = preds[qid]
                break
        bucket, evidence = buckets.get(qid, (None, ""))
        questions.append({
            **entry,
            "question": text,
            "gold_sql": gold,
            "base_sql": [p.get(qid, ("", "", ""))[2] for p in base["predictions"]],
            "ctx_sql": [p.get(qid, ("", "", ""))[2] for p in cand["predictions"]],
            "bucket": bucket,
            "bucket_meaning": BUCKET_MEANINGS.get(bucket, "") if bucket else "",
            "evidence": evidence,
            "suspect_rules": suspects.get(qid, []),
            "credited_rules": [{"rule": r, "runs": n} for r, n in credited.get(qid, [])],
            "scorer_saw": previews.get(qid),
        })
    order = {"broke": 0, "unstable": 1, "fixed": 2, "wrong": 3, "right": 4}
    questions.sort(key=lambda q: (order[q["status"]], q["id"]))

    gate_run, gate_manifest = _newest(
        index, "gate", lambda run, m: bool(m.get("outputs", {}).get("save_report")),
        workspace)
    gate_summary = None
    if gate_run:
        copy = gate_manifest["outputs"]["save_report"][0]["copy"]
        findings = json.loads((workspace / "runs" / gate_run["run_id"] / copy).read_text(encoding="utf-8"))
        tally: dict[str, int] = {}
        for finding in findings:
            for defect in finding["defects"]:
                tally[defect] = tally.get(defect, 0) + 1
        gate_summary = {"run_id": gate_run["run_id"], "n": len(findings),
                        "flagged": sum(1 for f in findings if f["defects"]),
                        "defects": tally,
                        "flagged_ids": {f["gold_id"]: {"defects": f["defects"], "detail": f["detail"]}
                                        for f in findings if f["defects"]}}
    flagged_ids = (gate_summary or {}).get("flagged_ids", {})
    for entry in questions:
        finding = flagged_ids.get(entry["id"])
        entry["key_flagged"] = bool(finding)
        entry["key_detail"] = finding["detail"] if finding else ""

    # the leak run that read what this arm saw, by input hash: the rules file,
    # or the per-question file when a retriever chose the context
    round_info = _round_context_info(workspace, index, arms[candidate])
    if cand["retrieval"]:
        leak_flag, leak_sha = "context_per_question", cand["retrieval"]["input_sha256"]
    else:
        leak_flag, leak_sha = "context", arms[candidate]["context_sha256"]
    leak_run, _ = _newest(
        index, "leak",
        lambda run, m: (m.get("inputs", {}).get(leak_flag) or {}).get("sha256") == leak_sha,
        workspace) if leak_sha else (None, None)
    leak = {"status": "not checked", "run_id": None}
    if leak_run:
        leak = {"status": "clean" if leak_run["exit_code"] == 0 else "LEAKED",
                "run_id": leak_run["run_id"]}
    elif round_info is not None:
        leak_gate = next(
            (g for g in (round_info.get("gates") or []) if g.get("name") == "leak"),
            None,
        )
        if leak_gate is not None:
            leak = {
                "status": "clean" if leak_gate.get("passed") else "LEAKED",
                "run_id": round_info.get("run_id"),
                "source": "round",
                "detail": leak_gate.get("detail") or "",
            }
        else:
            leak = {
                "status": "not checked",
                "run_id": round_info.get("run_id"),
                "source": "round",
            }

    n_holdout = 0
    split_run, split_manifest = _newest(index, "split", workspace=workspace)
    if split_run:
        record = split_manifest.get("outputs", {}).get("out_holdout")
        if record and record[0].get("copy"):
            n_holdout = len((workspace / "runs" / split_run["run_id"]
                             / record[0]["copy"]).read_text(encoding="utf-8").split())
    # who accepted the golds: the newest finished review, and the arms' models
    # so the sentence can say when reviewer and agent are one family. Under
    # --backend command the model option names nothing (see `who` in render).
    review_run = answer_key_review(index["runs"])
    answer_key = None
    if review_run:
        agent_models = [
            arm["model"]
            for arm in (arms[baseline], arms[candidate])
            if arm.get("backend") != "command"
            and arm.get("model")
            and not (arm.get("model") == "LATEST_GA_MODEL" and arm.get("backend") != "ca_api")
        ]
        answer_key = {"run_id": review_run["run_id"], **review_run["summary"],
                      "caveat": answer_key_caveat(review_run["summary"], agent_models)}
    rule_lines = []
    rule_by_line = {r.line_no: r for r in rules}
    source_marker_re = re.compile(
        r"^<!--\s*([^\s<>]+\.(?:md|txt|ya?ml|json))\s*-->$",
        re.IGNORECASE,
    )
    current_source_file = cand.get("context_file") or ""
    current_file_line = 0
    for number, line in enumerate((cand["context_text"] or "").splitlines(), start=1):
        marker = source_marker_re.match(line.strip())
        if marker:
            current_source_file = marker.group(1).strip()
            current_file_line = 0
            continue
        current_file_line += 1
        if line.startswith("- "):
            matched_rule = rule_by_line.get(number)
            rule_lines.append({
                "line_no": number,
                "source_file": (
                    matched_rule.source_file
                    if (matched_rule and matched_rule.source_file)
                    else current_source_file
                ),
                "source_line": (
                    matched_rule.source_line
                    if (matched_rule and matched_rule.source_line)
                    else (current_file_line if current_source_file else number)
                ),
                "text": line,
                "parsed": matched_rule is not None,
                "id": matched_rule.id if matched_rule is not None else None,
            })
    runs_by_id = {r["run_id"]: r for r in index["runs"]}
    forensics = {
        "baseline": _arm_forensics(workspace, runs_by_id, arms[baseline], base["score_runs"]),
        "candidate": _arm_forensics(workspace, runs_by_id, arms[candidate], cand["score_runs"]),
        "rule_diff": _rule_diff(base["context_text"], cand["context_text"],
                                arms[baseline]["label"], arms[candidate]["label"]),
    }

    attestation_info = None
    att_file = pathlib.Path(attestation_path) if attestation_path else (workspace / "attestation.json")
    if att_file.is_file():
        try:
            att_raw = json.loads(att_file.read_text(encoding="utf-8"))
            if not isinstance(att_raw, dict):
                raise ValueError("attestation must be a JSON object")
            resolved_key = sign_key if sign_key is not None else (os.environ.get("CONTEXTLIFT_SIGN_KEY") or None)
            if resolved_key == "":
                resolved_key = None
            att_ok, att_errors = verify_attestation(att_raw, sign_key=resolved_key)
            sig = att_raw.get("signature")
            signed_no_key = bool(
                isinstance(sig, dict)
                and resolved_key is None
                and att_errors
                and all("no --sign-key" in e for e in att_errors)
            )
            policy_blk = att_raw.get("policy")
            policy_passed = (
                policy_blk.get("passed")
                if isinstance(policy_blk, dict) and policy_blk.get("enforced")
                else None
            )
            policy_violations = (
                [str(v) for v in (policy_blk.get("violations") or [])]
                if isinstance(policy_blk, dict) and policy_blk.get("enforced")
                else []
            )
            # Bind attestation to the candidate arm's spec/context hash instead of
            # trusting arm_matches=True blindly.
            att_spec_sha = str((att_raw.get("hashes") or {}).get("spec_sha256") or "").strip()
            att_treat_arm = str((att_raw.get("arms") or {}).get("treatment_arm_id") or "").strip()
            local_spec_shas: list[str] = []
            cand_ctx_sha = str(arms[candidate].get("context_sha256") or "").strip()
            if cand_ctx_sha:
                local_spec_shas.append(cand_ctx_sha)
            round_spec_path = (round_info or {}).get("spec_path")
            if isinstance(round_spec_path, str) and round_spec_path:
                try:
                    live_sha = sha256_path(round_spec_path)
                    if live_sha:
                        local_spec_shas.append(live_sha)
                except (OSError, ValueError):
                    pass
            if att_spec_sha and local_spec_shas:
                arm_matches = any(
                    hmac.compare_digest(att_spec_sha, local_sha) for local_sha in local_spec_shas
                )
            elif att_treat_arm:
                arm_matches = hmac.compare_digest(att_treat_arm, str(candidate))
            else:
                arm_matches = False
            cert_ok, cert_reason = certification_status(
                att_raw,
                arm_matches=arm_matches,
                integrity_ok=bool(att_ok),
                require_signature=True,
            )
            attestation_info = {
                "present": True,
                "ok": bool(att_ok),
                "arm_matches": bool(arm_matches),
                "bundle_sha256": str(att_raw.get("content_sha256") or "")[:12],
                "signed": bool(isinstance(sig, dict)),
                "signed_no_key": signed_no_key,
                "certified": bool(cert_ok),
                "certification_reason": cert_reason,
                "policy_passed": policy_passed,
                "policy_violations": policy_violations,
                "errors": list(att_errors),
            }
        except (OSError, ValueError, TypeError):
            attestation_info = {
                "present": True,
                "ok": False,
                "arm_matches": False,
                "bundle_sha256": "",
                "signed": False,
                "signed_no_key": False,
                "certified": False,
                "certification_reason": "attestation.json could not be parsed",
                "policy_passed": None,
                "policy_violations": [],
                "errors": ["attestation.json could not be parsed"],
            }

    # Drive Band 1 and verdict.json from round_info's authoritative verdict
    # whenever a recorded round exists (covering INVALID, OVERFIT, REAL LOSS,
    # UNDERPOWERED, NO CHANGE, NOT PROVEN, REAL GAIN).
    round_failed_gates = [
        g for g in ((round_info or {}).get("gates") or [])
        if isinstance(g, dict) and g.get("passed") is False
    ]
    round_verdict: str | None = None
    if round_info is not None:
        raw_rv = str(round_info.get("verdict") or "").strip().upper()
        if raw_rv == "INVALID" or round_failed_gates:
            round_verdict = "INVALID"
        elif raw_rv in ("OVERFIT", "REAL LOSS", "UNDERPOWERED", "NO CHANGE", "NOT PROVEN", "REAL GAIN"):
            round_verdict = raw_rv
    if round_verdict is not None:
        word = round_verdict

    slide = _slide_keys(workspace, index, ablation, pool(base["reports"]), cand_pooled, gate_summary)
    if round_verdict in ("INVALID", "OVERFIT") and isinstance(slide.get("holdout_readings"), list):
        for hr in slide["holdout_readings"]:
            if isinstance(hr, dict):
                hr["word"] = round_verdict

    return {
        "contextlift_version": __version__,
        "workspace": index["workspace"],
        "generated_at": index["generated_at"],
        "identity": identity,
        "attestation": attestation_info,
        "n_holdout": n_holdout,
        "answer_key": answer_key,
        "context_file": cand.get("context_file") or "",
        "rule_lines": rule_lines,
        "retrieval": cand["retrieval"],
        "p_text": {"defended": fmt_p(p_defended), "pooled": fmt_p(ablation.mcnemar.p_value),
                   "clustered": fmt_p(ablation.clustered.p_value) if ablation.clustered else None,
                   # derived from the printed p, so "63 in 100" can never sit
                   # next to "p = 0.62" (seen in the terminal vs verdict.html)
                   "luck_pct": round(float(fmt_p(p_defended)) * 100),
                   # the integer alone said "0 in 100" for every p below 0.005,
                   # which is an impossibility printed on the strongest results
                   "luck_text": _luck_text(float(fmt_p(p_defended)))},
        "baseline": {**arms[baseline], "score_runs": base["score_runs"],
                     "on_holdout": base["on_holdout"]},
        "candidate": {**arms[candidate], "score_runs": cand["score_runs"],
                      "on_holdout": cand["on_holdout"]},
        "verdict": {"word": word, "p_defended": p_defended,
                    "ungated": None if round_info is not None else UNGATED_WORD},
        "round_gates": round_info,
        # every rate also as the text to print. verdict.html carries no
        # arithmetic of its own, so it must not multiply and round one:
        # Python rounds half-to-even and JavaScript half-up, and 13/16
        # printed 81.3% in the browser against 81.2% from the CLI
        "ablation": {**dataclasses.asdict(ablation),
                     "text": {
                         "without_context": f"{ablation.without_context.point:.1%}",
                         "with_context": f"{ablation.with_context.point:.1%}",
                         "without_low": f"{ablation.without_context.low:.1%}",
                         "without_high": f"{ablation.without_context.high:.1%}",
                         "with_low": f"{ablation.with_context.low:.1%}",
                         "with_high": f"{ablation.with_context.high:.1%}",
                         "lift": f"{ablation.lift:+.1%}".replace("%", " pts"),
                     }},
        "questions": questions,
        "rules": [dataclasses.asdict(r) for r in rules],
        "attribution": dataclasses.asdict(attribution) if attribution else None,
        "gate": gate_summary,
        "leak": leak,
        "holdout_looks": index["holdout_looks"],
        "warnings": index["warnings"],
        # strict exact columns against tolerating extra ones, per setup, so
        # a harmless display column cannot pass for a logic regression
        "strict_tolerate": _strict_tolerate(base["reports"], cand["reports"]),
        "cost_per_correct": _cost_per_correct(arms[baseline], arms[candidate], ablation),
        "forensics": forensics,
        **slide,
    }


# --- HTML -----------------------------------------------------------------
# Vocabulary for readers, chosen after two first-time users read the old
# file: "working questions" (curate), "reserved questions, sealed"
# (holdout), "answer-key check" (gate), "without context / with <file>"
# (arms). The technical word stays in the statistician fold.

BUNDLE_HTML_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'; object-src 'none';"
)

_PAGE = string.Template("""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content=""" + '"' + BUNDLE_HTML_CSP + '"' + """>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$headline</title>
<style>
  body{max-width:960px;margin:32px auto;padding:0 20px;background:#FAFAF8;color:#1A1A18;
       font:14.5px/1.55 -apple-system,"Segoe UI",Helvetica,Arial,sans-serif}
  h1{font-size:24px;margin:0 0 10px;letter-spacing:-.01em} h2{font-size:18px;margin:34px 0 10px}
  h3{font-size:15px;margin:22px 0 8px}
  .eyebrow{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:#5F5F5A;margin-bottom:6px}
  .lead{font-size:15.5px;max-width:720px}
  .mono,td.mono,code,pre{font-family:ui-monospace,Menlo,Consolas,monospace;font-variant-numeric:tabular-nums;font-size:12.5px}
  code{background:#F3F3F0;border-radius:4px;padding:0 3px}
  .dim{color:#5F5F5A} .grey{color:#5F5F5A} .green{color:#147A45} .red{color:#B93327} .amber{color:#78350F}
  .band{margin:30px 0 8px;padding-top:10px;border-top:2px solid #1A1A18}
  .band-label{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#5F5F5A;font-weight:700;margin:0 0 2px}
  .band-intro{color:#5F5F5A;margin:0 0 10px;max-width:760px}
  .verdict{border:1px solid #E6E6E2;border-left:4px solid #9A6A12;border-radius:6px;padding:16px 20px;margin:16px 0;background:#fff}
  .verdict.v-green{border-left-color:#147A45} .verdict.v-red{border-left-color:#B93327}
  .verdict.v-amber{border-left-color:#9A6A12} .verdict.v-grey{border-left-color:#B5B5B0}
  .word{font-size:30px;font-weight:700;margin-bottom:6px}
  .plain{font-size:15.5px;margin-bottom:6px}
  .figs{display:flex;gap:14px;flex-wrap:wrap;margin:14px 0 6px}
  .fig{flex:1;min-width:200px;border:1px solid #E6E6E2;border-radius:6px;padding:10px 12px;background:#fff}
  .fig .n{font-size:24px;font-weight:600;font-variant-numeric:tabular-nums}
  .cards{display:flex;gap:14px;flex-wrap:wrap;margin:12px 0}
  .card{flex:1;min-width:220px;border:1px solid #E6E6E2;border-left:4px solid #B5B5B0;border-radius:6px;padding:12px 14px;background:#fff}
  .card.v-green{border-left-color:#147A45} .card.v-red{border-left-color:#B93327}
  .card.v-amber{border-left-color:#9A6A12} .card.v-grey{border-left-color:#B5B5B0}
  .card .k{font-size:12px;letter-spacing:.05em;text-transform:uppercase;color:#5F5F5A}
  .card .v{font-size:21px;font-weight:700;margin:2px 0 4px}
  .caveats{border:1px solid #E6E6E2;border-left:4px solid #9A6A12;border-radius:6px;padding:12px 18px;margin:12px 0;background:#fff}
  .caveats li{margin:4px 0}
  .scroll{overflow-x:auto;max-width:100%}
  table{border-collapse:collapse;width:100%;font-size:13px;background:#fff;border:1px solid #E6E6E2;border-radius:6px}
  th,td{text-align:left;padding:7px 9px;border-bottom:1px solid #E6E6E2;vertical-align:top;overflow-wrap:anywhere}
  th{font-weight:600;color:#5F5F5A;font-size:12px}
  details{margin:6px 0 8px} summary{cursor:pointer;color:#2B63C7}
  summary h2{display:inline;font-size:17px;margin:0;color:#1A1A18}
  details.forensic{border:1px solid #E6E6E2;border-radius:6px;padding:10px 14px;margin:12px 0;background:#fff}
  pre{white-space:pre-wrap;overflow-wrap:anywhere;overflow-x:auto;max-width:100%;margin:6px 0;
     background:#F3F3F0;padding:8px;border:1px solid #E6E6E2;border-radius:6px}
  pre.diff .add{color:#147A45} pre.diff .del{color:#B93327}
  ul.changes{list-style:none;padding-left:0} ul.changes li{margin:0 0 10px}
  .pill{display:inline-block;border-radius:999px;padding:1px 8px;font-size:11.5px;font-weight:600}
  .pill.broke{background:#FBEDEB;color:#B93327} .pill.fixed{background:#EAF6EF;color:#147A45}
  .pill.unstable{background:#FBF3E4;color:#78350F} .pill.wrong,.pill.right{background:#F3F3F0;color:#5F5F5A}
  .pill.key{background:#FBF3E4;color:#78350F;font-weight:500}
  footer{margin-top:40px;font-size:12.5px;color:#5F5F5A;max-width:760px}
</style></head><body>
<div class="eyebrow">$eyebrow</div>
<h1>$headline</h1>

<!-- band 1: executive summary -->
<section class="band" id="summary" aria-label="Summary">
<div class="band-label">Summary</div>
<p class="lead">$lead</p>
$summary_band
</section>
<!-- /band 1 -->

<!-- band 2: steward view -->
<section class="band" id="steward" aria-label="Steward view">
<div class="band-label">Steward view</div>
<p class="band-intro">For the person who owns the business definitions: what to check before repeating
the number, which questions moved and why, and whether each rule earns its place.</p>
$steward_band
</section>
<!-- /band 2 -->

<!-- band 3: engineer forensics -->
<section class="band" id="forensics" aria-label="Engineer forensics">
<div class="band-label">Engineer forensics</div>
<p class="band-intro">Everything needed to reproduce or dispute the result. Each section opens on click.</p>
$forensics_band
</section>
<!-- /band 3 -->

<footer>
  <div><b>How to read this.</b> "Real gain" and "real loss" mean the difference would happen by luck less than 5 times
    in 100. "Not proven" means the set is too small to say; more questions would decide it, not more runs.
    Fixed and broke count questions whose answer changed the same way in most runs; unstable means it flipped
    between runs.</div>
  <div style="margin-top:8px"><b>For reproducing this.</b> $who &middot; built $generated_at with contextlift $version
    &middot; baseline runs $base_runs &middot; candidate runs $cand_runs &middot; setup ids $base_arm / $cand_arm
    &middot; database fingerprint $db_sha</div>
  <div style="margin-top:8px;opacity:0.75"><a href="https://github.com/moutasemalakkad/context-lift" rel="noopener noreferrer" style="color:inherit;text-decoration:none">Generated by contextlift</a></div>
</footer>
</body></html>
""")


def _e(text) -> str:
    return html.escape("" if text is None else str(text))


_TICKED = re.compile(r"`([^`\n]+)`")
_RANGE_DASH = re.compile(r"(\d)\s*[\u2013\u2014]\s*(\d)")
_PAUSE_DASH = re.compile(r"\s*[\u2013\u2014]\s*")


def _undash(text: str) -> str:
    """The page's house style has no em or en dashes. A library sentence
    that uses one as a pause reads the same with a colon, and a numeric
    range reads as "5 to 10"."""
    return _PAUSE_DASH.sub(": ", _RANGE_DASH.sub(r"\1 to \2", text))


def _prose(text) -> str:
    """Escape a sentence written for a terminal, then turn its `code` spans
    into <code>. Sentences from the library quote commands in backticks, and
    a page printed them as literal backticks. A stray unpaired backtick
    becomes a plain quote rather than a character a reader has to decode."""
    escaped = _TICKED.sub(lambda m: f"<code>{m.group(1)}</code>",
                          _e(_undash("" if text is None else str(text))))
    return escaped.replace("`", "'")


def _times(n: int) -> str:
    """How many times a question was asked, in words: "once", "twice", "3 times"."""
    return {1: "once", 2: "twice"}.get(n, f"{n} times")


def _reps_phrase(n: int) -> str:
    """The repetition count with its unit agreeing: "1 repetition", "3 repetitions"."""
    return f"{n} repetition{'' if n == 1 else 's'}"


def _looks_text(looks: int) -> str:
    """What happened to the reserved questions, without the contradiction of
    calling them sealed and scored in one breath."""
    if looks == 0:
        return "still sealed: not read yet"
    if looks == 1:
        return "read once"
    return f"read {_times(looks)}"


_ARM_WORD = re.compile(r"\b(arm)(s?)\b", re.I)


def _reader_words(text: str) -> str:
    """The reader's vocabulary for the top of the page: an "arm" is a setup.
    Sentences shared with the terminal keep their own words in the forensics
    band, where they appear verbatim."""
    return _ARM_WORD.sub(lambda m: "setup" + m.group(2), text or "")


def _scroll(inner: str) -> str:
    """A wide table or block inside a container that scrolls sideways
    instead of pushing the page past the screen."""
    return f"<div class='scroll'>{inner}</div>"


def _glyphs(flags: list[bool]) -> str:
    return "".join("&#10003;" if f else "&#10007;" for f in flags)


def _sql_block(label: str, sqls: list[str]) -> str:
    parts = []
    for i, sql in enumerate(sqls):
        parts.append(f"<div class='dim'>{_e(label)}, run {i + 1}</div><pre>{_e(sql)}</pre>")
    return "".join(parts)


def _preview_table(preview: dict | None) -> str:
    if not preview:
        return ""
    if preview["rows"] is None:
        return (f"<div class='dim'>what the scorer saw: {_e(preview['verdict'])} &middot; "
                f"{_prose(preview['detail'])}</div>"
                "<div class='dim'>row previews left out (bundle --no-rows)</div>")
    def table(rows: list[dict], total: int) -> str:
        if not rows:
            return "<div class='dim'>no rows</div>"
        cols = list(rows[0])
        head = "".join(f"<th>{_e(c)}</th>" for c in cols)
        body = "".join("<tr>" + "".join(f"<td class='mono'>{_e(r.get(c))}</td>"
                                        for c in cols) + "</tr>" for r in rows)
        more = f"<div class='dim'>{total} rows in total</div>" if total > len(rows) else ""
        return _scroll(f"<table><tr>{head}</tr>{body}</table>") + more
    return (f"<div class='dim'>what the scorer saw: {_e(preview['verdict'])} &middot; "
            f"{_prose(preview['detail'])}</div>"
            f"<div style='display:flex;gap:16px;flex-wrap:wrap'><div style='min-width:0;flex:1'>"
            f"<b>correct rows</b>"
            f"{table(preview['rows']['gold'], preview['rows']['gold_total'])}</div>"
            f"<div style='min-width:0;flex:1'><b>the model's rows</b>"
            f"{table(preview['rows']['pred'], preview['rows']['pred_total'])}</div></div>")


OUTCOME = {"broke": "Broke", "fixed": "Fixed", "unstable": "Unstable",
           "wrong": "Wrong both ways", "right": "Right both ways"}


def _row(q: dict) -> str:
    key = (" <span class='pill key'>answer key flagged</span>" if q.get("key_flagged") else "")
    why = _prose(q["bucket_meaning"]) if q["bucket"] else ""
    if q.get("key_flagged"):
        why = (f"<span class='amber'>the answer key itself is wrong: {_prose(q['key_detail'])}. "
               f"Both setups are graded against it, so this row says nothing.</span>")
    n_runs = len(q["ctx"]) or 1
    if q["suspect_rules"]:
        rule = "blamed: " + ", ".join(_e(s) for s in q["suspect_rules"])
    elif q.get("credited_rules"):
        rule = "credited: " + ", ".join(
            f"{_e(c['rule'])} in {c['runs']} of {n_runs} runs" for c in q["credited_rules"])
    elif q["status"] in ("broke", "fixed"):
        rule = "<span class='dim'>no rule is blamed or credited</span>"
    else:
        rule = ""
    detail = (
        f"<details><summary>the correct SQL and every attempt</summary>"
        f"<div class='dim'>correct SQL (the answer key)</div><pre>{_e(q['gold_sql'])}</pre>"
        f"{_sql_block('without context', q['base_sql'])}{_sql_block('with context', q['ctx_sql'])}"
        f"{_preview_table(q['scorer_saw'])}"
        + ("<div class='dim'>a blamed rule is a lead, not a verdict; confirm by running "
           "the same context minus that line</div>" if q["suspect_rules"] else "")
        + "</details>"
    )
    return (f"<tr><td><span class='pill {q['status']}'>{OUTCOME[q['status']]}</span></td>"
            f"<td class='mono'>{_e(q['id'])}</td><td>{_e(q['question'])}{key}{detail}</td>"
            f"<td class='mono'>{_glyphs(q['base'])}</td><td class='mono'>{_glyphs(q['ctx'])}</td>"
            f"<td>{why}</td><td class='mono'>{rule}</td></tr>")


def _retrieval_html(retrieval: dict) -> str:
    """The rules section of an arm whose context a retriever chose: there is
    no file of lines to credit or blame, so say what was served instead."""
    return (f"<div class='dim'>No rules file: a retriever chose the context per question, "
            f"from <code>{_e(retrieval['path'])}</code>. "
            f"<b>{retrieval['served']} of {retrieval['n_questions']}</b> questions were served "
            f"retrieved text; <b>{retrieval['nothing']}</b> retrieved nothing and were answered "
            "from the schema alone. No line can be credited or blamed; the unit of change is "
            "the retriever and its documents.</div>")


def _rule_fallback_file(verdict: dict) -> str:
    """Best-known filename for the candidate's rules file, or empty string."""
    ctx_file = str(verdict.get("context_file") or "").strip()
    if ctx_file:
        return ctx_file
    label = str((verdict.get("candidate") or {}).get("label") or "").strip()
    if label:
        first = label.split(" + ", 1)[0].split(" (", 1)[0].strip()
        if first.endswith((".md", ".txt", ".yaml", ".yml", ".json")):
            return pathlib.Path(first).name
    return ""


def _rule_source_files(verdict: dict) -> list[str]:
    """Distinct rule source filenames referenced in `rule_lines` or candidate metadata."""
    seen: list[str] = []
    for line in verdict.get("rule_lines") or []:
        fname = str(line.get("source_file") or line.get("file") or "").strip()
        if fname and fname not in seen:
            seen.append(fname)
    if not seen:
        fallback = _rule_fallback_file(verdict)
        if fallback:
            seen.append(fallback)
    return seen


def _rules_html(verdict: dict) -> str:
    lines = verdict.get("rule_lines") or []
    if not lines and verdict.get("retrieval"):
        return _retrieval_html(verdict["retrieval"])
    if not lines:
        return ("<div class='dim'>the context has no rule lines "
                "(a rule line starts with: - \"phrase\" -&gt; TABLE.COLUMN)</div>")
    attribution = verdict["attribution"] or {}
    impacts = {i["rule"]["id"]: i for i in attribution.get("impacts", [])}
    fallback_file = _rule_fallback_file(verdict)
    source_files = _rule_source_files(verdict)
    rows = []
    for line in lines:
        impact = impacts.get(line.get("id"), {"broke": [], "fixed": []})
        broke = ", ".join(f"{_e(q)} in {n} run{'s' if n != 1 else ''}" for q, n in impact["broke"])
        fixed = ", ".join(f"{_e(q)} in {n} run{'s' if n != 1 else ''}" for q, n in impact["fixed"])
        note = ""
        if broke:
            note = f"<span class='red'>broke {broke}</span>"
        if fixed:
            note += (" &middot; " if note else "") + f"<span class='green'>fixed {fixed}</span>"
        if not line.get("parsed"):
            note = "<span class='dim'>not in the rule format, so it cannot be credited or blamed</span>"
        fname = str(line.get("source_file") or line.get("file") or fallback_file).strip()
        lno = line.get("source_line") or line.get("line_no")
        if fname and lno:
            loc = f"{fname}:{lno}"
        elif fname:
            loc = fname
        elif lno:
            loc = f"line {lno}"
        else:
            loc = ""
        rid = str(line.get("id") or "").strip()
        if rid and loc:
            id_cell = f"{_e(rid)} <span class='dim'>{_e(loc)}</span>"
        elif rid:
            id_cell = _e(rid)
        else:
            id_cell = f"<span class='dim'>{_e(loc)}</span>"
        rows.append(f"<tr><td class='mono'>{id_cell}</td>"
                    f"<td class='mono'>{_e(line.get('text') or '')}</td>"
                    f"<td>{note or '<span class=dim>no traced effect</span>'}</td></tr>")
    unattributed = ""
    if attribution.get("unattributed_broke") or attribution.get("unattributed_fixed"):
        broke = ", ".join(f"{_e(q)} in {n}" for q, n in attribution.get("unattributed_broke", []))
        fixed = ", ".join(f"{_e(q)} in {n}" for q, n in attribution.get("unattributed_fixed", []))
        unattributed = ("<div class='dim' style='margin-top:6px'>changes no line explains "
                        "(the SQL changed without using any rule's table or column): "
                        + (f"broke {broke}" if broke else "")
                        + (" &middot; " if broke and fixed else "")
                        + (f"fixed {fixed}" if fixed else "") + "</div>")
    files_note = (
        " Source: " + ", ".join(f"<code>{_e(f)}</code>" for f in source_files) + "."
        if source_files
        else ""
    )
    return ("<div class='dim' style='margin-bottom:8px'>Each line maps a business phrase to a table and column. "
            "A line is credited when the model's SQL for a changed question uses that column "
            f"(rules can overlap multiple questions).{files_note}</div>"
            + _scroll("<table><tr><th>id / location</th><th>rule</th><th>what it changed (question, runs)</th></tr>"
                      + "".join(rows) + "</table>") + unattributed)


def _holdout_html(verdict: dict) -> str:
    """The reserved questions: sealed, read once (the number to report), or
    read more than once (a curate set now, in red)."""
    looks = verdict["holdout_looks"]
    n = verdict["n_holdout"]
    if looks == 0 and not n:
        return ("<div class='dim'>No questions were reserved in this workspace, so there is "
                "no honest test yet. <code>contextlift split</code> sets a share aside before "
                "any context is written from the rest.</div>")
    if looks == 0:
        return (f"<div class='dim'>Sealed: the <b>{n} reserved questions</b> have not been read. "
                "The reading is both versions answered over <code>holdout.csv</code> once, "
                "scored, and compared with one <code>ablate</code>, at the end.</div>")
    if looks == 1:
        label = ("<span class='green'><b>the reserved questions, read once: this is the number "
                 "to report</b></span>")
    else:
        times = "twice" if looks == 2 else f"{looks} times"
        label = f"<span class='red'><b>read {times}: a curate set now</b></span>"
    parts = [f"<div>{label}</div>"]
    readings = verdict.get("holdout_readings") or []
    if not readings:
        parts.append("<div class='dim'>Read by scoring an arm generated over the reserved rows; "
                     "the number is that arm's score report.</div>")
    pill = {"REAL GAIN": "fixed", "REAL LOSS": "broke", "NOT PROVEN": "unstable", "NO CHANGE": "right"}
    for reading in readings:
        if reading.get("word"):
            parts.append(
                f"<div style='margin-top:8px'><span class='pill {pill.get(reading['word'], 'right')}'>"
                f"{_e(reading['word'])}</span> without {_e(reading['without_text'])} &rarr; with "
                f"{_e(reading['with_text'])}, difference <b>{_e(reading['lift_text'])}</b> "
                f"{_e(reading['lift_interval_text'])}; fixed {reading['fixed']}, broke "
                f"{reading['broke']} of {reading['n_questions']} reserved questions, each asked "
                f"{_times(reading['n_reps'])}; p = {_e(reading['p_text'])} "
                f"<span class='dim'>({_e(reading['run_id'])})</span></div>")
            if reading.get("broke"):
                unique_broke = list(dict.fromkeys(
                    q.split("#rep")[0] for q in (reading.get("broke_ids") or [])
                ))
                shapes = reading.get("broke_shapes") or {}
                shape_bits = ", ".join(f"{cnt} {lbl}" for lbl, cnt in shapes.items())
                id_bits = ", ".join(_e(q) for q in unique_broke[:8])
                if len(unique_broke) > 8:
                    id_bits += f" and {len(unique_broke) - 8} more"
                detail_parts = []
                if shape_bits:
                    detail_parts.append(_e(shape_bits))
                if id_bits:
                    detail_parts.append(f"IDs: <span class='mono'>{id_bits}</span>")
                detail_str = "; ".join(detail_parts)
                if detail_str:
                    parts.append(
                        f"<div class='dim'>Reserved regressions ({reading['broke']}): "
                        f"{detail_str} (question text and SQL remain sealed).</div>"
                    )
            if reading.get("word") not in ("INVALID", "OVERFIT"):
                for sentence in reading.get("sentences") or []:
                    parts.append(f"<div class='dim'>{_prose(sentence)}</div>")
        elif reading.get("rounds"):
            rounds = ", ".join(f"{_e(r['label'])} {_e(r['rate_text'])}" for r in reading["rounds"])
            parts.append(f"<div style='margin-top:8px'>climb over the reserved ids: {rounds} "
                         f"<span class='dim'>({_e(reading['run_id'])})</span></div>")
        else:
            parts.append(f"<div class='dim'>{_e(reading['command'])} run {_e(reading['run_id'])} "
                         "read the reserved ids (no report saved)</div>")
    return "".join(parts)


def _shapes_html(shapes: dict) -> str:
    if not shapes["buckets"]:
        return "<div class='dim'>no failures in either setup</div>"
    rows = "".join(
        f"<tr><td class='mono'>{_e(b['bucket'])}</td><td>{_prose(b['meaning'])}</td>"
        f"<td class='mono'>{b['without']}</td><td class='mono'>{b['with']}</td></tr>"
        for b in shapes["buckets"])
    failed = shapes["n_failed"]
    return (f"<div class='dim' style='margin-bottom:8px'>Questions failing in at least one run: "
            f"{failed['without']} without context, {failed['with']} with. A question counts once, "
            "in the bucket of its first failing run.</div>"
            + _scroll("<table><tr><th>shape</th><th>meaning</th><th>without</th><th>with</th></tr>"
                      + rows + "</table>"))


def _rounds_html(rounds: list[dict]) -> str:
    if not rounds:
        return "<div class='dim'>no scored version with context yet</div>"
    rows = []
    for r in rounds:
        note = (f"<div class='dim'>note: {_prose(r['note'])}</div>" if r.get("note") else "")
        if r["error"]:
            rows.append(f"<tr><td class='mono'>{r['n']}</td><td>{_e(r['label'])}{note}</td>"
                        f"<td colspan='6' class='dim'>not comparable: {_prose(r['error'])}</td></tr>")
            continue
        word_class = {"REAL GAIN": "green", "REAL LOSS": "red", "NOT PROVEN": "amber"}.get(r["word"], "dim")
        rows.append(
            f"<tr><td class='mono'>{r['n']}</td><td>{_e(r['label'])}{note}</td>"
            f"<td class='dim'>{_e(r.get('context') or '')}</td><td class='mono'>{r['runs']}</td>"
            f"<td class='mono'>{_e(r['with_text'])}</td>"
            f"<td class='mono'>{_e(r['lift_text'])} {_e(r['lift_interval_text'])}</td>"
            f"<td class='mono'><span class='green'>fixed {r['fixed']}</span> / "
            f"<span class='red'>broke {r['broke']}</span></td>"
            f"<td class='mono'>{_e(r['p_text'])} <span class='{word_class}'>{_e(r['word'])}</span></td></tr>")
    return ("<div class='dim' style='margin-bottom:8px'>Every version with context against the same "
            "baseline, in the order the versions appeared. \"What it used\" is that round's own "
            "context, not the last one's, and the note under a version is the one line its author "
            "gave with <code>context-write --note</code>. Fixed and broke count questions, by "
            "majority over the runs.</div>"
            + _scroll("<table><tr><th>round</th><th>version</th><th>what it used</th><th>runs</th>"
                      "<th>rate</th><th>lift [95%]</th>"
                      "<th>questions</th><th>p, verdict</th></tr>" + "".join(rows) + "</table>"))


def _routing_html(routing: list[dict]) -> str:
    rows = "".join(
        f"<tr><td>{_e(g['label'])}{' <span class=dim>(' + _e(g['role']) + ')</span>' if g.get('role') else ''}</td>"
        f"<td class='mono'>{len(g['runs'])}</td><td class='mono'>{_e(g['rate_text'])}</td>"
        f"<td class='mono'>{g['k']} of {g['n']}</td>"
        f"<td class='dim'>{_e(g['low_text'])} to {_e(g['high_text'])}</td></tr>"
        for g in routing)
    return ("<div class='dim' style='margin-bottom:8px'>Did the right table get picked, before any "
            "SQL was written: table accuracy from the score-routing reports, one row per version, "
            "repetitions added together.</div>"
            + _scroll("<table><tr><th>version</th><th>runs</th><th>table accuracy</th><th>right</th>"
                      "<th>plausible range</th></tr>" + rows + "</table>"))


def _funnel_html(funnel: dict) -> str:
    lines = []
    mined = funnel.get("mined")
    if mined:
        source = f" from <code>{_e(mined['source'])}</code>" if mined.get("source") else ""
        lines.append(f"<li>mined <b>{mined['candidates']}</b> candidate shapes{source}, "
                     f"{mined['clean']} gate-clean</li>")
    reviewed = funnel.get("reviewed")
    if reviewed:
        rejected = ", ".join(f"{_e(reason)} {n}" for reason, n in reviewed["rejected"].items()) or "none"
        lines.append(f"<li>review kept <b>{reviewed['kept']}</b> of {reviewed['total']}; "
                     f"rejected: {rejected}</li>")
    gate = funnel.get("gate")
    if gate:
        lines.append(f"<li>answer-key check: <b>{gate['n']}</b> golds, {gate['flagged']} flagged</li>")
    split = funnel.get("split")
    if split:
        lines.append(f"<li>split: <b>{split['curate']}</b> working, <b>{split['holdout']}</b> reserved</li>")
    if not lines:
        return "<div class='dim'>no mine, review, gate or split run in this workspace</div>"
    return "<ul>" + "".join(lines) + "</ul>"


def _spend_html(spend: dict) -> str:
    return (f"<div><b>{_e(spend['text'])}</b> over {spend['runs_with_spend']} run(s) that recorded "
            f"a cost: model calls ${spend['model_usd']:.4f}, warehouse scans ${spend['warehouse_usd']:.4f}. "
            "<span class='dim'>Summed from each run's telemetry; an agent run through --backend "
            "command carries its own cost.</span></div>")


def _db_fingerprint(db: dict) -> str:
    """The footer's database identity: the file hash, or the dataset of a
    `bq://` spec, which has no file to hash."""
    if db.get("sha256"):
        return db["sha256"][:12]
    if db.get("kind") == "bigquery" and db.get("path"):
        try:
            dataset = parse_db_spec(db["path"]).dataset
        except ValueError:
            dataset = None
        return f"{dataset or db['path']} (BigQuery dataset)"
    return ""


# --- band 1: the executive summary ------------------------------------------
# No statistics vocabulary here and no "arm": the word, what it means in a
# sentence, whether anything broke, what a correct answer costs, and whether
# the number is the one to report. The test behind the word is in band 3.

PLAIN_WORD = {
    "REAL GAIN": "The context helped, and the gain is bigger than luck would produce.",
    "REAL LOSS": "The context hurt, and the loss is bigger than luck would produce.",
    "NOT PROVEN": ("The context may help, but this many questions cannot tell a real gain "
                   "from luck."),
    "UNDERPOWERED": ("Too few questions to see a gain of the size that matters, whatever "
                     "happened here. Nothing on this page says the context does not help."),
    "NO CHANGE": ("The context changed no answer, on a set big enough to have seen a "
                  "change."),
    "OVERFIT": ("The context fits the questions it was written from and does not carry to "
                "new ones."),
    "INVALID": "A check failed, so these numbers are not evidence. Fix it before reading them.",
}


def _plain_word_text(
    word: str,
    lift: float | None = None,
    fixed: int = 0,
    broke: int = 0,
) -> str:
    """Plain-English explanation for a verdict word, never optimistic on negative lifts."""
    if word == "UNDERPOWERED" and lift is not None and lift < 0:
        return (
            f"Moved {lift * 100:+.1f} pts ({fixed} fixed, {broke} broke); too few questions "
            "to prove a statistical loss, do not ship without fixing regressions."
        )
    return PLAIN_WORD.get(word, "")


def _verdict_word_class(word: str, lift: float | None = None, broke: int = 0) -> str:
    """CSS color class for a Band 1 verdict card."""
    if word == "REAL GAIN":
        return "green"
    if word in ("REAL LOSS", "INVALID", "OVERFIT"):
        return "red"
    if word == "NOT PROVEN":
        return "amber"
    if word == "UNDERPOWERED" and (lift is not None and lift < 0):
        return "amber"
    return "grey"


def _latest_holdout_reading(verdict: dict) -> dict | None:
    """Return the newest ablate reading over the reserved (holdout) questions, if any."""
    readings = [
        r for r in (verdict.get("holdout_readings") or [])
        if isinstance(r, dict) and r.get("word") and r.get("without_text") and r.get("with_text")
    ]
    return readings[-1] if readings else None


def _holdout_reading_is_negative(hr: dict) -> bool:
    if hr.get("lift") is not None:
        try:
            return float(hr["lift"]) < 0
        except (TypeError, ValueError):
            pass
    return str(hr.get("lift_text") or "").strip().startswith("-")


def _holdout_badge(verdict: dict, on_holdout: bool) -> tuple[str, str, str]:
    """(class, short label, sentence) for the holdout audit card."""
    looks = verdict["holdout_looks"]
    n = verdict["n_holdout"]
    if on_holdout:
        if verdict["verdict"]["word"] == "INVALID":
            return ("red", "Invalid reading",
                    "A round check failed, so this reading is not publishable evidence.")
        if verdict["verdict"]["word"] == "OVERFIT":
            return ("red", "Overfit: did not hold",
                    "The context gained on working questions, but the gain did not carry to held-out questions.")
        if looks <= 1:
            return ("green", "Reported number",
                    "Measured on the reserved questions, read once. This is the number to report.")
        return ("red", f"Read {_times(looks)}",
                f"Measured on the reserved questions, but they were read {_times(looks)}. A "
                "second look was chosen knowing the first, so this is a training score now.")
    if verdict["verdict"]["word"] == "OVERFIT":
        return ("red", "Overfit: did not hold",
                "The context gained on the working questions, but it did not carry to the reserved holdout set.")
    if not n:
        return ("red", "No reserved questions",
                "Nothing was set aside, so there is no honest test yet. Run "
                "<code>contextlift split</code> before writing more context.")
    hr = _latest_holdout_reading(verdict)
    if looks == 0:
        return ("amber", "Training score",
                f"Measured on the working questions the rules were written from. The {n} "
                "reserved questions are still sealed: not read yet. They are the honest test.")
    if looks == 1:
        if hr:
            hr_word = str(hr.get("word") or "")
            if hr_word in ("INVALID", "REAL LOSS", "OVERFIT"):
                badge_cls = "red"
            elif hr_word == "UNDERPOWERED" and (_holdout_reading_is_negative(hr) or int(hr.get("broke") or 0) > 0):
                badge_cls = "amber"
            elif hr_word == "NOT PROVEN" and _holdout_reading_is_negative(hr):
                badge_cls = "amber"
            else:
                badge_cls = "green"
            if hr_word == "INVALID":
                return ("red", "Reserved: INVALID",
                        f"The {n} reserved questions failed a round check and are not publishable evidence.")
            return (badge_cls, f"Reserved: {hr['lift_text']}",
                    f"The {n} reserved questions were read once: {hr['without_text']} to "
                    f"{hr['with_text']} ({hr['lift_text']}). This is the headline number to report.")
        return ("amber", "Training score",
                f"Measured on the working questions. The {n} reserved questions were read once; "
                "that reading, in the steward view, is the number to report.")
    if hr:
        return ("red", f"Read {_times(looks)}",
                f"The {n} reserved questions ({hr['without_text']} to {hr['with_text']}, "
                f"{hr['lift_text']}) were read {_times(looks)}, so no honest test is left. "
                "Reserve new questions.")
    return ("red", "Training score",
            f"Measured on the working questions, and the {n} reserved questions were read "
            f"{_times(looks)}, so no honest test is left. Reserve new questions.")


def _summary_band_html(verdict: dict, ctx: dict) -> str:
    ab = verdict["ablation"]
    word = ctx["word"]
    sentences = ([f"difference {verdict['lift_interval_text']} at 95%"]
                 if verdict.get("lift_interval_text") and word != "INVALID" else [])
    if word not in ("INVALID", "OVERFIT"):
        sentences += [_reader_words(s) for s in (verdict.get("verdict_sentences") or [])]
    sentence_html = "".join(f"<div class='dim' style='margin-top:6px'>{_prose(s)}</div>"
                            for s in sentences)

    holdout_panel = ""
    if not ctx["on_holdout"]:
        hr = _latest_holdout_reading(verdict)
        if hr:
            hr_word = word if word in ("INVALID", "OVERFIT") else hr["word"]
            hr_lift = hr.get("lift")
            if hr_lift is None and _holdout_reading_is_negative(hr):
                try:
                    hr_lift = float(str(hr.get("lift_text", "")).replace("pts", "").strip()) / 100.0
                except (TypeError, ValueError):
                    hr_lift = -0.01
            hr_fixed = int(hr.get("fixed") or 0)
            hr_broke = int(hr.get("broke") or 0)
            hr_class = _verdict_word_class(hr_word, hr_lift, hr_broke)
            looks = verdict.get("holdout_looks") or 0
            if hr_word == "INVALID":
                hr_status = "Round check failed: not evidence"
                hr_status_class = "red"
            elif looks > 1:
                hr_status = f"Read {_times(looks)}: training score now"
                hr_status_class = "red"
            elif hr_class in ("red", "amber"):
                hr_status = "Read once: review before shipping"
                hr_status_class = hr_class
            else:
                hr_status = "Read once: headline number to report"
                hr_status_class = "green"
            hr_range = (
                f"95% range {_e(hr['lift_interval_text'])}"
                if hr.get("lift_interval_text")
                else ""
            )
            hr_extra_lines = []
            if hr.get("broke"):
                unique_broke = list(dict.fromkeys(
                    q.split("#rep")[0] for q in (hr.get("broke_ids") or [])
                ))
                shapes = hr.get("broke_shapes") or {}
                shape_bits = ", ".join(f"{cnt} {lbl}" for lbl, cnt in shapes.items())
                id_bits = ", ".join(_e(q) for q in unique_broke[:6])
                if len(unique_broke) > 6:
                    id_bits += f" and {len(unique_broke) - 6} more"
                pieces = []
                if shape_bits:
                    pieces.append(_e(shape_bits))
                if id_bits:
                    pieces.append(f"IDs: <span class='mono'>{id_bits}</span>")
                if pieces:
                    hr_extra_lines.append(
                        f"<div class='dim' style='margin-top:4px'>Reserved regressions ({hr['broke']}): "
                        f"{'; '.join(pieces)} (answers remain sealed).</div>"
                    )
            if hr_word == "NOT PROVEN" and hr.get("n_needed"):
                hr_extra_lines.append(
                    f"<div class='dim' style='margin-top:4px'>About <b>{hr['n_needed']} reserved questions</b> "
                    "are needed to confirm a lift of this size (best case).</div>"
                )
            hr_plain = _plain_word_text(hr_word, hr_lift, hr_fixed, hr_broke)
            holdout_panel = (
                f"<div class='verdict v-{hr_class}'>"
                f"<div class='eyebrow'>Reserved (holdout) questions &middot; "
                f"<span class='{hr_status_class}'>{_e(hr_status)}</span></div>"
                f"<div class='word {hr_class}'>{_e(hr_word)}</div>"
                f"<div class='plain'>{_e(hr_plain)}</div>"
                f"<div class='dim'>On <b>{hr['n_questions']} reserved questions</b>, each asked "
                f"{_times(hr.get('n_reps', 1))}: "
                f"<span class='green'>{hr['fixed']} fixed</span>, "
                f"<span class='red'>{hr['broke']} broke</span>.</div>"
                f"{''.join(hr_extra_lines)}"
                "<div class='figs'>"
                "<div class='fig'><div class='dim'>reserved without context</div>"
                f"<div class='n'>{_e(hr['without_text'])}</div></div>"
                f"<div class='fig'><div class='dim'>reserved with {_e(ctx['cand_label'])}</div>"
                f"<div class='n'>{_e(hr['with_text'])}</div></div>"
                "<div class='fig'><div class='dim'>reserved lift</div>"
                f"<div class='n'>{_e(hr['lift_text'])}</div>"
                f"<div class='dim'>{hr_range}</div></div>"
                "</div></div>"
            )

    working_eyebrow = (
        "<div class='eyebrow'>Working questions (training)</div>"
        if holdout_panel
        else ("<div class='eyebrow'>Reserved (holdout) questions</div>" if ctx["on_holdout"] else "")
    )
    figs = (
        "<div class='figs'>"
        f"<div class='fig'><div class='dim'>without context</div>"
        f"<div class='n'>{ab['without_context']['point'] * 100:.1f}%</div>"
        f"<div class='dim'>plausible range {ctx['lo_b']} to {ctx['hi_b']}%</div></div>"
        f"<div class='fig'><div class='dim'>with {_e(ctx['cand_label'])}</div>"
        f"<div class='n'>{ab['with_context']['point'] * 100:.1f}%</div>"
        f"<div class='dim'>plausible range {ctx['lo_c']} to {ctx['hi_c']}%</div></div>"
        f"<div class='fig'><div class='dim'>difference</div>"
        f"<div class='n'>{ab['lift'] * 100:+.1f} pts</div>"
        f"<div class='dim'>{_e(ctx['range_note'])}</div></div>"
        "</div>")
    main_plain = _plain_word_text(
        word, ab.get("lift"), ctx.get("counts", {}).get("fixed", 0), ctx.get("counts", {}).get("broke", 0)
    )
    luck_block = "" if word == "INVALID" else f"<div>{ctx['luck_line']}</div>"
    verdict_card = (
        f"<div class='verdict v-{ctx['word_class']}'>"
        f"{working_eyebrow}"
        f"<div class='word {ctx['word_class']}'>{_e(word)}</div>"
        f"<div class='plain'>{_e(main_plain)}</div>"
        f"{luck_block}{sentence_html}{figs}</div>")
    cost = verdict.get("cost_per_correct") or {"text": "N/A", "reason": "no cost was recorded"}
    pareto_note = ""
    pareto = ab.get("pareto") if isinstance(ab, dict) else None
    if isinstance(pareto, dict):
        p_bits = []
        if pareto.get("latency_delta_ms") is not None:
            p_bits.append(f"latency {pareto['latency_delta_ms']:+.0f} ms")
        if pareto.get("turns_delta") is not None:
            p_bits.append(f"turns {pareto['turns_delta']:+.2f}")
        if pareto.get("cost_delta_usd") is not None:
            p_bits.append(f"cost {pareto['cost_delta_usd']:+.4f} USD")
        if pareto.get("refusal_delta") is not None and pareto.get("refusal_delta") != 0:
            p_bits.append(f"refusal {pareto['refusal_delta']:+.1%}")
        if p_bits:
            pareto_note = (
                "<div class='dim' style='margin-top:4px'>Paired delta: "
                f"{_e(', '.join(p_bits))}.</div>"
            )
    badge_class, badge_label, badge_text = _holdout_badge(verdict, ctx["on_holdout"])
    attest_card = ""
    att = verdict.get("attestation")
    if isinstance(att, dict) and att.get("present"):
        att_ok = bool(att.get("ok"))
        att_signed = bool(att.get("signed"))
        signed_no_key = bool(att.get("signed_no_key"))
        policy_failed = att.get("policy_passed") is False
        att_certified = att.get("certified")
        cert_reason = str(att.get("certification_reason") or "").strip()
        if signed_no_key:
            att_cls = "grey"
            att_word = "SIGNED: not checked (no key)"
        elif not att_ok:
            att_cls = "red"
            att_word = "INVALID"
        elif policy_failed:
            att_cls = "red"
            att_word = "POLICY FAILED"
        elif not att_signed:
            att_cls = "amber"
            att_word = "UNSIGNED: local SHA-256 only"
        elif att_certified is False:
            att_cls = "red" if ("forced" in cert_reason or "OVERFIT" in cert_reason or "INVALID" in cert_reason) else "amber"
            att_word = "NOT CERTIFIED"
        else:
            att_cls = "green"
            att_word = "CERTIFIED"
        att_bits = []
        if att.get("bundle_sha256"):
            att_bits.append(f"SHA-256 <span class='mono'>{_e(att['bundle_sha256'])}</span>")
        if signed_no_key:
            att_bits.append("pass --sign-key or CONTEXTLIFT_SIGN_KEY to verify signature")
        elif not att_ok:
            att_bits = [_e(e) for e in (att.get("errors") or ["hash verification failed"])]
        else:
            att_bits.append("signed" if att_signed else "unsigned (local SHA-256 only)")
            if att.get("policy_passed") is True:
                att_bits.append("policy passed")
            elif policy_failed:
                viols = att.get("policy_violations") or []
                if viols:
                    att_bits.append("policy failed: " + "; ".join(_e(v) for v in viols[:2]))
                else:
                    att_bits.append("policy failed")
            if att_certified is False and cert_reason and not policy_failed and att_signed:
                att_bits.append(_e(cert_reason))
        att_detail = ", ".join(att_bits) + "."
        attest_card = (
            f"<div class='card v-{att_cls}'><div class='k'>Attestation</div>"
            f"<div class='v {att_cls}'>{att_word}</div>"
            f"<div class='dim'>{att_detail}</div></div>"
        )
    cards = (
        "<div class='cards'>"
        f"<div class='card v-{ctx['safety_class']}'><div class='k'>Safety</div>"
        f"<div class='v {ctx['safety_class']}'>{_e(ctx['safety_name'])}</div>"
        f"<div>{_prose(ctx['safety_line'])}</div>"
        f"<div class='dim' style='margin-top:4px'>{_e(ctx['safety_note'])}</div></div>"
        f"<div class='card v-grey'><div class='k'>Cost per correct answer</div>"
        f"<div class='v'>{_e(cost['text'])}</div><div class='dim'>{_prose(cost['reason'])}</div>{pareto_note}</div>"
        f"<div class='card v-{badge_class}'><div class='k'>Holdout audit</div>"
        f"<div class='v {badge_class}'>{_e(badge_label)}</div><div>{badge_text}</div></div>"
        f"{attest_card}"
        "</div>")
    return holdout_panel + verdict_card + cards


# --- band 2: the steward view -------------------------------------------------

def _outcome_sentence(q: dict) -> str:
    """One question's change in words: which way it moved and how often."""
    runs = len(q["ctx"]) or 1
    up = sum(1 for a, b in zip(q["base"], q["ctx"]) if not a and b)
    down = sum(1 for a, b in zip(q["base"], q["ctx"]) if a and not b)
    if q["status"] == "fixed":
        text = "Wrong without the context, right with it"
        moved = up
    elif q["status"] == "broke":
        text = "Right without the context, wrong with it"
        moved = down
    else:
        text = "Flipped between runs, so neither fixed nor broken"
        moved = up + down
    if runs > 1:
        text += f", in {moved} of {runs} runs"
    return text + "."


def _changes_html(verdict: dict, cap: int = 8) -> str:
    """The broken and fixed questions as a steward reads them: the question,
    one sentence on what changed, the reason when there is one, and the SQL
    folded away."""
    parts = []
    for status, title in (("broke", "Broke"), ("fixed", "Fixed")):
        chosen = [q for q in verdict["questions"] if q["status"] == status]
        if not chosen:
            parts.append(f"<div class='dim'>{title}: none.</div>")
            continue
        items = []
        for q in chosen[:cap]:
            why = ""
            if q.get("key_flagged"):
                why = ("<div class='amber'>The answer key for this question was flagged, so "
                       "this change says nothing about the context.</div>")
            elif status == "broke" and q.get("bucket_meaning"):
                why = f"<div class='dim'>Now: {_prose(q['bucket_meaning'])}.</div>"
            rules = ""
            if q.get("suspect_rules"):
                rules = ("<div class='dim'>A rule that may explain it: "
                         + ", ".join(_e(s) for s in q["suspect_rules"]) + "</div>")
            elif q.get("credited_rules"):
                rules = ("<div class='dim'>Credited to: "
                         + ", ".join(_e(c["rule"]) for c in q["credited_rules"]) + "</div>")
            items.append(
                f"<li><span class='pill {status}'>{title}</span> <b>{_e(q['question'])}</b> "
                f"<span class='mono dim'>{_e(q['id'])}</span>"
                f"<div>{_e(_outcome_sentence(q))}</div>{why}{rules}"
                "<details><summary>See the SQL</summary>"
                f"<div class='dim'>correct SQL (the answer key)</div><pre>{_e(q['gold_sql'])}</pre>"
                f"{_sql_block('without context', q['base_sql'][:1])}"
                f"{_sql_block('with context', q['ctx_sql'][:1])}</details></li>")
        more = (f"<div class='dim'>and {len(chosen) - cap} more in the question-by-question "
                "table in the forensics band</div>" if len(chosen) > cap else "")
        parts.append(f"<h3>{title} ({len(chosen)})</h3><ul class='changes'>"
                     + "".join(items) + f"</ul>{more}")
    return "".join(parts)


def _strict_tolerate_html(verdict: dict, cand_label: str) -> str:
    st = verdict.get("strict_tolerate")
    if not st:
        return "<div class='dim'>no per-answer verdicts to compare</div>"
    without, with_ = st["without"], st["with"]

    def cell(side: dict, key: str) -> str:
        return f"{side[key + '_text']} <span class='dim'>({side[key]} of {side['n']})</span>"
    table = _scroll(
        "<table><tr><th>scoring</th><th>without context</th>"
        f"<th>with {_e(cand_label)}</th></tr>"
        f"<tr><td>strict: the columns must match exactly</td><td class='mono'>{cell(without, 'strict')}</td>"
        f"<td class='mono'>{cell(with_, 'strict')}</td></tr>"
        f"<tr><td>tolerant: extra columns are ignored</td><td class='mono'>{cell(without, 'tolerate')}</td>"
        f"<td class='mono'>{cell(with_, 'tolerate')}</td></tr></table>")
    if st["tolerated"]:
        note = (f"Scored with <code>--extra-columns tolerate</code>: {without['extra_matched']} "
                f"answers without the context and {with_['extra_matched']} with it matched only "
                "after their extra columns were dropped. Where the two rows differ, the "
                "difference is display columns, not logic.")
    elif without["extra_missed"] or with_["extra_missed"]:
        note = (f"Scored strictly, so both rows read the same. {without['extra_missed']} answers "
                f"without the context and {with_['extra_missed']} with it returned more columns "
                "than the answer key and count as wrong here. Re-score with "
                "<code>--extra-columns tolerate</code> to see whether those columns are only "
                "for display before reading them as broken logic.")
    else:
        note = ("No answer returned more columns than the answer key, so strict and tolerant "
                "scoring agree.")
    return table + f"<div class='dim' style='margin-top:6px'>{note}</div>"


def _rule_health_html(verdict: dict) -> str:
    """Which rules can be traced to an answer, and which cannot. A rule out
    of the rule format is not shown to be useless; it is untraceable, and the
    only honest measure of it is removing it."""
    lines = verdict.get("rule_lines") or []
    if not lines and verdict.get("retrieval"):
        return ("<div class='dim'>No rules file: the context was retrieved per question, so "
                "no line can be traced to an answer. The unit of change is the retriever and "
                "its documents.</div>")
    if not lines:
        return ("<div class='dim'>The context carries nothing in the rule format, so no "
                "answer can be traced to a line.</div>")
    impacts = {i["rule"]["id"]: i for i in (verdict.get("attribution") or {}).get("impacts", [])}
    citable = [line for line in lines if line["parsed"]]
    uncitable = len(lines) - len(citable)
    credited = sum(1 for line in citable if (impacts.get(line["id"]) or {}).get("fixed"))
    blamed = sum(1 for line in citable if (impacts.get(line["id"]) or {}).get("broke"))
    quiet = sum(1 for line in citable
                if not (impacts.get(line["id"]) or {}).get("fixed")
                and not (impacts.get(line["id"]) or {}).get("broke"))
    source_files = _rule_source_files(verdict)
    source_note = (
        " in " + ", ".join(f"<code>{_e(f)}</code>" for f in source_files)
        if source_files
        else ""
    )
    text = (f"<b>{len(lines)}</b> rule line{'' if len(lines) == 1 else 's'}{source_note}. "
            f"<b>{len(citable)}</b> name a table and column, so an answer can be traced to "
            f"them: <span class='green'>{credited} credited with a fix</span>, "
            f"<span class='red'>{blamed} blamed for a break</span>, {quiet} with no traced "
            "effect on these questions (rules can overlap multiple questions).")
    if uncitable:
        text += (f" <b>{uncitable}</b> {'is' if uncitable == 1 else 'are'} not in the rule "
                 "format, so no answer can be traced to "
                 f"{'it' if uncitable == 1 else 'them'}: measure "
                 f"{'it' if uncitable == 1 else 'them'} by removing "
                 f"{'it' if uncitable == 1 else 'them'} (<code>contextlift classes</code> or "
                 "<code>contextlift bisect</code>), not from this count.")
    text += (" A blamed rule is a lead, not a verdict: confirm it by running the same "
             "context without that line.")
    return f"<div>{text}</div>"


def _steward_band_html(verdict: dict, ctx: dict) -> str:
    split_scope = (
        f"Reserved holdout ({ctx['n_q']} questions)"
        if ctx["on_holdout"]
        else f"Working set ({ctx['n_q']} questions)"
    )
    return "\n".join([
        "<h2>Before you repeat this number</h2>",
        f"<div class='caveats'><ul>{''.join(ctx['caveats'])}</ul></div>",
        f"<h2>{split_scope}: what the context fixed and broke</h2>",
        _changes_html(verdict),
        "<h2>Strict scoring against tolerating extra columns</h2>",
        _strict_tolerate_html(verdict, ctx["cand_label"]),
        "<h2>Rule health</h2>",
        _rule_health_html(verdict),
        "<h2>The reserved questions</h2>", _holdout_html(verdict),
        "<h2>Rounds</h2>", _rounds_html(verdict.get("rounds") or []),
        f"<h2>{ctx['rules_heading']}</h2>",
        _rules_html(verdict),
    ])


# --- band 3: engineer forensics -----------------------------------------------

def _fold(title: str, body: str) -> str:
    """One forensics section, folded: zero script, a <details> per section."""
    return f"<details class='forensic'><summary><h2>{title}</h2></summary>{body}</details>"


def _stats_html(verdict: dict, ctx: dict) -> str:
    ab = verdict["ablation"]
    p_text = verdict["p_text"]
    n_reps = ctx["n_reps"]
    rows = [
        ("verdict word", f"{_e(ctx['word'])}, resting on p = {p_text['defended']}"),
        ("questions, repetitions", f"{ctx['n_q']} questions, {_reps_phrase(n_reps)} each"),
        ("rate without context", f"{ab['without_context']['point']:.1%} "
                                 f"({ab['without_context']['k']} of {ab['without_context']['n']}), "
                                 f"Wilson 95% {ab['without_context']['low']:.1%} to "
                                 f"{ab['without_context']['high']:.1%}"),
        ("rate with context", f"{ab['with_context']['point']:.1%} "
                              f"({ab['with_context']['k']} of {ab['with_context']['n']}), "
                              f"Wilson 95% {ab['with_context']['low']:.1%} to "
                              f"{ab['with_context']['high']:.1%}"),
        ("question-level mean lift", f"{ab['lift']:+.1%}".replace("%", " pts")
         + (f", 95% {_e(verdict['lift_interval_text'])}" if verdict.get("lift_interval_text") else "")),
    ]
    if ab.get("clustered"):
        c = ab["clustered"]
        rows.append(("each question counted once",
                     f"sign-flip test over the per-question differences (exact McNemar when "
                     f"each question was asked once): fixed {c['c']}, broke {c['b']}, "
                     f"p = {p_text['clustered']}"))
    rows.append(("each answer counted separately",
                 f"McNemar's exact test: fixed {ab['mcnemar']['c']}, broke {ab['mcnemar']['b']} of "
                 f"{ab['n_paired']} paired answers, p = {p_text['pooled']}"))
    if ab.get("reps_identical") is not None:
        rows.append(("repetitions identical", "yes: copies of one run, not samples"
                     if ab["reps_identical"] else "no"))
    if ab.get("reps_correctness_stable") is not None:
        rows.append(("correctness stable across repetitions",
                     f"{ab['reps_correctness_stable']:.0%} of questions"))
    if ab.get("unpaired_ids"):
        rows.append(("scored by only one setup", _e(", ".join(ab["unpaired_ids"]))))
    for name, passed, detail in ab.get("gates") or []:
        rows.append((_e(name), ("passed: " if passed else "FAILED: ") + _prose(detail)))
    table = _scroll("<table><tr><th>quantity</th><th>value</th></tr>"
                    + "".join(f"<tr><td>{k}</td><td class='mono'>{v}</td></tr>" for k, v in rows)
                    + "</table>")
    top_word = str((verdict.get("verdict") or {}).get("word") or "")
    sentences = (
        ""
        if top_word in ("INVALID", "OVERFIT")
        else "".join(
            f"<div class='dim'>{_prose(s)}</div>"
            for s in verdict.get("verdict_sentences") or []
        )
    )
    return (f"<div class='dim' style='margin-bottom:8px'>{ctx['stats_line']}</div>{table}"
            + (f"<div style='margin-top:8px'><b>What the terminal prints after the ruling</b>"
               f"{sentences}</div>" if sentences else ""))


def _questions_html(verdict: dict, ctx: dict) -> str:
    asked = _times(ctx["n_reps"])
    return (f"<div class='dim' style='margin-bottom:8px'>{ctx['n_q']} working questions, each "
            f"asked {asked} in both setups. Regressions first. One mark per run: &#10003; right, "
            "&#10007; wrong.</div>"
            + _scroll("<table><tr><th>outcome</th><th>id</th><th>question</th><th>without</th>"
                      "<th>with</th><th>why</th><th>which rule did this?</th></tr>"
                      + "\n".join(_row(q) for q in verdict["questions"]) + "</table>"))


def _diff_pre(text: str) -> str:
    """A unified diff, escaped, with added and removed lines coloured."""
    lines = []
    for line in text.splitlines():
        cls = ("add" if line.startswith("+") and not line.startswith("+++")
               else "del" if line.startswith("-") and not line.startswith("---") else "")
        lines.append(f"<span class='{cls}'>{_e(line)}</span>" if cls else _e(line))
    return "<pre class='diff'>" + "\n".join(lines) + "</pre>"


def _sql_diffs_html(verdict: dict, cap: int = 25) -> str:
    """Baseline SQL against candidate SQL for every question that moved,
    first run of each, as a unified diff."""
    moved = [q for q in verdict["questions"] if q["status"] in ("broke", "fixed", "unstable")]
    if not moved:
        return "<div class='dim'>no question changed, so there is nothing to diff</div>"
    parts = []
    for q in moved[:cap]:
        base_sql = (q["base_sql"] or [""])[0] or ""
        ctx_sql = (q["ctx_sql"] or [""])[0] or ""
        diff = "\n".join(difflib.unified_diff(
            base_sql.splitlines(), ctx_sql.splitlines(),
            fromfile="without context, run 1", tofile="with context, run 1", lineterm=""))
        parts.append(f"<h3><span class='pill {q['status']}'>{OUTCOME[q['status']]}</span> "
                     f"<span class='mono'>{_e(q['id'])}</span></h3>"
                     + (_diff_pre(diff) if diff else
                        "<div class='dim'>the same SQL in both setups</div>"))
    if len(moved) > cap:
        parts.append(f"<div class='dim'>and {len(moved) - cap} more</div>")
    return "".join(parts)


def _timing_html(verdict: dict) -> str:
    forensics = verdict.get("forensics") or {}

    def seconds(value) -> str:
        return "not recorded" if value is None else f"{value:.1f} s"

    def billed(value) -> str:
        return ("not recorded (no warehouse bill on this database)" if value is None
                else f"{value:,} bytes ({value / 1e9:.3f} GB)")
    rows = []
    for name, key in (("without context", "baseline"), ("with context", "candidate")):
        side = forensics.get(key) or {}
        rows.append(f"<tr><td>{name}</td><td class='mono'>{side.get('runs', 0)}</td>"
                    f"<td class='mono'>{seconds(side.get('generate_seconds'))}</td>"
                    f"<td class='mono'>{seconds(side.get('score_seconds'))}</td>"
                    f"<td class='mono'>{billed(side.get('bytes_billed'))}</td></tr>")
    return ("<div class='dim' style='margin-bottom:8px'>Wall-clock time of the recorded runs "
            "and the bytes the warehouse billed for scoring. Not recorded is not the same as "
            "zero.</div>"
            + _scroll("<table><tr><th>setup</th><th>scored runs</th><th>answering</th>"
                      "<th>scoring</th><th>bytes billed</th></tr>" + "".join(rows) + "</table>"))


def _rule_diff_html(verdict: dict) -> str:
    diff = (verdict.get("forensics") or {}).get("rule_diff") or ""
    if not diff:
        return "<div class='dim'>the two setups were given the same rules text</div>"
    return ("<div class='dim' style='margin-bottom:8px'>The rules each setup was given. The "
            "workspace records rules by their hash, not by a git commit, so this is the "
            "difference the comparison measured.</div>" + _diff_pre(diff))


def _forensics_band_html(verdict: dict, ctx: dict) -> str:
    parts = [
        _fold("The test behind the word", _stats_html(verdict, ctx)),
        _fold("What changed, question by question", _questions_html(verdict, ctx)),
        _fold("SQL diffs", _sql_diffs_html(verdict)),
        _fold("Rule diff", _rule_diff_html(verdict)),
        _fold("Failures by shape, without &rarr; with context",
              _shapes_html(verdict.get("failure_shapes") or {"buckets": [], "n_failed": {}})),
    ]
    if verdict.get("routing"):
        parts.append(_fold("Routing accuracy", _routing_html(verdict["routing"])))
    parts += [
        _fold("The question funnel", _funnel_html(verdict.get("funnel") or {})),
        _fold("Timing and bytes billed", _timing_html(verdict)),
        _fold("Spend", _spend_html(verdict.get("spend") or
                                   {"text": "$0.0000", "runs_with_spend": 0,
                                    "model_usd": 0.0, "warehouse_usd": 0.0})),
    ]
    return "\n".join(parts)


_OFFLINE_BACKENDS = frozenset({
    "csv", "csv_files", "csv-files", "csv-predictions",
    "offline", "custom", "import",
})


def _render_who(cand: dict) -> tuple[str, bool]:
    """Format the runner/model label without leaking synthetic LATEST_GA_MODEL."""
    backend = str(cand.get("backend") or "").strip().lower()
    model = str(cand.get("model") or "").strip()
    if backend == "command":
        return (
            f"agent: {cand.get('runner_version') or 'no --runner-version given'} "
            "(your own runner, via --backend command)",
            True,
        )
    if backend in _OFFLINE_BACKENDS:
        if not model or model == "LATEST_GA_MODEL":
            return ("custom / offline predictions", False)
        return (f"model {model}", False)
    if model == "LATEST_GA_MODEL" and backend != "ca_api":
        return ("custom / offline predictions", False)
    if not model:
        return ("custom / offline predictions", False)
    return (f"model {model}", False)


def render(verdict: dict) -> str:
    ab = verdict["ablation"]
    counts = {"fixed": 0, "broke": 0, "unstable": 0, "unchanged": 0}
    for q in verdict["questions"]:
        counts["unchanged" if q["status"] in ("right", "wrong") else q["status"]] += 1
    word = verdict["verdict"]["word"]
    word_class = _verdict_word_class(word, ab.get("lift"), counts["broke"])
    # The safety word comes from the SAME tally the lead sentence prints, and
    # through `safety_word` so the page and the terminal cannot disagree.
    # Exception: when baseline answered 0 questions right, no working baseline
    # answer existed to regress, so rendering a green SAFE badge is misleading.
    safety_name, safety_line = safety_word(
        counts["fixed"], counts["broke"], counts["unstable"],
        len(verdict["questions"]))
    base_k = ab["without_context"]["k"]
    with_k = ab["with_context"]["k"]
    n_total = len(verdict["questions"])
    if safety_name == "SAFE" and base_k == 0:
        safety_name = "ZERO BASELINE"
        safety_class = "amber"
        if with_k == 0:
            safety_line = (
                f"0 of {n_total} questions were answered right without context and 0 with it. "
                "Regression safety cannot be verified when baseline accuracy is 0%."
            )
            safety_note = (
                "Check why both setups scored 0% (schema, SQL dialect, or answer key) "
                "before relying on a safety badge."
            )
        else:
            safety_line = (
                f"{counts['fixed']} fixed, 0 broke, of {n_total}, but 0 questions were answered "
                "right without context, so regression safety was not tested against working "
                "baseline answers."
            )
            safety_note = (
                "Regression safety counts working baseline answers that broke. "
                "At 0% baseline accuracy, no baseline answer could regress."
            )
        if counts["unstable"]:
            safety_line += (
                f" {counts['unstable']} flipped between repetitions on unchanged context."
            )
    else:
        safety_class = {"SAFE": "green", "MIXED": "amber",
                        "REGRESSION": "red"}[safety_name]
        safety_note = (
            "A count of what happened to these questions, not an estimate. "
            "A context can be unproven and safe at the same time."
        )
    if not bool(verdict["candidate"].get("on_holdout")):
        hr_safety = _latest_holdout_reading(verdict)
        if hr_safety is None:
            for item in reversed(verdict.get("holdout_readings") or []):
                if isinstance(item, dict) and item.get("broke") is not None:
                    hr_safety = item
                    break
        if hr_safety and int(hr_safety.get("broke") or 0) > 0:
            hr_fixed = int(hr_safety.get("fixed") or 0)
            hr_broke = int(hr_safety.get("broke") or 0)
            hr_n = int(
                hr_safety.get("n_questions")
                or verdict.get("n_holdout")
                or (hr_fixed + hr_broke)
            )
            hr_name, hr_line = safety_word(
                hr_fixed, hr_broke, None, hr_n, half="reserved"
            )
            ws_summary = (
                f"Working questions had {counts['fixed']} fixed and {counts['broke']} broke "
                f"of {n_total}"
            )
            if safety_name == "REGRESSION" and hr_name == "MIXED":
                safety_class = "red"
                safety_line = f"{hr_line}. {ws_summary}."
                safety_note = (
                    "Both the reserved questions and the working questions broke baseline answers. "
                    "Revert the context or resolve each regression before keeping it."
                )
            else:
                safety_name = hr_name
                safety_class = {"MIXED": "amber", "REGRESSION": "red"}[hr_name]
                safety_line = hr_line
                if counts["broke"] == 0:
                    safety_note = (
                        f"{ws_summary}, but the reserved questions had {hr_broke} broke. "
                        "Safety reflects the reserved questions."
                    )
                else:
                    safety_note = (
                        f"{ws_summary}; reserved questions also had {hr_broke} broke. "
                        "Both splits broke baseline answers."
                    )
    p_text = verdict["p_text"]
    pct = p_text["luck_pct"]
    luck = p_text["luck_text"]
    # the counts in the luck sentence must be the ones the p was computed from:
    # the clustered test votes per question, the tally counts statuses,
    # and the two disagree whenever a question flips both ways between runs
    swing = ab["clustered"] or ab["mcnemar"]
    n_q = ab["n_questions"] or len(verdict["questions"])
    n_reps = ab["n_reps"] or 1
    cand, base = verdict["candidate"], verdict["baseline"]
    cand_label = cand["label"]
    headline = {
        "REAL GAIN": f"{cand_label} helps, and the gain is not luck.",
        "REAL LOSS": f"{cand_label} hurts, and the loss is not luck.",
        "OVERFIT": f"{cand_label} fits the working questions; it did not carry to held-out questions.",
        "NO CHANGE": f"{cand_label} changed nothing.",
        "INVALID": f"{cand_label}: a check failed, so there is no verdict.",
    }.get(word, f"{cand_label} is not proven to help yet.")
    question_set_label = "reserved (holdout) questions" if cand["on_holdout"] else "working questions"
    lead = (f"On the <b>{n_q} {question_set_label}</b>, each asked <b>{_times(n_reps)}</b> "
            f"({_reps_phrase(n_reps)}), the model got "
            f"<b>{ab['without_context']['k']} of {ab['without_context']['n']}</b> answers right with no "
            f"context and <b>{ab['with_context']['k']} of {ab['with_context']['n']}</b> with "
            f"<code>{_e(cand_label)}</code>. That is <b>{ab['without_context']['point'] * 100:.0f}% "
            f"&rarr; {ab['with_context']['point'] * 100:.0f}%</b>. Question by question: "
            f"<span class='green'>{counts['fixed']} fixed</span>, <span class='red'>{counts['broke']} "
            f"broke</span>, {counts['unstable']} unstable, {counts['unchanged']} did not move.")
    luck_unit = "time" if str(luck).strip() == "1" else "times"
    if ab["mcnemar"]["b"] + ab["mcnemar"]["c"] == 0:
        luck_line = "The two setups never disagreed on any question."
    elif pct >= 100:
        luck_line = EVEN_SWING
    elif word == "NOT PROVEN":
        luck_line = (f"A swing of {swing['c']} fixed and {swing['b']} broke happens by luck "
                     f"about <b>{luck} {luck_unit} in 100</b>. The bar for \"proven\" is 5 in 100. "
                     f"<b>More questions would decide it; asking the same {n_q} again would not.</b>")
    else:
        luck_line = (f"A swing of {swing['c']} fixed and {swing['b']} broke happens by luck "
                     f"about <b>{luck} {luck_unit} in 100</b>; the bar for \"proven\" is 5 in 100.")
    if ab["clustered"]:
        c = ab["clustered"]
        stats_line = (f"Counting each question once over its {_reps_phrase(n_reps)}: fixed "
                      f"{c['c']}, broke {c['b']}, p = {p_text['clustered']} (a sign-flip test over "
                      f"the per-question differences, which is McNemar's exact test when each "
                      f"question was asked once). "
                      f"Counting every run separately: fixed {ab['mcnemar']['c']}, broke "
                      f"{ab['mcnemar']['b']}, p = {p_text['pooled']}, which overstates the evidence "
                      f"because runs of one question are not independent. Wilson 95% intervals on the "
                      f"rates. The verdict word rests on p = {p_text['defended']}.")
    else:
        stats_line = (f"McNemar's exact test on {ab['n_paired']} paired answers: fixed "
                      f"{ab['mcnemar']['c']}, broke {ab['mcnemar']['b']}, p = {p_text['defended']}. "
                      f"One run per setup: more runs would tell unstable questions from real flips.")
    lo_b, hi_b = round(ab["without_context"]["low"] * 100), round(ab["without_context"]["high"] * 100)
    lo_c, hi_c = round(ab["with_context"]["low"] * 100), round(ab["with_context"]["high"] * 100)
    overlap = lo_c <= hi_b and lo_b <= hi_c
    range_note = ("the two ranges overlap, which is why this is not called" if overlap and word == "NOT PROVEN"
                  else "the two ranges do not overlap" if not overlap else "")

    caveats = []
    # First, because it bounds every other line on the page. When a comparison
    # comes from standalone `ablate` without `contextlift round`, warn that
    # gates and a working-set split were not run together.
    round_gates = verdict.get("round_gates")
    ungated = verdict["verdict"].get("ungated")
    if ungated and not round_gates:
        caveats.append(f"<li>{_prose(ungated)}</li>")
    elif round_gates:
        gates_list = round_gates.get("gates") or []
        passed_names = [g["name"] for g in gates_list if g.get("passed")]
        failed_gates = [g for g in gates_list if not g.get("passed")]
        waived_lint = (
            bool(round_gates.get("allow_lint_refusals"))
            and bool(round_gates.get("lint_refusals"))
        )
        if failed_gates:
            failed_desc = "; ".join(
                f"{g['name']} ({g.get('detail') or 'failed'})" for g in failed_gates
            )
            caveats.append(
                f"<li class='red'>Recorded by <code>contextlift round</code>: "
                f"{len(failed_gates)} gate(s) failed ({_prose(failed_desc)}).</li>"
            )
        elif passed_names:
            names_str = ", ".join(_e(n) for n in passed_names)
            waiver_note = (
                f" Lint refusals ({len(round_gates['lint_refusals'])}) were waived with "
                "<code>--allow-lint-refusals</code>."
                if waived_lint
                else ""
            )
            li_cls = " class='amber'" if waived_lint else ""
            caveats.append(
                f"<li{li_cls}>Gated by <code>contextlift round</code>: "
                f"all {len(passed_names)} checks passed ({names_str}).{waiver_note}</li>"
            )
        else:
            caveats.append(
                "<li>Recorded by <code>contextlift round</code> with pre-flight gates and a "
                "reserved holdout split.</li>"
            )
    looks = verdict["holdout_looks"]
    if cand["on_holdout"]:
        caveats.append(f"<li>Measured on the reserved questions, {_looks_text(looks)}. "
                       f"{'This is the number to report.' if looks == 1 else 'A second look makes it a training score.'}</li>")
    else:
        reserved = (f"The <b>{verdict['n_holdout']} reserved questions</b> are {_looks_text(looks)}"
                    + ("; they are the honest test." if looks <= 1 else
                       ", so they are no longer an honest test.")
                    if verdict["n_holdout"] else
                    "No questions were reserved, so there is no honest test yet.")
        caveats.append(f"<li>This is a <b>training score</b>: the rules were written from these same {n_q} "
                       f"questions. {reserved}</li>")
    gate = verdict["gate"]
    if gate:
        flagged_here = [q["id"] for q in verdict["questions"] if q.get("key_flagged")]
        if gate["flagged"]:
            here = (f" {', '.join(_e(i) for i in flagged_here)} scored here: both setups are marked wrong "
                    f"on a question whose answer key is itself wrong." if flagged_here else "")
            caveats.append(f"<li>The <b>answer-key check</b> flagged {gate['flagged']} of {gate['n']} "
                           f"correct answers.{here} Fix the key, then re-check (free).</li>")
        else:
            caveats.append(f"<li>The answer-key check passed all {gate['n']} correct answers.</li>")
    elif round_gates:
        gold_errs = int(round_gates.get("gold_errors") or 0)
        n_golds = round_gates.get("n_golds")
        golds_phrase = f"all {n_golds} gold queries" if n_golds else "the gold queries"
        if gold_errs:
            err_ids = ", ".join(_e(i) for i in (round_gates.get("gold_error_ids") or [])[:5])
            more = f" and {gold_errs - 5} more" if gold_errs > 5 else ""
            caveats.append(
                f"<li class='red'>Answer-key execution in <code>contextlift round</code> hit "
                f"{gold_errs} gold error(s) ({err_ids}{more}). Run <code>contextlift gate</code> "
                "to audit and clean the answer key.</li>"
            )
        else:
            caveats.append(
                f"<li>Answer-key checks in <code>contextlift round</code> verified table coverage, "
                f"project match, and live execution across {golds_phrase} with 0 gold errors.</li>"
            )
    else:
        caveats.append("<li class='red'>The answer key was never checked in this workspace.</li>")
    if (verdict.get("answer_key") or {}).get("caveat"):
        caveats.append(f"<li class='amber'>{_prose(verdict['answer_key']['caveat'])}</li>")
    leak = verdict["leak"]
    if leak["status"] == "clean":
        if leak.get("source") == "round":
            caveats.append(
                "<li>Leak check on the context (via <code>contextlift round</code>): "
                "<b>clean</b>, so the file does not contain the answers.</li>"
            )
        else:
            caveats.append("<li>Leak check on the context: <b>clean</b>, so the file does not contain the answers.</li>")
    elif leak["status"] == "LEAKED":
        caveats.append("<li class='red'>Leak check: the context <b>contains answers</b> of the scored questions; "
                       "the score measures copying.</li>")
    else:
        caveats.append("<li class='amber'>Leak check: <b>not run</b> on this context.</li>")
    # the customer's own agent answered, through --backend command: the model
    # option is argparse's default and names nothing; the runner version does,
    # and its spend never passed through contextlift
    who, is_command_backend = _render_who(cand)
    if is_command_backend:
        caveats.append("<li>Model spend: the agent's cost is its own; contextlift only counted "
                       "its calls.</li>")
    else:
        def spend(arm: dict) -> str:
            # None means nothing measured it, which is not the same as free
            return "not measured" if arm["cost_usd"] is None else f"${arm['cost_usd']:.4f}"

        caveats.append(f"<li>Model spend: without context {spend(base)} &middot; with context "
                       f"{spend(cand)} (0 when the predictions were imported).</li>")

    retrieved_only = bool(verdict.get("retrieval")) and not verdict["rule_lines"]
    ctx = {
        "word": word, "word_class": word_class, "luck_line": luck_line,
        "counts": counts,
        "safety_name": safety_name, "safety_class": safety_class, "safety_line": safety_line,
        "safety_note": safety_note,
        "cand_label": cand_label, "range_note": range_note,
        "lo_b": lo_b, "hi_b": hi_b, "lo_c": lo_c, "hi_c": hi_c,
        "on_holdout": bool(cand["on_holdout"]), "caveats": caveats,
        "rules_heading": "The retrieved context" if retrieved_only else "The rules file",
        "stats_line": stats_line, "n_q": n_q, "n_reps": n_reps,
    }
    return _PAGE.substitute(
        eyebrow=_e(f"{verdict['workspace']['name']} · {base['label']} vs {cand_label} · {who}"),
        headline=_e(headline), lead=lead,
        summary_band=_summary_band_html(verdict, ctx),
        steward_band=_steward_band_html(verdict, ctx),
        forensics_band=_forensics_band_html(verdict, ctx),
        base_arm=_e(base["arm_id"]), base_runs=_e(", ".join(base["score_runs"])),
        cand_arm=_e(cand["arm_id"]), cand_runs=_e(", ".join(cand["score_runs"])),
        who=_e(who),
        db_sha=_e(_db_fingerprint(verdict["workspace"]["db"])),
        version=_e(verdict.get("contextlift_version") or __version__),
        generated_at=_e(verdict["generated_at"]),
    )


def bundle_inventory(verdict: dict) -> dict:
    """What a verdict carries that a reader may not want to send on: counts
    of questions, SQL statements (the answer key's plus every attempt), row
    previews and the rows in them, rule lines, and the bq:// spec (None on
    SQLite). Computed from the dict that was written, so the printed
    inventory and the file cannot disagree."""
    questions = verdict["questions"]
    previews = [q["scorer_saw"] for q in questions
                if q.get("scorer_saw") and q["scorer_saw"].get("rows") is not None]
    db = (verdict.get("workspace") or {}).get("db") or {}
    rule_lines = verdict.get("rule_lines") or []
    retrieval = verdict.get("retrieval")
    return {
        "questions": len(questions),
        # what the candidate gave the model. "the rules file (0 lines)" was
        # printed for a retrieval arm that has no rules file at all.
        "context": (f"the rules file ({len(rule_lines)} lines)" if rule_lines
                    else f"the retrieved context for {retrieval['n_questions']} questions"
                    if retrieval else "no context file"),
        "rounds": [f"{r['n']} {r['label']} ({r.get('context') or 'no context file'})"
                   for r in (verdict.get("rounds") or [])],
        "sql_statements": sum(
            (1 if q["gold_sql"] else 0) + sum(1 for s in q["base_sql"] if s)
            + sum(1 for s in q["ctx_sql"] if s) for q in questions),
        "row_previews": len(previews),
        "rows": sum(len(p["rows"]["gold"]) + len(p["rows"]["pred"]) for p in previews),
        "rule_lines": len(verdict.get("rule_lines") or []),
        "bq_spec": db.get("path") if db.get("kind") == "bigquery" else None,
    }


def write_bundle(workspace: str | pathlib.Path, out: str | None = None,
                 baseline: str | None = None, candidate: str | None = None,
                 include_rows: bool = True,
                 sign_key: str | None = None,
                 attestation_path: str | pathlib.Path | None = None) -> tuple[pathlib.Path, pathlib.Path]:
    workspace = pathlib.Path(workspace)
    verdict = collect(
        workspace,
        baseline,
        candidate,
        include_rows=include_rows,
        sign_key=sign_key,
        attestation_path=attestation_path,
    )
    html_path = pathlib.Path(out) if out else workspace / "verdict.html"
    json_path = html_path.with_suffix(".json")
    atomic_write_text(json_path, json.dumps(verdict, indent=1, default=str), mode=0o600, encoding="utf-8")
    atomic_write_text(html_path, render(verdict), mode=0o600, encoding="utf-8")
    return html_path, json_path
