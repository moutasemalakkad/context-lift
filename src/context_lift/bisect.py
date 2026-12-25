# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Which of the rules broke that question? Halve the set, do not serialise.

Five rules go in with one round, the safety line says two held-out questions
broke, and somebody has to say WHICH rule did it. The naive answer is one rule
per round, and it is wrong twice: it costs about five times the answers, and a
single rule moves accuracy so little that a customer-size gold set returns five
UNDERPOWERED verdicts instead of one usable round.

    one rule per round   5 rounds x 36 questions x 2 arms = 360 answers
    five rules + bisect  72 + 6                           =  78 answers

The 100-question refusal on item-level leave-one-out (`classes.ITEM_LOO_MINIMUM`)
does not apply here, and the reason is worth stating because it looks like it
should. Item LOO is refused because it measures a LIFT, and a lift is a claim
about questions nobody has seen, so it needs statistics. "Which rule broke
q014" is a COUNT about one question that already broke. It needs q014 and a
few arms, not a hundred questions, the same distinction the safety line rests
on.

WHAT A RULE IS HERE. One line beginning `- ` inside a rules file. Anything
else in the file (a heading, a paragraph of prose) travels with every arm
and is never blamed, because it is not a candidate. So a prose sentence that
breaks a question is invisible to this. Stated rather than hidden: a tool with
a blind spot nobody mentions is worse than one with a blind spot in its
docstring.

THE SEARCH ALWAYS TESTS THE LEFT HALF. If the question still breaks with only
the left half, the cause is in the left half; if it stops breaking, the cause
is in the right. That needs no arm for the full set, because the round that
just ran IS the full set and already reported the break.

THREE HONEST ENDINGS:
1. Confirmed culprit: tested on its own and (when `verify_removal=True`)
   removing it from the full rule set fixes the break.
2. Interaction / non-monotonicity: no single rule reproduces the break on its
   own, OR removing the candidate from the full set still reproduces the break
   (masking / rescue interaction or multiple culprits). Reported as an
   interaction instead of blaming an innocent rule.
3. Flaky / baseline failure (when `check_empty=True`): the question fails even
   with zero rules in context, so no rule can be blamed.
