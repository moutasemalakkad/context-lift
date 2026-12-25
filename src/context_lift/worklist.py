# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Which context item to look at first, and why.

A round gives one number for a whole arm. On a customer estate that number is
usually UNDERPOWERED, because a 30-question holdout cannot show a lift under
about 25 points. The item grain is what is left, and it is not a score: it is
a ranked list of leads, each with the evidence beside it so a person can
disagree.

Every field here is countable from a finished round. None of them is a
p-value, and none of them should be read as one. At the set sizes a real
estate produces, no per-item test has the power to say anything, so this
orders what to read rather than deciding what is true.

    cited          the item was named in an answer's citations
    fixed, broke   the item's arm got that question right, or wrong, where
                   the other arm did the opposite
    lookups        the answer was a stored example run as written, not
                   text-to-SQL, so it says nothing about writing SQL
    memorised      the item repeats a scored question's own literals

The strongest signal is the cheapest: a citable item cited by nothing, in a
round where the runner emits citations, is an item nobody needed. An item cited
on every question that broke is the first thing to read. Items the runner cannot
cite (such as `rules/*.md` system instructions, or any run where the runner
emits no per-item citations) are never labeled "cited 0" or recommended for
deletion; they are labeled honestly as uncitable by the runner so they are
evaluated via `classes` or `bisect`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# A citation names its source with a kind and an id, as the parser writes it:
# `term:glossary_completed_order`, `example:ex_q0`.
# Notice that runners only emit term, example, and uri citations; system
# instruction rule files (`rules/*.md`) are never emitted here.
_CITATION = re.compile(r"^(?P<kind>term|example|uri):(?P<id>.*)$")

_UNCITABLE_KINDS = frozenset({
    "rule",
    "rules",
    "rules file",
    "rule file",
    "instruction",
    "instructions",
    "system_instruction",
    "system instruction",
})

UNCITABLE_LABEL = "uncitable by runner: measure via classes/bisect"

# A literal a question and an item share. Numbers under three digits and short
# words are not evidence: "1" and "the" appear everywhere.
_LITERAL = re.compile(r"'([^']{2,})'|\b(\d{3,})\b")


def is_citable_item(name: str, kind: str) -> bool:
    """False for rule files and system instructions that runners cannot cite."""
    norm_kind = (kind or "").strip().lower()
    if norm_kind in _UNCITABLE_KINDS:
        return False
    norm_name = (name or "").strip().lower().replace("\\", "/")
    if norm_name.endswith(".md") or norm_name.startswith("rules/") or "/rules/" in norm_name:
        return False
    return True


@dataclass
class Item:
    """One context item, with everything counted about it in one round."""

    name: str
    kind: str = ""
    cited: int = 0
    fixed: int = 0
    broke: int = 0
    lookups: int = 0
    memorised: bool = False
    written_from: int = 0
    citable: bool = True

    def __post_init__(self) -> None:
        if self.citable and not is_citable_item(self.name, self.kind):
            self.citable = False

    @property
    def rank(self) -> tuple:
        """Sort key: what to read first, worst news at the top.

        An item that broke something outranks everything, however much else it
        did. Then a citable item that was never cited at all, because a written
        citable item nobody's answer referred to is either invisible to the
        model or not needed. Uncitable rule files are not penalized as uncited.
        Then the rest by how much they moved.
        """
        citable_and_uncited = self.citable and self.cited == 0
        return (-self.broke, not citable_and_uncited, -self.fixed, self.name)

    def line(
        self,
        citations_recorded: bool = True,
        citations_emitted: bool = True,
    ) -> str:
        parts = [f"{self.kind or 'item'} {self.name}"]
        if not citations_recorded:
            parts.append("citations not recorded")
        elif not citations_emitted or (not self.citable and self.cited == 0):
            parts.append(UNCITABLE_LABEL)
        else:
            parts.append(f"cited {self.cited}")
        if self.fixed or self.broke:
            parts.append(f"fixed {self.fixed} broke {self.broke}")
        if self.lookups:
            parts.append(f"{self.lookups} answered by a stored example, not written")
        if self.memorised:
            parts.append("repeats a scored question's own values")
        if self.written_from:
            parts.append(f"written from {self.written_from} question(s)")
        return "  " + ", ".join(parts)


