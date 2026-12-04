# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""The README's headline result, recomputed from the data it came from.

A number in a shipped document has to be reproducible by a command, or nobody
can answer "how did you compute this". The lift the README leads with is
printed by `make example-bird`, which scores committed model predictions
against BIRD gold SQL on committed SQLite databases. This recomputes it the
same way and fails if the README and the data ever disagree.

It imports `examples/bird/run.py` rather than copying its scoring, so the test
and the example cannot drift apart.
"""
import importlib.util
import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parent.parent
BIRD = REPO / "examples" / "bird"


def _example():
    """The BIRD example module, loaded from its path (examples/ is not a package)."""
    spec = importlib.util.spec_from_file_location("bird_run", BIRD / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _readme_numbers() -> dict[str, str]:
    """The figures in the README's headline block, by name.

    The block is fenced and marked, so prose elsewhere quoting a similar number
    cannot be picked up by accident.
    """
    text = (REPO / "README.md").read_text()
    block = re.search(r"<!-- headline:example-bird -->\n```\n(.*?)```", text, re.S)
    assert block, "README has no <!-- headline:example-bird --> block"
    body = block.group(1)
    found = {}
    for name, pattern in (
        ("without", r"without context\s*:\s*([\d.]+)%"),
        ("with", r"with context\s*:\s*([\d.]+)%"),
        ("lift", r"lift\s*:\s*\+([\d.]+)%"),
        ("p", r"McNemar p\s*:\s*([\d.]+)"),
        ("questions", r"on (\d+) questions"),
    ):
        match = re.search(pattern, body)
        assert match, f"README headline block has no {name}"
        found[name] = match.group(1)
    assert "REAL GAIN" in body, "README headline block does not state the ruling"
    return found


def test_the_readme_headline_is_what_the_example_computes():
    """Scores both arms over the three BIRD databases and compares every figure
    the README prints. Under a second; no network, no key, no model call."""
    from context_lift.ablate import verdict_word

    example = _example()
    without = example.score(example.load(example.ROUNDS[0][1]))
    with_context = example.score(example.load(example.ROUNDS[-1][1]))
    measured = example.ablate(without, with_context)
    said = _readme_numbers()

    assert f"{100 * without.execution.point:.1f}" == said["without"]
    assert f"{100 * with_context.execution.point:.1f}" == said["with"]
    assert f"{100 * measured.lift:.1f}" == said["lift"]
    assert f"{measured.mcnemar.p_value:.4f}" == said["p"]
    assert str(measured.n_paired) == said["questions"]
    assert verdict_word(measured)[0] == "REAL GAIN"


def test_the_thelook_case_study_numbers_are_recomputed_from_the_committed_run():
    """A figure in a document is a claim until a script recomputes it.

    `CASE_STUDY.md` prints the first round through the framework. This reads
    the committed run of that round, recomputes the verdict from the recorded
    answers, and fails if the document and the data ever disagree. No
    warehouse, no model, no network.
    """
    import sys
    here = REPO / "examples" / "thelook"
    sys.path.insert(0, str(here))
    from reproduce import read_run, report_for  # noqa: E402
    from context_lift.ablate import verdict  # noqa: E402

    rows = read_run(here / "committed" / "run-2026-09-10.csv")
    curate = report_for(rows, "curate")
    holdout = report_for(rows, "holdout")
    result = verdict(holdout, curate, target_pp=10.0)

    text = (REPO / "docs" / "research" / "CASE_STUDY.md").read_text()
    assert "## thelook, the loop closing, 2026-09-10" in text

    assert result.word == "REAL GAIN"
    assert f"verdict: {result.word}" in text

    # The held-out line is the one that matters, and the document quotes it
    # exactly. It MOVED: the word is UNDERPOWERED because 30 questions cannot
    # prove +13.3, not because nothing happened.
    assert holdout.n_questions == 30
    assert holdout.mcnemar.b == 0 and holdout.mcnemar.c == 6
    assert (f"held out: {holdout.n_questions} questions, "
            f"{holdout.lift * 100:+.1f} points, "
            f"{holdout.mcnemar.c} fixed, {holdout.mcnemar.b} broke") in text

    # 53 of 74, not 74: 21 working answers were stored-example lookups and
    # left the comparison. A count of what was ASKED beside a lift reads as
    # that lift's sample size.
    assert curate.n_questions == 52
    assert curate.mcnemar.b == 0 and curate.mcnemar.c == 16
    assert (f"fit on the working questions: {curate.n_questions} of 74 questions, "
            f"{curate.lift * 100:+.1f} points, "
            f"{curate.mcnemar.c} fixed, {curate.mcnemar.b} broke") in text


def test_the_case_study_keeps_the_refusal_beside_the_win():
    """The held-out set moved +13.3 points with 5 fixed and 1 broke, and the
    word is UNDERPOWERED. A reader who sees only the word concludes nothing
    happened; a reader who sees only the number quotes a finding the evidence
    does not support. The document has to carry both."""
    import sys
    sys.path.insert(0, str(REPO / "examples" / "thelook"))
    from reproduce import read_run, report_for  # noqa: E402

    holdout = report_for(read_run(REPO / "examples/thelook/committed/run-2026-09-10.csv"),
                         "holdout")
    # Whitespace flattened, because a sentence that wraps across two lines is
    # the same sentence and an assertion that breaks on a reflow teaches
    # people to reflow around the test rather than to keep the claim true.
    text = " ".join((REPO / "docs" / "research" / "CASE_STUDY.md").read_text().split())

    assert holdout.mcnemar.p_value < 0.05, "round 2 is the provable one"
    assert "held out: 30 questions, +13.3 points, 5 fixed, 1 broke" in text, (
        "round 1's refusal has to stay on the page; it is what makes round 2 mean something")
    assert "verdict: UNDERPOWERED" in text and "verdict: REAL GAIN" in text
    assert text.index("UNDERPOWERED") < text.index("REAL GAIN")


def test_the_walkthrough_numbers_are_recomputed_from_the_committed_run():
    """A walkthrough is the document a stranger trusts most, because it shows
    commands and their output. If its numbers drift from the run it claims to
    show, it is worse than no walkthrough. Every figure below is recomputed."""
    import sys
    here = REPO / "examples" / "thelook"
    sys.path.insert(0, str(here))
    from reproduce import read_run, report_for  # noqa: E402
    from context_lift.ablate import verdict  # noqa: E402

    rows = read_run(here / "committed" / "run-2026-09-10.csv")
    curate = report_for(rows, "curate")
    holdout = report_for(rows, "holdout")
    result = verdict(holdout, curate, target_pp=10.0)

    text = " ".join((REPO / "docs" / "research" / "WALKTHROUGH.md").read_text().split())

    assert result.word == "REAL GAIN"
    assert f"verdict: {result.word}" in text

    # The held-out line, which is the claim the whole document rests on.
    assert holdout.n_questions == 30
    assert holdout.mcnemar.c == 6 and holdout.mcnemar.b == 0, (
        "6 fixed and 0 broken is quoted three times; it has to be true")
    assert (f"held out: {holdout.n_questions} questions, "
            f"{holdout.lift * 100:+.1f} points, "
            f"{holdout.mcnemar.c} fixed, {holdout.mcnemar.b} broke") in text
    assert holdout.mcnemar.p_value < 0.05
    assert f"p = {holdout.mcnemar.p_value:.4f}" in text

    assert curate.n_questions == 52
    assert (f"{curate.lift * 100:+.1f} points, "
            f"{curate.mcnemar.c} fixed, {curate.mcnemar.b} broke") in text


def test_the_walkthrough_shows_the_refusal_before_it_shows_the_win():
    """A walkthrough that only shows the win is an advertisement. This one
    opens on a round that refused to claim anything, because that refusal is
    what makes the second number worth reading."""
    text = " ".join((REPO / "docs" / "research" / "WALKTHROUGH.md").read_text().split())

    assert "verdict: UNDERPOWERED" in text
    assert text.index("UNDERPOWERED") < text.index("REAL GAIN"), (
        "the refusal has to come first, or the document is a sales page")
    assert "Most tools would print +13.3 and stop" in text


def test_the_walkthrough_states_what_it_does_not_claim():
    """Two limits, both real: the conventions resolve ambiguity in questions
    the author wrote, and the author wrote the questions too."""
    text = " ".join((REPO / "docs" / "research" / "WALKTHROUGH.md").read_text().split())

    assert "not \"the agent learned the business\"" in text
    assert "same person wrote the questions and the context" in text
    assert "Expect UNDERPOWERED on your first round" in text


def test_the_readme_points_at_both_guides_and_apologises_for_neither():
    """Two outside reviews of this repository independently named the same
    first-impression problem: the README told a stranger that the guides had
    been deleted. Deleting a stale guide was right; shipping the apology was
    not. A visitor reads "the docs are gone" and leaves."""
    text = " ".join((REPO / "README.md").read_text().split())

    assert "docs/quickstart.md" in text
    assert "docs/how-it-works.md" in text
    assert "were deleted on" not in text
    assert "was deleted on" not in text


def test_the_quickstart_says_how_many_defect_classes_the_gate_has():
    """It said 12 for a while after the count reached 15, which is the kind of
    number a reader checks by counting the table and then distrusts the rest
    of the document."""
    import context_lift.gate as gate
    names = [n for n in dir(gate)
             if n.isupper() and isinstance(getattr(gate, n), str) and getattr(gate, n) == n]
    # a warning is a class a person must SEE and the gate must not act on
    warnings = {"MISSING_LITERAL", "MISSING_ORDER", "MISSING_PROJECTION",
                "LITERAL_ON_WRONG_COLUMN"}
    defects = [n for n in names if n not in warnings]
    text = (REPO / "docs" / "quickstart.md").read_text()
    assert f"{len(defects)} defect classes" in text, \
        f"the gate has {len(defects)} defect classes; QUICKSTART says otherwise"
    assert f"{len(warnings)} warnings" in text


def test_every_command_the_quickstart_tells_you_to_run_exists():
    """A first-impression problem of its own: a stranger's first paste
    failing with "invalid choice" is the last command they run."""
    import re

    from context_lift.cli import _build_parser
    verbs = set(_build_parser()._subparsers._group_actions[0].choices)
    text = (REPO / "docs" / "quickstart.md").read_text()
    told = set(re.findall(r"contextlift ([a-z][a-z-]*)", text))
    unknown = sorted(told - verbs)
    assert not unknown, f"QUICKSTART names commands that do not exist: {unknown}"
    # and the flags on the log line, which is the step the document argues for
    for flag in ("--min-tables", "--require-analytical", "--max-bytes"):
        assert flag in text, f"QUICKSTART's log step lost {flag}"


def test_the_readme_verb_counts_match_the_cli():
    """README frames the 8 core verbs listed by `contextlift --help` and points
    to `contextlift --help-all` for specialized stage commands, rather than
    advertising a flat total count that can drift."""
    from context_lift.cli import CORE_VERBS, _build_parser

    total = len(_build_parser(show_all=True)._subparsers._group_actions[0].choices)
    text = (REPO / "README.md").read_text()

    assert len(CORE_VERBS) == 8
    assert "lists those eight." in text
    assert "contextlift --help-all" in text
    for verb in CORE_VERBS:
        assert f"`{verb}`" in text, f"README dropped core verb {verb!r}"
    # If the README ever prints a total command count again, it must match the CLI.
    found = re.search(r"(\d+) commands", text)
    if found:
        assert int(found.group(1)) == total


def test_formats_doc_is_linked_and_matches_schema_constants():
    """The file-and-directory reference only helps if a newcomer can find it
    from the README and its column lists and verdict codes stay pinned to the
    modules that read and write them."""
    from context_lift import harness, review, workspace
    from context_lift.backends_db import DEMAND_COLUMNS, QUERY_LOG_COLUMNS
    from context_lift.mine import CANDIDATE_COLUMNS

    readme = (REPO / "README.md").read_text()
    assert "docs/reference/cli.md" in readme
    assert "docs/quickstart.md" in readme

    formats = (REPO / "docs" / "reference" / "formats.md").read_text()
    for column in (*DEMAND_COLUMNS, *QUERY_LOG_COLUMNS, *CANDIDATE_COLUMNS,
                   *review.COLUMN_ORDER):
        assert f"`{column}`" in formats, f"formats.md is missing column {column!r}"
    for code in harness.VERDICT_MEANINGS:
        assert f"`{code}`" in formats, f"formats.md is missing verdict {code!r}"
    assert f"schema_version: {workspace.SCHEMA_VERSION}" in formats


# Each live row of the README's "Three results that changed what we build"
# section, as the figures the README prints and the strings that must still be
# in the run output it links to. These three are the rows a reader is most
# likely to quote somewhere this project cannot correct, so a reflow or a
# re-run that moves a number has to break a test here rather than ship.
SURPRISE_ROWS = (
    ("docs/evidence/blob-vs-selection.txt",
     ["-7.7%", "[-15.7%, -1.6%]", "0.0290", "REAL LOSS",
      "fixed 7 / broke 19 of 139 questions",
      "fixed 25 / broke 35 of 450 questions"],
     ["-2.2 points", "-8.6 points", "[-17.0, -0.8]", "0.0290", "REAL LOSS"]),
    ("examples/thelook/lookml-arm/round-2026-09-12.txt",
     ["held out: 102 questions, +2.0 points", "0.6875", "NOT PROVEN"],
     ["+2.0 points", "0.6875", "NOT PROVEN", "orders.id", "orders.order_id"]),
    ("docs/evidence/self-route.txt",
     ["2 of 139 escalated", "1.4%", "MISSING POSITIVE CONTROL"],
     ["2 of 139 questions escalated, 1.4%", "positive control"]),
)


def test_the_readme_surprises_still_match_the_runs_they_link_to():
    """The three live counter-intuitive rows are the ones worth quoting, so
    they are the ones worth pinning. Each row names a run output; this asserts
    the figure (or caveat) is in the README AND still in that file."""
    readme = " ".join((REPO / "README.md").read_text(encoding="utf-8").split())
    assert "Three results that changed what we build" in readme

    for path, in_evidence, in_readme in SURPRISE_ROWS:
        evidence = (REPO / path).read_text(encoding="utf-8")
        assert path in readme, f"README stopped linking {path}"
        for figure in in_evidence:
            assert figure in evidence, f"{path} no longer contains {figure!r}"
        for figure in in_readme:
            assert figure in readme, f"README no longer prints {figure!r} for {path}"


def test_the_readme_retracts_the_corrupted_examples_result():
    """The -27.0% / -24.3% worked-examples penalty came from _cmd_classes
    missing _lookups() and grading 22 CA API matchedQuery hits as 0/22
    PRED_ERROR. The README must carry a transparent retraction pointer to
    docs/CASE_STUDY.md (never resurrecting the withdrawn figures as live),
    while docs/CASE_STUDY.md holds the complete postmortem."""
    readme = " ".join((REPO / "README.md").read_text(encoding="utf-8").split())
    how_doc = " ".join((REPO / "docs" / "how-it-works.md").read_text(encoding="utf-8").split())
    case_study = " ".join((REPO / "docs" / "research" / "CASE_STUDY.md").read_text(encoding="utf-8").split())

    assert "WITHDRAWN" in readme
    assert "_cmd_classes" in readme
    assert "docs/evidence/classes-thelook-cost.txt" in readme
    assert "docs/how-it-works.md#results" in readme
    assert "one schema, one model, one run" in readme
    # The full postmortem details remain pinned in docs/how-it-works.md and docs/research/CASE_STUDY.md.
    for name, doc_text in (("how-it-works.md", how_doc), ("research/CASE_STUDY.md", case_study)):
        for token in ("WITHDRAWN", "-27.0 points", "[-37.8, -16.2]", "_cmd_classes",
                      "_lookups()", "matchedQuery", "0/22", "PRED_ERROR",
                      "$0.0004", "$0.0002", "-24.3"):
            assert token in doc_text, f"{name} lost retraction detail {token!r}"


def test_the_readme_table_notes_boundary_conditions_and_correct_beaver_label():
    """CR-2 and CR-3: BEAVER must be labelled verified-query worked examples
    with question-level lift +10.1, and both BIRD rows must state their
    boundary conditions explicitly."""
    readme = " ".join((REPO / "README.md").read_text(encoding="utf-8").split())

    assert "K=1, no holdout split" in readme
    assert "25.4% selective coverage, oracle table routing" in readme
    assert "verified-query worked examples, 97-table warehouse" in readme
    assert "rules written by hand, 97-table warehouse" not in readme
    assert "**+10.1** [+0.2, +21.8]" in readme