"""
from __future__ import annotations

import copy
import math
import pathlib
import re
from dataclasses import dataclass, field

# Default repetitions per bisect step when invoking a Runner. Single-shot
# evaluations are flaky even at temperature 0, so runner-backed bisects default
# to 3 repetitions and grade each split step by strict majority vote.
DEFAULT_REPS = 3


@dataclass(frozen=True)
class Rule:
    """One candidate line, and where it came from."""

    file: str
    line: int
    text: str

    @property
    def key(self) -> str:
        """`file:line`, which is also what a person greps for."""
        return f"{self.file}:{self.line}"


def rules_in(spec) -> list[Rule]:
    """Every `- ` line in the spec's rules files, in the order they reach the
    model.

    The order matters and is not alphabetical by accident: `spec.rules` is
    already in tier order, broadest first, because that is the order
    `system_instruction` concatenates them in and therefore the order the
    precedence sentence resolves.
    """
    found = []
    for name, body in spec.rules:
        for number, line in enumerate((body or "").splitlines(), 1):
            if line.strip().startswith("- "):
                found.append(Rule(file=name, line=number, text=line.strip()))
    return found


def spec_with(spec, keep: set[str]):
    """A copy of the spec carrying only the rule lines in `keep`.

    Non-rule lines are kept in every arm. They are not candidates, so
    dropping them would change the context for a reason the search is not
    testing, and any result would then be about two changes at once.

    A rules file left with nothing but its heading is dropped, because
    `system_instruction` skips a body that strips to empty and an arm
    carrying an empty heading would hash differently for no reason a reader
    could see.
    """
    narrowed = copy.deepcopy(spec)
    rebuilt = []
    for name, body in spec.rules:
        lines = []
        for number, line in enumerate((body or "").splitlines(), 1):
            if not line.strip().startswith("- "):
                lines.append(line)
            elif f"{name}:{number}" in keep:
                lines.append(line)
        text = "\n".join(lines)
        if text.strip():
            rebuilt.append((name, text))
    narrowed.rules = rebuilt
    return narrowed


def arms_needed(count: int) -> int:
    """How many arms the narrowing takes for `count` candidate rules.

    `ceil(log2(n))`, and 0 for a single rule because there is nothing to
    narrow: with one candidate the round already named it.
    """
    return 0 if count <= 1 else math.ceil(math.log2(count))


def report_pass_counts(
    report,
    question_id: str | None = None,
    *,
    adjusted: bool = False,
) -> tuple[int, int]:
    """Return `(passed, scored)` for `question_id` from an `EvalReport`.

    Reads `report.results` (`list[QuestionResult]`), eliminating the broken
    `scored.per_question` access that raised `AttributeError` on `EvalReport`.
    Excluded entries (`execution_correct is None`) are omitted from `scored`.
    """
    from .round import REPEAT_MARKER

    entries = report.results if hasattr(report, "results") else list(report)
    attr = "adjusted_correct" if adjusted else "execution_correct"
    passed = 0
    scored = 0
    for entry in entries:
        if isinstance(entry, dict):
            raw_id = str(entry.get("id") or "")
            verdict = entry.get(attr)
        else:
            raw_id = str(getattr(entry, "id", "") or "")
            verdict = getattr(entry, attr, None)
        base_id = raw_id.split(REPEAT_MARKER)[0]
        if question_id is not None and base_id != question_id:
            continue
        if verdict is None:
            continue
        scored += 1
        if bool(verdict):
            passed += 1
    return passed, scored


def report_reproduces_break(
    report,
    question_id: str | None = None,
    *,
    adjusted: bool = False,
) -> bool:
    """Return True when `report` shows `question_id` failed a strict majority
    of scored repetitions (i.e. the break still reproduces).

    Requires strictly more failures than passes (`failed > passed`) so an exact
    50/50 split on even `k` (e.g. 1/2 or 2/4) is not asymmetrically convicted
    as a deterministic break. Returns False when no scored rows exist for
    `question_id` (e.g. all repetitions were excluded or answered by
    stored-example lookups).
    """
    passed, scored = report_pass_counts(report, question_id, adjusted=adjusted)
    if scored == 0:
        return False
    failed = scored - passed
    return failed > passed


def make_reproduces(
    gold,
    spec,
    runner,
    executor,
    *,
    tables: list[str] | None = None,
    model: str = "LATEST_GA_MODEL",
    k: int = DEFAULT_REPS,
    extra_columns: str = "reject",
    adjusted: bool = False,
    build_arm_fn=None,
    on_step=None,
    budget_state: dict | None = None,
):
    """Build a runner-agnostic `reproduces(subset) -> bool` callback for `find`.

    Works with any `Runner` implementing `answer(question_id, question, arm)`
    (or any callable with that signature), defaults to `k >= 3` repetitions per
    step, excludes stored-example lookups from SQL scoring, and grades the
    returned `EvalReport` by strict majority via `report_reproduces_break`.
    `budget_state` is the same dict `round._ask_arm` reads, so a CLI budget
    stops the search before the call that would cross it.
    """
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")

    from .export import build_arms
    from .harness import evaluate
    from .round import _ask_arm

    ask = runner.answer if hasattr(runner, "answer") else runner

    def reproduces(subset: list[Rule]) -> bool:
        narrowed = spec_with(spec, {rule.key for rule in subset})
        if build_arm_fn is not None:
            arm = build_arm_fn(narrowed)
        else:
            _control, arm = build_arms(narrowed, tables, model)
        answers: dict = {}
        rows = _ask_arm([gold], arm, ask, k, answers=answers,
                        budget_state=budget_state)
        # Stored-example lookups execute a cached query rather than generated
        # SQL; exclude them from text-to-SQL grading just as round.py does.
        scored_rows = [
            row for row in rows
            if not str((answers.get((arm.arm_id, row[0])) or {}).get("matched_example") or "").strip()
        ]
        err_classes = {
            row[0]: str((answers.get((arm.arm_id, row[0])) or {}).get("error_class") or "")
            for row in scored_rows
            if (answers.get((arm.arm_id, row[0])) or {}).get("error_class")
        }
        err_details = {
            row[0]: str((answers.get((arm.arm_id, row[0])) or {}).get("note") or "")
            for row in scored_rows
            if (answers.get((arm.arm_id, row[0])) or {}).get("note")
        }
        scored = evaluate(
            executor,
            scored_rows,
            extra_columns=extra_columns,
            error_classes=err_classes or None,
            error_details=err_details or None,
        )
        reproduced = report_reproduces_break(scored, gold.id, adjusted=adjusted)
        if on_step is not None:
            on_step(subset, arm, scored, reproduced)
        return reproduced

    return reproduces


@dataclass
class Result:
    """What the search found, and how sure it is.

    `culprit` is None when no single rule reproduced the break on its own or
    when a non-monotonic interaction / multiple-culprit condition was detected.
    """

    question: str
    culprit: Rule | None = None
    confirmed: bool = False
    arms: int = 0
    trail: list[tuple[int, bool]] = field(default_factory=list)
    note: str = ""
    non_monotonic: bool = False
    suspect: Rule | None = None

    def line(self) -> str:
        if self.culprit is None:
            return (f"  {self.question}: no single rule reproduces it in "
                    f"{self.arms} arm(s). {self.note}")
        word = "breaks" if self.confirmed else "is suspected of breaking"
        return (f"  {self.culprit.key} {word} {self.question}"
                f"   ({self.arms} arm(s))\n"
                f"      {self.culprit.text}")


def find(
    question: str,
    rules: list[Rule],
    reproduces,
    *,
    step_reps: int = 1,
    verify_removal: bool = False,
    check_empty: bool = False,
) -> Result:
    """Narrow to the rule that breaks `question`.

    Args:
        question: question id being bisected.
        rules: candidate rule lines in tier order.
        reproduces: callback `(subset: list[Rule]) -> bool` returning True when
            the question is still wrong with only `subset` in context.
        step_reps: repetitions per split step aggregated by strict majority
            (pass >= 3 when `reproduces` itself is a single noisy draw).
        verify_removal: when True and `len(rules) > 1`, confirm that removing
            the candidate from the full rule set fixes the break. If removing
            it still reproduces the break, report a non-monotonic interaction
            or multiple culprits instead of falsely blaming an innocent rule.
        check_empty: when True, check that the empty rule set `[]` does not
            already fail before blaming any rule.
    """
    if step_reps < 1:
        raise ValueError(f"step_reps must be at least 1, got {step_reps}")

    def _vote(subset: list[Rule]) -> bool:
        if step_reps == 1:
            return bool(reproduces(subset))
        votes = [bool(reproduces(subset)) for _ in range(step_reps)]
        return sum(votes) * 2 > step_reps

    result = Result(question=question)
    if not rules:
        result.note = "the spec carries no rule lines to blame"
        return result

    if check_empty:
        result.arms += 1
        empty_breaks = _vote([])
        result.trail.append((0, empty_breaks))
        if empty_breaks:
            result.non_monotonic = True
            result.note = (
                "the question already fails with no rules in context "
                "(flaky or baseline failure), so no rule can be blamed"
            )
            return result

    candidates = list(rules)
    # True only while the current candidate set has been SEEN to reproduce the
    # break. The full set starts True on the round's own evidence, which saves
    # an arm and makes the count log2 rather than log2 + 1.
    observed = True

    while len(candidates) > 1:
        middle = len(candidates) // 2
        left, right = candidates[:middle], candidates[middle:]
        result.arms += 1
        if _vote(left):
            candidates, observed = left, True
        else:
            # The break is in the right half BY ELIMINATION, which is weaker
            # than having watched it happen. Tracked so the ending confirms it.
            candidates, observed = right, False
        result.trail.append((len(candidates), observed))

    only = candidates[0]
    if not observed:
        # One more arm, because "confirmed, not suspected" is the whole point.
        result.arms += 1
        observed = _vote([only])
        result.trail.append((1, observed))

    if not observed:
        result.non_monotonic = True
        result.note = (
            "the rules interact: the question breaks with all of them "
            "and with neither half alone, so no single line is the "
            "cause. Read them together"
        )
        return result

    if verify_removal and len(rules) > 1:
        complement = [r for r in rules if r != only]
        result.arms += 1
        still_breaks = _vote(complement)
        result.trail.append((len(complement), still_breaks))
        if still_breaks:
            result.non_monotonic = True
            result.suspect = only
            result.note = (
                f"non-monotonic interaction or multiple culprits: {only.key} "
                "reproduced the break alone, but removing it from the full "
                "rule set still reproduced the break, so no single rule is blamed"
            )
            return result

    result.culprit, result.confirmed = only, True
    return result


def bisect_question(
    gold,
    spec,
    runner,
    executor,
    *,
    tables: list[str] | None = None,
    model: str = "LATEST_GA_MODEL",
    k: int = DEFAULT_REPS,
    verify_removal: bool = True,
    check_empty: bool = True,
    extra_columns: str = "reject",
    adjusted: bool = False,
    build_arm_fn=None,
    on_step=None,
    budget_state: dict | None = None,
) -> Result:
    """End-to-end bisect of one broken question using any `Runner`.

    Defaults to `k >= 3` repetitions per arm (`DEFAULT_REPS = 3`) with majority
    voting and `verify_removal=True` so flaky draws and non-monotonic masking
    interactions cannot convict an innocent rule.
    """
    rules = rules_in(spec)
    reproduces = make_reproduces(
        gold,
        spec,
        runner,
        executor,
        tables=tables,
        model=model,
        k=k,
        extra_columns=extra_columns,
        adjusted=adjusted,
        build_arm_fn=build_arm_fn,
        on_step=on_step,
        budget_state=budget_state,
    )
    return find(
        gold.id,
        rules,
        reproduces,
        verify_removal=verify_removal,
        check_empty=check_empty,
    )


_CONTROL_TOKENS = frozenset({
    "control", "baseline", "base", "without", "bare", "0d", "ctrl",
})
_TREATMENT_TOKENS = frozenset({
    "treatment", "authored", "candidate", "curated", "augmented", "with",
    "context", "rules", "examples", "treat",
})


def _classify_arm_label(label: str) -> str | None:
    """Classify an arm label as 'control' or 'treatment', or None if opaque.

    Checks negative/control tokens first so names like `without_context` or
    `no_context` classify as control rather than matching `context`.
    """
    tokens = set(re.findall(r"[a-z0-9]+", (label or "").lower()))
    if "no" in tokens and ({"context", "rules", "examples"} & tokens):
        return "control"
    if tokens & _CONTROL_TOKENS:
        return "control"
    if tokens & _TREATMENT_TOKENS:
        return "treatment"
    return None


def _resolve_arms(
    rows: list[dict],
    arm_names: set[str],
    control_arm: str | None = None,
    treatment_arm: str | None = None,
) -> tuple[str, str] | None:
    """Resolve explicit `(control_arm, treatment_arm)` without alphabetical guessing."""
    if len(arm_names) != 2:
        return None

    if control_arm is not None and treatment_arm is not None:
        if control_arm == treatment_arm:
            raise ValueError("control_arm and treatment_arm must be different")
        if control_arm not in arm_names or treatment_arm not in arm_names:
            raise ValueError(
                f"requested arms ({control_arm!r}, {treatment_arm!r}) not found in "
                f"run arms {sorted(arm_names)}"
            )
        return control_arm, treatment_arm
    if control_arm is not None:
        if control_arm not in arm_names:
            raise ValueError(f"control_arm {control_arm!r} not in run arms {sorted(arm_names)}")
        other = next(a for a in arm_names if a != control_arm)
        return control_arm, other
    if treatment_arm is not None:
        if treatment_arm not in arm_names:
            raise ValueError(f"treatment_arm {treatment_arm!r} not in run arms {sorted(arm_names)}")
        other = next(a for a in arm_names if a != treatment_arm)
        return other, treatment_arm

    # 1. Explicit role / arm_role column on rows.
    role_map: dict[str, set[str]] = {}
    for row in rows:
        arm = str(row.get("arm") or "")
        role = str(row.get("role") or row.get("arm_role") or "").strip().lower()
        if arm and role:
            canon = _classify_arm_label(role)
            if canon:
                role_map.setdefault(arm, set()).add(canon)
    if len(role_map) == 2 and all(len(v) == 1 for v in role_map.values()):
        ctrl_arms = [a for a, v in role_map.items() if next(iter(v)) == "control"]
        treat_arms = [a for a, v in role_map.items() if next(iter(v)) == "treatment"]
        if len(ctrl_arms) == 1 and len(treat_arms) == 1:
            return ctrl_arms[0], treat_arms[0]

    # 2. Semantic arm label classification (never alphabetical order).
    classified = {arm: _classify_arm_label(arm) for arm in arm_names}
    ctrl_arms = [a for a, role in classified.items() if role == "control"]
    treat_arms = [a for a, role in classified.items() if role == "treatment"]
    if len(ctrl_arms) == 1 and len(treat_arms) == 1:
        return ctrl_arms[0], treat_arms[0]
    if len(ctrl_arms) == 1 and not treat_arms:
        other = next(a for a in arm_names if a != ctrl_arms[0])
        return ctrl_arms[0], other
    if len(treat_arms) == 1 and not ctrl_arms:
        other = next(a for a in arm_names if a != treat_arms[0])
        return other, treat_arms[0]

    raise ValueError(
        f"cannot determine which arm is control and which is treatment from "
        f"opaque labels {sorted(arm_names)}; pass explicit control_arm and "
        f"treatment_arm (or include a 'role' column) rather than guessing "
        f"alphabetically"
    )


def _parse_correct(raw) -> bool | None:
    """Parse a scored correctness cell; None/blank means excluded (not False)."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("", "none", "null", "na", "n/a"):
        return None
    if text in ("1", "true", "yes"):
        return True
    if text in ("0", "false", "no"):
        return False
    return None