@dataclass
class Worklist:
    """The items of one round, ranked, with the counts that ranked them."""

    items: list[Item] = field(default_factory=list)
    scored_questions: int = 0
    # False when the run carried no citations column at all. "nobody cited
    # this item" and "nobody recorded citations" are different claims, and a
    # worklist that prints the first when it means the second sends a person
    # to delete context that was working.
    citations_recorded: bool = True
    # False when the citations column existed on the CSV but every row was
    # empty (the runner does not emit per-item citations at all).
    citations_emitted: bool = True

    def ranked(self) -> list[Item]:
        return sorted(self.items, key=lambda item: item.rank)

    def uncited(self) -> list[Item]:
        """Citable items no answer referred to. The cheapest thing to prune.

        Empty when the run recorded no citations or the runner emitted no
        per-item citations at all, and always excludes uncitable items such as
        `rules/*.md` system instructions.
        """
        if not self.citations_recorded or not self.citations_emitted:
            return []
        return [
            item for item in self.ranked()
            if item.citable and item.cited == 0
        ]

    def uncitable(self) -> list[Item]:
        """Items the runner cannot cite (rule files, or all items on an uncitable runner)."""
        if not self.citations_recorded or not self.citations_emitted:
            return list(self.ranked())
        return [
            item for item in self.ranked()
            if not item.citable and item.cited == 0
        ]

    def text(self) -> str:
        if not self.items:
            return "no context items in this arm, so there is nothing to rank"
        lines = [f"worklist: {len(self.items)} item(s) over "
                 f"{self.scored_questions} scored question(s)"]
        if not self.citations_recorded:
            lines.append("  this run recorded no citations, so nothing below "
                         "is known to be cited or uncited. Re-run the round to "
                         "collect them.")
        elif not self.citations_emitted:
            lines.append(f"  this runner provided no per-item citations; items "
                         f"below are {UNCITABLE_LABEL}.")
        lines += [
            item.line(self.citations_recorded, self.citations_emitted)
            for item in self.ranked()
        ]
        uncited = self.uncited()
        if uncited:
            lines.append("")
            lines.append(
                f"{len(uncited)} citable item(s) were never cited. An item no "
                "answer referred to either did not reach the model or was not "
                "needed; removing one and re-running is the cheapest test there is.")
        if self.citations_recorded and self.citations_emitted:
            uncitable = self.uncitable()
            if uncitable:
                lines.append("")
                lines.append(
                    f"{len(uncitable)} item(s) are {UNCITABLE_LABEL}.")
        lines.append("")
        lines.append("These are leads, not results. At this many questions no "
                     "per-item test has the power to decide anything, so this "
                     "orders what to read.")
        return "\n".join(lines)


def _literals(text: str) -> set[str]:
    return {a or b for a, b in _LITERAL.findall(text or "")}


def build(rows: list[dict], items: list[tuple[str, str, str]],
          written_from: dict[str, int] | None = None) -> Worklist:
    """The worklist for one round.

    `rows` is what `round --run-out` wrote: one per (question, arm), carrying
    `correct` and the answer's `citations`.

    `items` is (name, kind, text) for everything the treatment arm carried: a
    term, a worked example, a rule line. The text is read only to spot an item
    that repeats a scored question's own values.

    Fixed and broke are counted per item from the questions it was cited on:
    an item cited on a question the treatment got right and the control got
    wrong is credited with the fix. That is a lead and not a cause. Two items
    cited on the same question both get the credit, because nothing here can
    say which of them did the work.
    """
    # Group by base question id (stripping `#repN` when K > 1) so repeated runs
    # of one question never inflate scored_questions or per-item fixed/broke counts.
    by_base: dict[str, dict[str, dict[str, dict]]] = {}
    for row in rows:
        raw_id = str(row["id"])
        base_id = raw_id.split("#", 1)[0]
        by_base.setdefault(base_id, {}).setdefault(raw_id, {})[row["arm"]] = row

    counted = {
        name: Item(
            name=name,
            kind=kind,
            written_from=(written_from or {}).get(name, 0),
            citable=is_citable_item(name, kind),
        )
        for name, kind, _text in items
    }
    text_of = {name: text for name, _kind, text in items}

    scored = 0
    for _base_id, reps in by_base.items():
        paired_reps: list[tuple[bool, bool, dict]] = []
        for arms in reps.values():
            control, treatment = arms.get("control"), arms.get("treatment")
            if not control or not treatment:
                continue
            was = _as_bool(control.get("correct"))
            now = _as_bool(treatment.get("correct"))
            if was is None or now is None:
                continue
            paired_reps.append((was, now, treatment))
        if not paired_reps:
            continue
        scored += 1
        ctrl_rate = sum(1 for w, _n, _t in paired_reps if w) / len(paired_reps)
        trmt_rate = sum(1 for _w, n, _t in paired_reps if n) / len(paired_reps)
        lookup_any = any(bool((t.get("matched_example") or "").strip()) for _w, _n, t in paired_reps)
        cited_union: set[str] = set()
        for _w, _n, t in paired_reps:
            cited_union.update(_cited_names(t.get("citations")))
        for cited in sorted(cited_union):
            item = counted.get(cited)
            if item is None:
                continue
            item.cited += 1
            if lookup_any:
                item.lookups += 1
            elif trmt_rate > ctrl_rate:
                item.fixed += 1
            elif trmt_rate < ctrl_rate:
                item.broke += 1

    # An item that repeats a scored question's own values may be fitted to it
    # rather than saying anything general. Printed beside every count so a
    # lift is read with it, never instead of it.
    question_literals: set[str] = set()
    for reps in by_base.values():
        for arms in reps.values():
            for row in arms.values():
                question_literals |= _literals(row.get("gold_sql"))
                break
            break
    for name, item in counted.items():
        shared = _literals(text_of.get(name, "")) & question_literals
        item.memorised = bool(shared)

    citations_recorded = any("citations" in row for row in rows)
    citations_emitted = any(bool(_cited_names(row.get("citations"))) for row in rows)
    return Worklist(
        items=list(counted.values()),
        scored_questions=scored,
        citations_recorded=citations_recorded,
        citations_emitted=citations_emitted,
    )


def _as_bool(value) -> bool | None:
    """`correct` as written to CSV: '' means excluded, not wrong."""
    if isinstance(value, bool):
        return value
    text = str(value or "").strip()
    if text in ("True", "true", "1"):
        return True
    if text in ("False", "false", "0"):
        return False
    return None


def _cited_names(citations) -> list[str]:
    """The item names in one answer's citations, however they were stored."""
    if isinstance(citations, str):
        parts = [c for c in citations.split(";") if c.strip()]
    else:
        parts = list(citations or [])
    names = []
    for part in parts:
        match = _CITATION.match(part.strip())
        names.append(match.group("id") if match else part.strip())
    return names
