# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Prompt-backend adapter implementing the `Runner` protocol (`PromptRunner`).

Allows `round`, `classes`, and `bisect` to evaluate any prompt-based backend
(`gemini_backend`, `echo_backend`, or a custom `(prompt: str) -> str` callable)
using the exact same `Runner` protocol as `CaApiRunner` and `CommandRunner`.
"""
from __future__ import annotations

from typing import Callable

from . import REFUSED, Arm, CostSheet, Prediction


def render_arm_schema_and_context(arm: Arm, base_schema: str = "") -> tuple[str, str]:
    """Render schema text and curated context text from an `Arm`."""
    schema_lines: list[str] = []
    if base_schema.strip():
        schema_lines.append(base_schema.strip())
    tables = sorted(
        set(arm.tables)
        | set(arm.table_descriptions)
        | set(arm.field_descriptions)
    )
    if not base_schema.strip() and tables:
        for table in tables:
            cols = arm.field_descriptions.get(table) or {}
            if cols:
                col_list = ", ".join(cols.keys())
                schema_lines.append(f"CREATE TABLE {table} ({col_list});")
            else:
                schema_lines.append(f"-- Table: {table}")

    ctx_parts: list[str] = []
    if arm.system_instruction.strip():
        ctx_parts.append(arm.system_instruction.strip())
    if arm.table_descriptions:
        lines = ["Table descriptions:"]
        for table in sorted(arm.table_descriptions):
            lines.append(f"- {table}: {arm.table_descriptions[table]}")
        ctx_parts.append("\n".join(lines))
    if arm.field_descriptions:
        lines = ["Column descriptions:"]
        for table in sorted(arm.field_descriptions):
            for col in sorted(arm.field_descriptions[table]):
                lines.append(f"- {table}.{col}: {arm.field_descriptions[table][col]}")
        ctx_parts.append("\n".join(lines))
    if arm.terms:
        lines = ["Glossary terms:"]
        for term in arm.terms:
            lines.append(f"- {term.name}: {term.definition}")
        ctx_parts.append("\n".join(lines))
    if arm.relationships:
        lines = ["Relationships:"]
        for rel in arm.relationships:
            lines.append(f"- {rel}")
        ctx_parts.append("\n".join(lines))
    if arm.examples:
        lines = ["Worked examples:"]
        for ex in arm.examples:
            lines.append(f"Question: {ex.question}\nSQL: {ex.sql}")
        ctx_parts.append("\n".join(lines))

    return "\n\n".join(schema_lines), "\n\n".join(ctx_parts)


class PromptRunner:
    """Adapter wrapping a prompt-completion callable as a `Runner`."""

    def __init__(
        self,
        backend: Callable[[str], str],
        *,
        dialect: str = "SQLite",
        schema: str = "",
        name: str = "prompt",
        usd_per_call: float | None = None,
    ):
        self.backend = backend
        self.dialect = dialect
        self.schema = schema
        self.name = name
        self.usd_per_call = usd_per_call
        self.retries = 0

    def cost_sheet(self, n_questions: int, n_arms: int, k: int) -> CostSheet:
        calls = n_questions * n_arms * k
        if self.usd_per_call is not None:
            return CostSheet(
                calls=calls,
                minutes_at_quota=0.0,
                usd_estimate=calls * self.usd_per_call,
                basis=f"supplied prompt runner rate, ${self.usd_per_call:.4f} per call",
            )
        if self.name == "echo":
            return CostSheet(
                calls=calls,
                minutes_at_quota=0.0,
                usd_estimate=0.0,
                basis="offline echo prompt runner (no API calls)",
            )
        return CostSheet(
            calls=calls,
            minutes_at_quota=0.0,
            usd_estimate=None,
            basis=f"prompt runner ({self.name}); billed by backend",
        )

    def answer(self, question_id: str, question: str, arm: Arm) -> Prediction:
        from ..generate import build_prompt, clean_sql

        schema_text, context_text = render_arm_schema_and_context(arm, self.schema)
        prompt = build_prompt(question, schema_text, context_text, dialect=self.dialect)
        try:
            raw = self.backend(prompt)
        except Exception as exc:  # noqa: BLE001
            return Prediction(
                question_id=question_id,
                arm_id=arm.arm_id,
                pred_sql=None,
                error_class="runner_error",
                note=str(exc)[:400],
            )
        sql = clean_sql(raw or "")
        if not sql:
            usage = getattr(self.backend, "usage", None)
            if isinstance(usage, dict) and usage.get("stopped_at_budget"):
                return Prediction(
                    question_id=question_id,
                    arm_id=arm.arm_id,
                    pred_sql=None,
                    error_class="budget_exceeded",
                    note="prompt backend stopped at budget limit",
                )
            return Prediction(
                question_id=question_id,
                arm_id=arm.arm_id,
                pred_sql=None,
                error_class=REFUSED,
                note="prompt backend returned no SQL",
            )
        return Prediction(
            question_id=question_id,
            arm_id=arm.arm_id,
            pred_sql=sql,
        )