def broke_in_run(
    rows: list[dict],
    *,
    control_arm: str | None = None,
    treatment_arm: str | None = None,
) -> list[str]:
    """The reserved questions the context broke: right without it, wrong with.

    Arm ordering is explicit (by `control_arm`/`treatment_arm`, row `role`
    column, or unambiguous semantic arm label), never alphabetical: an arm
    pair like `("baseline", "authored")` or `("without_context",
    "with_context")` must never be inverted because `'a' < 'b'`.

    Repetitions collapse by strict majority, and excluded rows (`correct` is
    blank/None) are ignored rather than counted as wrong.
    """
    from .round import REPEAT_MARKER

    tally: dict[tuple[str, str], list[bool]] = {}
    split_of: dict[str, str] = {}
    arm_names: set[str] = set()
    for row in rows:
        scored_id = str(row.get("id") or "")
        question = scored_id.split(REPEAT_MARKER)[0]
        if not question:
            continue
        arm = str(row.get("arm") or "")
        if arm:
            arm_names.add(arm)
        split_of[question] = str(row.get("split") or "")
        parsed = _parse_correct(row.get("correct"))
        if parsed is None:
            continue
        tally.setdefault((question, arm), []).append(parsed)

    resolved = _resolve_arms(rows, arm_names, control_arm=control_arm,
                             treatment_arm=treatment_arm)
    if resolved is None:
        return []
    control, treatment = resolved

    def majority(votes: list[bool]) -> bool:
        return sum(votes) * 2 > len(votes)

    broke = []
    for question, half in sorted(split_of.items()):
        if half.lower() not in ("holdout", "reserved", "held_out", "held out"):
            continue
        without = tally.get((question, control))
        with_it = tally.get((question, treatment))
        if without and with_it and majority(without) and not majority(with_it):
            broke.append(question)
    return broke


def spend_note(spent: list[str], reserved: int) -> str:
    """The trade, printed before anything is asked."""
    left = reserved - len(spent)
    return (f"  this bisect spends {', '.join(spent)}.\n"
            f"  you have {reserved} reserved question(s); after this you have "
            f"{left}.\n"
            f"  a spent question moves to the working half and never counts "
            f"in a reported number again.")


def record_spent(path, ids: list[str], existing: set[str] | None = None) -> list[str]:
    """Add `ids` to the spent file and return everything in it, sorted."""
    target = pathlib.Path(path)
    combined = sorted((existing or set()) | set(ids))
    target.write_text("\n".join(combined) + "\n")
    return combined


def refusal(safety_word: str) -> str | None:
    """Why not to bisect, or None to go ahead.

    A SAFE round has nothing to find, and the arms cost money.
    """
    if (safety_word or "").upper() == "SAFE":
        return ("the round's safety word is SAFE: this context broke nothing, "
                "so there is no question to bisect and the arms would be paid "
                "for nothing")
    return None
