# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Curate a leak-checked bank of worked examples, the strongest context lever.

Retrieved worked examples (a similar question with its correct SQL) are what
production systems call verified queries, and on a 596-question enterprise
holdout they moved accuracy from 5.5% to 20.2% where every schema-shaped hint
stalled. The mechanically dangerous part is not retrieval, it is LEAKAGE:
benchmark and warehouse question sets contain near-duplicate "template twins",
and an example that is a twin of a scored question turns the measurement into
memorization.

So the bank is built in a loop: retrieve, run the same normalized-substring
check `leak` uses plus question-template twin detection, ban every pool entry
that carries a scored question's SQL shape or question template, and rebuild
until the check reports clean.

Sealed-holdout support: targets may be supplied as `(id, question)` pairs (or
an `id,question` CSV with no `gold_sql` column) so curators can route examples
for a sealed holdout without ever reading holdout SQL answers.
"""
from __future__ import annotations

import csv
import json
import pathlib
import re
from dataclasses import dataclass
from typing import Mapping, Sequence

from .leakage import check_leakage, normalize_question, normalize_sql

_STOP_WORDS = frozenset(
    "the a of for in on and or to with by all each what which list show give "
    "provide is are was were how many much per their its".split()
)

_QUOTED_LIT = re.compile(r"'[^']*'|\"[^\"]*\"")
_NUMBER_LIT = re.compile(r"\b\d+(?:\.\d+)?\b")
_PUNCTUATION = re.compile(r"[^\w\s?]")
_WHITESPACE = re.compile(r"\s+")
_MIN_TEMPLATE_WORDS = 3


def question_words(text: str) -> set[str]:
    """Content words, crudely stemmed (trailing s dropped) for overlap scoring."""
    words = set()
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word in _STOP_WORDS:
            continue
        words.add(word[:-1] if len(word) > 3 and word.endswith("s") else word)
    return words


def normalize_question_template(question: str) -> str:
    """Question reduced to its template: quoted values and numbers masked to '?'."""
    masked = _QUOTED_LIT.sub(" ? ", question or "")
    masked = _NUMBER_LIT.sub(" ? ", masked)
    masked = _PUNCTUATION.sub(" ", masked.lower())
    return _WHITESPACE.sub(" ", masked).strip()


def _template_word_count(template: str) -> int:
    return sum(1 for tok in template.split() if tok != "?")


def load_targets(path: str | pathlib.Path) -> list[tuple[str, str, str]]:
    """Load target rows from CSV; `gold_sql` is optional for sealed holdouts.

    Accepts both sealed `id,question` CSVs (returning empty string for
    `gold_sql`) and legacy `id,question,gold_sql` CSVs.
    """
    csv_path = pathlib.Path(path)
    with open(csv_path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fields = set(reader.fieldnames or [])
        if "id" not in fields or "question" not in fields:
            raise ValueError(
                f"{csv_path}: expected CSV columns 'id' and 'question' "
                f"(optional 'gold_sql'), got {sorted(fields)}"
            )
        rows: list[tuple[str, str, str]] = []
        for row in reader:
            qid = (row.get("id") or "").strip()
            question = (row.get("question") or "").strip()
            gold_sql = (row.get("gold_sql") or "").strip()
            if qid and question:
                rows.append((qid, question, gold_sql))
    return rows


def load_pool(path: str | pathlib.Path) -> list[tuple[str, str, str]]:
    """Load pool rows from CSV; requires `id`, `question`, and `gold_sql`."""
    csv_path = pathlib.Path(path)
    with open(csv_path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fields = set(reader.fieldnames or [])
        required = {"id", "question", "gold_sql"}
        if not required.issubset(fields):
            raise ValueError(
                f"{csv_path}: pool CSV must contain columns {sorted(required)}, "
                f"got {sorted(fields)}"
            )
        rows: list[tuple[str, str, str]] = []
        for row in reader:
            qid = (row.get("id") or "").strip()
            question = (row.get("question") or "").strip()
            gold_sql = (row.get("gold_sql") or "").strip()
            if qid and question and gold_sql:
                rows.append((qid, question, gold_sql))
    return rows


def _normalize_target(
    row: Sequence[str | None] | Mapping[str, str | None],
) -> tuple[str, str, str]:
    """Normalize a target given as (id, question), (id, question, gold_sql), or dict."""
    if isinstance(row, Mapping):
        return (
            str(row["id"]).strip(),
            str(row["question"]).strip(),
            str(row.get("gold_sql") or "").strip(),
        )
    if len(row) == 2:
        return (str(row[0]).strip(), str(row[1]).strip(), "")
    if len(row) == 3:
        return (str(row[0]).strip(), str(row[1]).strip(), str(row[2] or "").strip())
    raise ValueError(
        f"target row must have 2 or 3 fields (id, question[, gold_sql]); got {len(row)}"
    )


@dataclass(frozen=True)
class ExampleBank:
    """Per-question example blocks, plus the audit trail of how they got clean.

    `contexts` maps a target question id to its examples text, which is the
    exact shape `generate` consumes per question. `banned_ids` are pool entries
    removed because they carried a target question's SQL shape or question
    template; the count is part of the result on purpose, so "0 banned" and
    "46 banned" read differently.
    """

    contexts: dict[str, str]
    banned_ids: tuple[str, ...]
    iterations: int
    sealed_targets: bool = False

    def summary(self) -> str:
        sizes = [len(v) for v in self.contexts.values()]
        empty = sum(1 for v in self.contexts.values() if "\nQ:" not in v)
        mode_note = (
            " (sealed targets: question-only twin check, gold SQL not read)"
            if self.sealed_targets
            else ""
        )
        lines = [
            f"example bank for {len(self.contexts)} questions "
            f"(avg {sum(sizes) // max(1, len(sizes)):,} chars){mode_note}",
            f"  leak-checked clean after {self.iterations} build(s); "
            f"banned {len(self.banned_ids)} template twins from the pool",
        ]
        if empty:
            lines.append(
                f"  WARNING: {empty} of {len(self.contexts)} questions got NO "
                "examples: the pool is too small or too close to the targets "
                "(pool == targets always ends here because a question may never "
                "be its own example)"
            )
        return "\n".join(lines)


def build_example_bank(
    pool: Sequence[tuple[str, str, str]],
    targets: Sequence[Sequence[str | None] | Mapping[str, str | None]],
    per_question: int = 3,
    max_example_sql_chars: int = 1200,
    max_iterations: int = 10,
) -> ExampleBank:
    """Build worked-example context for each target question, leak-checked.

    Args:
        pool: (id, question, gold_sql) rows examples MAY come from (the curate
            split, a verified-query repository, or mined history).
        targets: target rows that will be SCORED, accepted as `(id, question)`
            pairs for sealed holdouts (no `gold_sql` required), `(id, question,
            gold_sql)` triples, or dicts with `id`, `question`, and optional
            `gold_sql`.
        per_question: examples retrieved per target, by word overlap.
        max_example_sql_chars: long golds teach little per token; skip them.
        max_iterations: safety bound on the ban-and-rebuild loop.

    Raises:
        RuntimeError: if the bank still leaks after max_iterations. A pool
            that is nearly all twins of the targets cannot make a clean bank,
            and silently returning a leaky one would be worse than failing.
    """
    norm_targets = [_normalize_target(t) for t in targets]
    sealed_targets = bool(norm_targets) and all(not t[2] for t in norm_targets)

    banned: set[str] = set()
    target_ids = {t[0] for t in norm_targets}
    target_templates = {
        t[0]: normalize_question_template(t[1]) for t in norm_targets
    }
    target_norms = {t[0]: normalize_question(t[1]) for t in norm_targets}

    for iteration in range(1, max_iterations + 1):
        eligible = [
            row for row in pool
            if row[0] not in banned
            and row[0] not in target_ids
            and len(row[2]) <= max_example_sql_chars
        ]
        pool_words = {row[0]: question_words(row[1]) for row in eligible}
        by_id = {row[0]: row for row in eligible}

        contexts: dict[str, str] = {}
        used: dict[str, list[str]] = {}
        for target_id, target_question, _gold in norm_targets:
            overlap = question_words(target_question)
            picked = sorted(
                pool_words, key=lambda pid: -len(overlap & pool_words[pid])
            )[:per_question]
            used[target_id] = picked
            block = [
                "VERIFIED EXAMPLES (similar questions on this database, "
                "with correct SQL):"
            ]
            for pid in picked:
                _pid, example_question, example_sql = by_id[pid]
                block.append(f"\nQ: {example_question}\nSQL: {example_sql}")
            contexts[target_id] = "\n".join(block)

        bundle = "\n\n".join(contexts.values())
        report = check_leakage(norm_targets, bundle)

        # Question-template twin check: works even when target gold_sql is
        # sealed and absent, banning pool entries that differ from a target
        # question only by literals or numbers.
        all_used = {pid for picks in used.values() for pid in picks}
        question_twins: set[str] = set()
        for pid in all_used:
            p_question = by_id[pid][1]
            p_template = normalize_question_template(p_question)
            p_norm = normalize_question(p_question)
            for tid, t_template in target_templates.items():
                if (
                    t_template
                    and _template_word_count(t_template) >= _MIN_TEMPLATE_WORDS
                    and p_template == t_template
                ):
                    question_twins.add(pid)
                    break
                t_norm = target_norms[tid]
                if t_norm and len(t_norm.split()) >= 5 and (
                    t_norm in p_norm or p_norm in t_norm
                ):
                    question_twins.add(pid)
                    break

        if report.clean and not question_twins:
            return ExampleBank(
                contexts=contexts,
                banned_ids=tuple(sorted(banned)),
                iterations=iteration,
                sealed_targets=sealed_targets,
            )

        # Ban every pool entry whose SQL carries a leaked target's shape or
        # whose question is a template twin; if a leak came through question
        # text instead, ban the examples that were retrieved for it.
        newly: set[str] = set(question_twins)
        for leaked_id in report.leaked_ids:
            leaked_gold = next(t[2] for t in norm_targets if t[0] == leaked_id)
            shape = normalize_sql(leaked_gold)
            for pid in all_used:
                if shape and shape in normalize_sql(by_id[pid][2]):
                    newly.add(pid)
        if not newly:
            for leaked_id in report.leaked_ids:
                newly.update(used.get(leaked_id, []))
        banned |= newly

    raise RuntimeError(
        f"example bank still leaks after {max_iterations} iterations; "
        f"banned {len(banned)} pool entries and leaks remain. The pool is "
        "too close to the scored questions to make a clean bank"
    )


def curate_examples(
    pool_path: str | pathlib.Path,
    targets_path: str | pathlib.Path,
    *,
    per_question: int = 3,
    max_example_sql_chars: int = 1200,
    max_iterations: int = 10,
) -> ExampleBank:
    """Build a leak-checked example bank directly from pool and target CSV files.

    `targets_path` may contain only `id,question` (sealed holdout) or
    `id,question,gold_sql`.
    """
    pool = load_pool(pool_path)
    targets = load_targets(targets_path)
    return build_example_bank(
        pool,
        targets,
        per_question=per_question,
        max_example_sql_chars=max_example_sql_chars,
        max_iterations=max_iterations,
    )


def save_bank(bank: ExampleBank, path: str | pathlib.Path) -> pathlib.Path:
    """Write the bank as {question_id: examples_text} JSON for `generate`."""
    path = pathlib.Path(path)
    path.write_text(json.dumps(bank.contexts, indent=0))
    return path
