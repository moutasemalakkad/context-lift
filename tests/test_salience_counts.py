# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Unit tests for scripts/salience_counts.py.

Pins the fix to check 3 (the competing cross-sentence breadth hypothesis).
An earlier version of salience_counts.py had inverted logic: it extracted
quoted literals from the question's OWN sentence (`mine`) and counted
`elsewhere == 0`, which measured the opposite of cross-sentence breadth.
"""
from __future__ import annotations

import csv
import importlib.util
import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "salience_counts.py"


def _module():
    spec = importlib.util.spec_from_file_location("salience_counts", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_counts_broken_question_when_gold_literal_is_absent_from_mine_and_present_elsewhere():
    """The true breadth signal: gold_sql needs a literal absent from this
    question's own evidence sentence, and another sentence in the blob carries it."""
    mod = _module()
    gold_sqls = {
        "q1": "SELECT id FROM bond WHERE bond_type = '='",
        "q2": "SELECT id FROM cards WHERE legality = 'Restricted'",
    }
    evidence = {
        "q1": "carcinogenic means label = '+'",
        "q2": "count cards in the set",
        "q3": "double bond refers to bond_type = '='",
        "q4": "restricted cards use legality = 'Restricted'",
    }
    count, matched = mod.count_breadth_explained(["q1", "q2"], gold_sqls, evidence)
    assert count == 2
    assert matched == ["q1", "q2"]


def test_rejects_inverted_case_where_literal_is_in_mine_and_nowhere_else():
    """The old buggy code counted `elsewhere == 0` on `mine`'s own literals.
    A literal already present in `mine` and absent everywhere else is NOT a
    cross-sentence breadth advantage for the blob."""
    mod = _module()
    gold_sqls = {
        "q1": "SELECT id FROM cards WHERE status = 'UniqueOnlyHere'",
    }
    evidence = {
        "q1": "unique cards have status = 'UniqueOnlyHere'",
        "q2": "other cards have status = 'Common'",
    }
    count, matched = mod.count_breadth_explained(["q1"], gold_sqls, evidence)
    assert count == 0
    assert matched == []


def test_does_not_count_when_required_literal_is_absent_everywhere():
    """If the required literal is absent from `mine` AND absent from every
    other sentence, the blob did not supply it either."""
    mod = _module()
    gold_sqls = {
        "q1": "SELECT id FROM items WHERE code = 'NEVER_MENTIONED'",
    }
    evidence = {
        "q1": "count matching items",
        "q2": "active items have status = 'ACTIVE'",
    }
    count, matched = mod.count_breadth_explained(["q1"], gold_sqls, evidence)
    assert count == 0
    assert matched == []


def test_operator_equals_in_mine_does_not_mask_missing_equals_literal():
    """`label = '+'` in `mine` contains the '=' operator, NOT the quoted
    literal `'='`. So a gold filtering on `bond_type = '='` is still missing
    from `mine` and caught when another sentence writes `bond_type = ' = '`."""
    mod = _module()
    assert not mod.literal_in_evidence("=", "carcinogenic means label = '+'")
    assert mod.literal_in_evidence("=", "double bond means bond_type = ' = '")
    assert mod.literal_in_evidence("+", "carcinogenic means label = '+'")


def test_cli_reports_breadth_from_arm_csv_gold_sql(tmp_path):
    """End-to-end check on a synthetic 1-rep run directory."""
    work = tmp_path / "work"
    ev_dir = tmp_path / "evidence" / "toy"
    work.mkdir()
    ev_dir.mkdir(parents=True)

    # q1: broken (blob right, sel wrong); gold needs 'TRIPLE', absent from q1, present in q3
    # q2: broken (blob right, sel wrong); gold needs 'OWN', present in q2 only (inverted trap)
    evidence = {
        "q1": "carcinogenic means label = '+'",
        "q2": "special means code = 'OWN'",
        "q3": "triple bond means bond_type = 'TRIPLE'",
    }
    (ev_dir / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")

    golds = {
        "q1": "SELECT id FROM t WHERE bond_type = 'TRIPLE'",
        "q2": "SELECT id FROM t WHERE code = 'OWN'",
        "q3": "SELECT id FROM t WHERE bond_type = 'TRIPLE'",
    }

    for arm, ok_map, pred_map in (
        (
            "blob",
            {"q1": True, "q2": True, "q3": True},
            {"q1": "SELECT id FROM t", "q2": "SELECT id FROM t", "q3": "SELECT id FROM t"},
        ),
        (
            "selection",
            {"q1": False, "q2": False, "q3": True},
            {"q1": "SELECT id, label FROM t", "q2": "SELECT id FROM t", "q3": "SELECT id FROM t"},
        ),
    ):
        report = {
            "results": [
                {"id": qid, "execution_correct": ok}
                for qid, ok in ok_map.items()
            ]
        }
        (work / f"toy-{arm}_rep1.json").write_text(json.dumps(report), encoding="utf-8")
        with (work / f"toy-{arm}_rep1.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=["id", "question", "gold_sql", "pred_sql"])
            writer.writeheader()
            for qid in ok_map:
                writer.writerow({
                    "id": qid,
                    "question": f"question {qid}",
                    "gold_sql": golds[qid],
                    "pred_sql": pred_map[qid],
                })

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--work", str(work),
            "--evidence", str(tmp_path / "evidence"),
            "--database", "toy",
            "--reps", "1",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "of 2 broken question(s), 1 require a gold literal absent from their own sentence and present in another sentence" in proc.stdout
    assert "matching ids: q1" in proc.stdout
