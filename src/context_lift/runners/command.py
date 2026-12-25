# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Subprocess runner for external, multi-turn, and MCP SQL agents.

An external agent (in any language, single-turn or multi-turn MCP tool loop)
receives one JSON object on stdin containing the question and the full Arm
context (never the gold SQL) and prints one JSON object on stdout:

    {
      "sql": "SELECT ...",           // or null when refusing / asking clarification
      "table": "orders",             // optional routed table (or "tables": [...])
      "turns": 3,                    // optional agent turn count
      "tool_calls": [...],           // optional list of tool invocations
      "clarification_asked": false,  // optional bool
      "cost_usd": 0.0125,            // optional per-question model/tool cost
      "refused": false,              // optional explicit refusal flag
      "error_class": null,           // optional error / refusal class ("REFUSED")
      "note": ""                     // optional explanation
    }

Backward compatibility:
- Legacy `{sql, table}` JSON responses parse identically, with multi-turn
  telemetry fields defaulting to zero/empty/None.
- Plain-text SQL stdout (including fenced ```sql blocks) also works.
- Refusals (`refused: true`, `abstained: true`, `error_class: "REFUSED"`, or
  structured JSON with `sql: null` / empty and no other error) produce
  `Prediction(pred_sql=None, error_class="REFUSED")` so downstream callers can
  separate refusals from syntax/execution errors.
"""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import signal
import subprocess
import threading
from collections.abc import Sequence
from typing import Any

from . import REFUSED, Arm, CostSheet, Prediction

# Safe minimal environment allowlist for child command runners so ambient API
# keys, signing secrets, cloud credentials, and CI tokens never leak by default.
_SAFE_ENV_KEYS = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "TERM",
    "TMPDIR",
    "TEMP",
    "TMP",
    "PWD",
    "SHELL",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "PYTHONHOME",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
})


def safe_subprocess_env(pass_env: Sequence[str] | None = None) -> dict[str, str]:
    """Return a minimal safe environment dict, forwarding only allowlisted + `pass_env` keys."""
    allowed = set(_SAFE_ENV_KEYS)
    if pass_env:
        for entry in pass_env:
            for item in str(entry).split(","):
                name = item.strip()
                if name:
                    allowed.add(name)
    out: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in allowed or k.startswith("LC_"):
            out[k] = v
    return out

_FENCE = re.compile(r"```[A-Za-z0-9_+-]*[ \t]*\r?\n(.*?)```", re.DOTALL)


def _strip_sql_fence(text: str) -> str:
    stripped = (text or "").strip()
    if not stripped:
        return ""
    match = _FENCE.search(stripped)
    if match:
        stripped = match.group(1).strip()
    return stripped


def _nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _optional_cost(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def _normalize_tool_calls(raw: Any) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if isinstance(item, dict):
            out.append(dict(item))
        elif isinstance(item, str) and item.strip():
            out.append({"name": item.strip()})
    return out


def _normalize_tables(data: dict) -> list[str]:
    tables: list[str] = []
    single = data.get("table")
    if isinstance(single, str) and single.strip():
        tables.append(single.strip())
    many = data.get("tables")
    if isinstance(many, list):
        for entry in many:
            name = str(entry or "").strip()
            if name and name not in tables:
                tables.append(name)
    resolved = data.get("tables_resolved")
    if isinstance(resolved, list):
        for entry in resolved:
            name = str(entry or "").strip()
            if name and name not in tables:
                tables.append(name)
    return tables


def parse_agent_response(raw: str, question_id: str, arm_id: str) -> Prediction:
    """Parse stdout from a command/MCP agent into a `Prediction`.

    Supports both legacy `{sql, table}` JSON (or bare SQL text) and the
    extended multi-turn/MCP JSON contract carrying `{sql, table, turns,
    tool_calls, clarification_asked, cost_usd, refused, error_class, note}`.
    """
    stripped = (raw or "").strip()
    if not stripped:
        return Prediction(
            question_id=question_id,
            arm_id=arm_id,
            pred_sql=None,
            error_class=REFUSED,
        )

    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, dict):
            raw_sql = data.get("sql")
            pred_sql = (
                _strip_sql_fence(raw_sql)
                if isinstance(raw_sql, str) and raw_sql.strip()
                else None
            )
            turns = _nonneg_int(data.get("turns"), 0)
            tool_calls = _normalize_tool_calls(data.get("tool_calls"))
            clarification_asked = bool(data.get("clarification_asked", False))
            cost_usd = _optional_cost(data.get("cost_usd"))
            retries = _nonneg_int(data.get("retries"), 0)
            tables_resolved = _normalize_tables(data)
            note = str(data.get("note") or "").strip()
            job_id = str(data["job_id"]).strip() if data.get("job_id") else None
            matched_example = (
                str(data["matched_example"]).strip()
                if data.get("matched_example")
                else None
            )
            citations = [
                str(c).strip()
                for c in (data.get("citations") or [])
                if str(c).strip()
            ] if isinstance(data.get("citations"), list) else []

            raw_err = data.get("error_class")
            error_class = str(raw_err).strip() if raw_err is not None and str(raw_err).strip() else None
            if error_class is not None and error_class.upper() == REFUSED:
                error_class = REFUSED

            explicit_refusal = bool(data.get("refused")) or bool(data.get("abstained"))
            if explicit_refusal:
                pred_sql = None
                if error_class is None:
                    error_class = REFUSED
            elif pred_sql is None and matched_example is None and error_class is None:
                error_class = REFUSED

            return Prediction(
                question_id=question_id,
                arm_id=arm_id,
                pred_sql=pred_sql,
                job_id=job_id,
                matched_example=matched_example,
                citations=citations,
                tables_resolved=tables_resolved,
                retries=retries,
                error_class=error_class,
                turns=turns,
                tool_calls=tool_calls,
                clarification_asked=clarification_asked,
                cost_usd=cost_usd,
                note=note,
            )

    sql = _strip_sql_fence(stripped)
    if not sql:
        return Prediction(
            question_id=question_id,
            arm_id=arm_id,
            pred_sql=None,
            error_class=REFUSED,
        )
    return Prediction(
        question_id=question_id,
        arm_id=arm_id,
        pred_sql=sql,
    )


def build_agent_payload(question_id: str, question: str, arm: Arm) -> dict[str, Any]:
    """Build the JSON request handed to an external agent on stdin.

    Carries only the question and the Arm context, never the gold SQL.
    """
    return {
        "id": question_id,
        "question": question,
        "arm_id": arm.arm_id,
        "arm_label": arm.label,
        "tables": list(arm.tables),
        "table_descriptions": dict(arm.table_descriptions),
        "field_descriptions": {t: dict(cols) for t, cols in arm.field_descriptions.items()},
        "table_synonyms": {t: list(syns) for t, syns in arm.table_synonyms.items()},
        "field_synonyms": {
            t: {c: list(syns) for c, syns in cols.items()}
            for t, cols in arm.field_synonyms.items()
        },
        "table_tags": {t: list(tags) for t, tags in arm.table_tags.items()},
        "field_tags": {
            t: {c: list(tags) for c, tags in cols.items()}
            for t, cols in arm.field_tags.items()
        },
        "terms": [{"name": t.name, "definition": t.definition} for t in arm.terms],
        "examples": [{"question": e.question, "sql": e.sql} for e in arm.examples],
        "relationships": list(arm.relationships),
        "system_instruction": arm.system_instruction,
    }


def _answer_clarification_from_arm(clarification: str, arm: Arm) -> str:
    """Answer an agent's clarification question strictly from the arm's context.

    Never sees gold_sql. Ranks lines from system_instruction, glossary terms,
    table/column descriptions, and relationships by lexical token overlap with
    the agent's clarification question.
    """
    tokens = {
        tok
        for tok in re.findall(r"[a-z0-9_]+", (clarification or "").lower())
        if len(tok) >= 3
    }
    candidates: list[tuple[int, str]] = []

    def _add(text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        words = set(re.findall(r"[a-z0-9_]+", cleaned.lower()))
        score = len(tokens & words) if tokens else 1
        candidates.append((score, cleaned))

    for term in arm.terms:
        _add(f"Term {term.name}: {term.definition}")
    for line in (arm.system_instruction or "").splitlines():
        if line.strip():
            _add(line.strip())
    for tbl, desc in sorted(arm.table_descriptions.items()):
        _add(f"Table {tbl}: {desc}")
    for tbl, cols in sorted(arm.field_descriptions.items()):
        for col, desc in sorted(cols.items()):
            _add(f"Column {tbl}.{col}: {desc}")
    for rel in arm.relationships:
        _add(f"Relationship: {rel}")

    if not candidates:
        return "No additional context is available beyond the arm schema."
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    matched = [text for score, text in candidates if score > 0][:6]
    if not matched:
        matched = [text for _, text in candidates[:4]]
    return "\n".join(matched)


class CommandRunner:
    """Runner executing an external command or MCP agent harness via argv (shell=False).

    Satisfies the runtime-checkable `Runner` protocol. Invokes the command with
    JSON on stdin and parses stdout with `parse_agent_response`. When
    `max_turns > 1` and the agent returns `clarification_asked: true` with
    `sql: null`, runs a bounded bidirectional clarification loop answered
    strictly from the arm's curated context (never gold SQL) or an external
    `--clarifier-cmd`.
    """

    def __init__(
        self,
        command: str | Sequence[str],
        *,
        timeout: float | None = 120.0,
        usd_per_call: float | None = None,
        name: str = "command",
        max_turns: int = 1,
        clarifier_cmd: str | Sequence[str] | None = None,
        pass_env: Sequence[str] | None = None,
    ):
        if isinstance(command, str):
            argv = shlex.split(command, posix=(os.name != "nt"))
        else:
            argv = [str(part) for part in command]
        if not argv:
            raise ValueError("command must not be empty")
        if clarifier_cmd is None:
            clarifier_argv: list[str] | None = None
        elif isinstance(clarifier_cmd, str):
            clarifier_argv = shlex.split(clarifier_cmd, posix=(os.name != "nt"))
        else:
            clarifier_argv = [str(part) for part in clarifier_cmd]
        self.argv = argv
        self.timeout = timeout
        self.usd_per_call = usd_per_call
        self.name = name
        self.max_turns = max(1, int(max_turns))
        self.clarifier_argv = clarifier_argv
        self.pass_env: tuple[str, ...] = tuple(str(x) for x in (pass_env or ()))
        self.retries = 0
        self._lock = threading.Lock()
        self.usage: dict[str, Any] = {
            "calls": 0,
            "failures": 0,
            "timeouts": 0,
            "refusals": 0,
            "total_turns": 0,
            "total_tool_calls": 0,
            "total_cost_usd": 0.0,
            "clarifications": 0,
        }

    def cost_sheet(self, n_questions: int, n_arms: int, k: int) -> CostSheet:
        calls = n_questions * n_arms * k
        if self.usd_per_call is None:
            return CostSheet(
                calls=calls,
                minutes_at_quota=0.0,
                usd_estimate=None,
                basis="external command runner; model and tool spend is billed by the command",
            )
        return CostSheet(
            calls=calls,
            minutes_at_quota=0.0,
            usd_estimate=calls * self.usd_per_call,
            basis=f"supplied command runner rate, ${self.usd_per_call:.4f} per call",
        )

    def _clarify(self, question_id: str, question: str, clarification_prompt: str, arm: Arm) -> str:
        if self.clarifier_argv:
            clar_payload = json.dumps({
                "id": question_id,
                "question": question,
                "clarification_question": clarification_prompt,
                "arm": build_agent_payload(question_id, question, arm),
            })
            try:
                done = subprocess.run(
                    self.clarifier_argv,
                    shell=False,
                    input=clar_payload,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=self.timeout,
                    env=safe_subprocess_env(self.pass_env),
                )
                if done.returncode == 0 and (done.stdout or "").strip():
                    return done.stdout.strip()
            except Exception:  # noqa: BLE001
                pass
        return _answer_clarification_from_arm(clarification_prompt, arm)

    def _invoke_once(self, payload_dict: dict[str, Any], question_id: str, arm: Arm) -> Prediction | None:
        from ..ingest import redact_pii

        with self._lock:
            self.usage["calls"] += 1
        use_pg = os.name != "nt"
        try:
            proc = subprocess.Popen(
                self.argv,
                shell=False,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=safe_subprocess_env(self.pass_env),
                start_new_session=use_pg,
            )
        except OSError as exc:
            with self._lock:
                self.usage["failures"] += 1
            return Prediction(
                question_id=question_id,
                arm_id=arm.arm_id,
                pred_sql=None,
                error_class="runner_error",
                note=redact_pii(f"{type(exc).__name__}: {exc}")[:400],
            )
        try:
            stdout, stderr = proc.communicate(
                input=json.dumps(payload_dict),
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired:
            if use_pg:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
            else:
                proc.kill()
            try:
                proc.communicate(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            with self._lock:
                self.usage["timeouts"] += 1
            return Prediction(
                question_id=question_id,
                arm_id=arm.arm_id,
                pred_sql=None,
                error_class="timeout",
                note=f"runner timed out after {self.timeout}s",
            )

        if proc.returncode != 0:
            with self._lock:
                self.usage["failures"] += 1
            return Prediction(
                question_id=question_id,
                arm_id=arm.arm_id,
                pred_sql=None,
                error_class="runner_error",
                note=redact_pii((stderr or "").strip())[:400],
            )
        return parse_agent_response(stdout or "", question_id, arm.arm_id)

    def answer(self, question_id: str, question: str, arm: Arm) -> Prediction:
        base_payload = build_agent_payload(question_id, question, arm)
        conversation: list[dict[str, str]] = []
        acc_tool_calls: list[dict] = []
        acc_cost: float | None = None
        acc_retries = 0
        asked_any_clarification = False
        total_turns = 0

        pred: Prediction | None = None
        for turn_idx in range(1, self.max_turns + 1):
            payload = dict(base_payload)
            if self.max_turns > 1:
                payload["turn"] = turn_idx
                payload["max_turns"] = self.max_turns
                if conversation:
                    payload["conversation"] = list(conversation)
                    payload["clarification_answer"] = conversation[-1]["content"]

            step = self._invoke_once(payload, question_id, arm)
            assert step is not None
            total_turns += step.turns if step.turns > 0 else 1
            acc_tool_calls.extend(step.tool_calls)
            acc_retries += step.retries
            if step.cost_usd is not None:
                acc_cost = (acc_cost or 0.0) + step.cost_usd
            if step.clarification_asked:
                asked_any_clarification = True

            pred = step
            if (
                step.pred_sql is None
                and step.clarification_asked
                and step.error_class not in ("timeout", "runner_error")
                and turn_idx < self.max_turns
            ):
                with self._lock:
                    self.usage["clarifications"] += 1
                clar_q = step.note or question
                conversation.append({"role": "assistant", "content": clar_q})
                clar_ans = self._clarify(question_id, question, clar_q, arm)
                conversation.append({"role": "user", "content": clar_ans})
                continue
            break

        assert pred is not None
        if self.max_turns > 1:
            pred = Prediction(
                question_id=pred.question_id,
                arm_id=pred.arm_id,
                pred_sql=pred.pred_sql,
                job_id=pred.job_id,
                matched_example=pred.matched_example,
                citations=pred.citations,
                tables_resolved=pred.tables_resolved,
                thought_chars=pred.thought_chars,
                retries=acc_retries,
                error_class=pred.error_class,
                raw_path=pred.raw_path,
                turns=total_turns,
                tool_calls=acc_tool_calls,
                clarification_asked=asked_any_clarification,
                cost_usd=acc_cost,
                note=pred.note,
            )

        with self._lock:
            self.retries += pred.retries
            self.usage["total_turns"] += pred.turns
            self.usage["total_tool_calls"] += len(pred.tool_calls)
            if pred.cost_usd is not None:
                self.usage["total_cost_usd"] += pred.cost_usd
            if pred.is_refusal:
                self.usage["refusals"] += 1
        return pred
