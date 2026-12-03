# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Pre-tag polish regression tests for Items 3 and 6 (lint, round, workspace, parser).

Covers:
- NEW-VM-03: same-scope vocabulary refinement vs rules, multi-clause non-self-contradiction,
  same-column literal contradictions, withdrawn citation cleanup, live DB lint in round,
  and sealed-holdout firewall on lint coverage.
- NEW-VM-05: consistent exit=2 on power-gate INVALID rounds.
- SA-03 / F-19: duckdb:// and sqlite:/// URI resolution for hashing and kind in workspace
  and round manifests, pre-existing workspace split detection, --domain rules persistence in
  workspace artifacts, explicit CLI --runner precedence over contextlift.yaml runner.backend,
  and review --db/--domain parser flags.
"""
from __future__ import annotations

import csv
import hashlib
import json
import pathlib
import sqlite3

import pytest

from context_lift import cli
from context_lift.commands.parser import _build_parser, _parse_with_project_config
from context_lift.export import read_spec
from context_lift.lint import (
    REFUSE,
    _extract_clause_subject,
    _extract_filter_assertions,
    lint,
    load_domain_spec,
)
from context_lift.workspace import db_input_record, rebuild_index


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_csv(path: pathlib.Path, header: list[str], rows: list[tuple]) -> pathlib.Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def _seed_sqlite_orders(path: pathlib.Path) -> pathlib.Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amount REAL)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [(1, "Complete", 100.0), (2, "Cancelled", 40.0), (3, "Complete", 60.0)],
    )
    con.commit()
    con.close()
    return path


def _seed_duckdb_orders(path: pathlib.Path) -> pathlib.Path:
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE orders (id INTEGER, status VARCHAR, amount DOUBLE)")
    con.execute(
        "INSERT INTO orders VALUES (1, 'Complete', 100.0), (2, 'Cancelled', 40.0), (3, 'Complete', 60.0)"
    )
    con.close()
    return path


def _make_20_round_csvs(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    rows = [
        (f"q{i:02d}", f"completed total plus {i}", f"SELECT SUM(amount) + {i} AS total FROM orders WHERE status = 'Complete'")
        for i in range(20)
    ]
    golds = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], rows)
    ctrl = _write_csv(
        tmp_path / "ctrl.csv",
        ["id", "pred_sql"],
        [(qid, f"SELECT SUM(amount) + {i} AS total FROM orders") for i, (qid, _, _) in enumerate(rows)],
    )
    treat = _write_csv(
        tmp_path / "treat.csv",
        ["id", "pred_sql"],
        [(qid, f"SELECT SUM(amount) + {i} total FROM orders WHERE status = 'Complete'") for i, (qid, _, _) in enumerate(rows)],
    )
    return golds, ctrl, treat


# ---------------------------------------------------------------------------
# Item 3 (NEW-VM-03): Lint conflict detection, multi-clause bullets, citations
# ---------------------------------------------------------------------------


def test_same_scope_vocabulary_paraphrase_passes_lint_and_round(tmp_path, capsys):
    db = _seed_sqlite_orders(tmp_path / "shop.db")
    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "vocabulary").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)

    # Low token-Jaccard (< 0.75) refinement between rules/*.md and vocabulary/*.yaml.
    (spec_dir / "rules" / "00-core.md").write_text(
        "# Core Rules\n"
        "- \"Net Revenue\" -> SUM(orders.amount) where orders.status = 'Complete'.\n"
        "- Margin is sale price minus product cost.\n",
        encoding="utf-8",
    )
    (spec_dir / "vocabulary" / "terms.yaml").write_text(
        "- name: Net Revenue\n"
        "  definition: Recognized total revenue from completed customer orders.\n"
        "- name: margin\n"
        "  definition: Sale price minus product cost, summed over the same items as revenue.\n",
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )

    report = lint(read_spec(spec_dir))
    assert report.passed, [f.detail for f in report.refusals]
    assert not [f for f in report.refusals if f.check == "conflicting rule"]

    golds, ctrl, treat = _make_20_round_csvs(tmp_path)
    rc = cli.main([
        "round",
        "--db", str(db),
        "--spec", str(spec_dir),
        "--golds", str(golds),
        "--predictions-control", str(ctrl),
        "--predictions-treatment", str(treat),
        "--target-lift", "100",
        "--yes",
        "--budget", "1",
    ])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "[ok  ] lint:" in out


def test_same_scope_vocabulary_polarity_inversion_and_cross_domain_still_refuse(tmp_path):
    # 1. Vocabulary inverting explicit SQL filter polarity MUST still REFUSE.
    spec_inv = tmp_path / "spec_inv"
    (spec_inv / "rules").mkdir(parents=True)
    (spec_inv / "vocabulary").mkdir(parents=True)
    (spec_inv / "schema").mkdir(parents=True)
    (spec_inv / "rules" / "00-core.md").write_text(
        "- \"Net Revenue\" -> SUM(orders.amount) where orders.status = 'Complete'.\n",
        encoding="utf-8",
    )
    (spec_inv / "vocabulary" / "terms.yaml").write_text(
        "- name: Net Revenue\n"
        "  definition: SUM(orders.amount) where orders.status != 'Complete'.\n",
        encoding="utf-8",
    )
    (spec_inv / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )
    rep_inv = lint(read_spec(spec_inv))
    assert not rep_inv.passed
    assert any(f.check == "conflicting rule" and f.severity == REFUSE for f in rep_inv.refusals)

    # 2. Cross-domain conflict when loading two peer domains together MUST still REFUSE.
    spec_multi = tmp_path / "spec_multi"
    (spec_multi / "rules").mkdir(parents=True)
    (spec_multi / "rules" / "00-org.md").write_text("- Shared rule on orders.id.\n", encoding="utf-8")
    for dom, defn in (
        ("finance", "accounts with a paid invoice in the last 90 days"),
        ("sales", "accounts with an open opportunity in the last 30 days"),
    ):
        (spec_multi / "domains" / dom / "rules").mkdir(parents=True)
        (spec_multi / "domains" / dom / "rules" / f"20-{dom}.md").write_text(
            f'- "Active Customer" -> {defn}.\n',
            encoding="utf-8",
        )
    merged = load_domain_spec(spec_multi, domain=["finance", "sales"])
    rep_cross = lint(merged)
    assert not rep_cross.passed
    assert any(f.check == "cross-domain conflict" and f.severity == REFUSE for f in rep_cross.refusals)


def test_multiclause_bullet_never_self_contradicts_while_cross_bullet_still_caught(tmp_path):
    spec_ok = tmp_path / "spec_ok"
    (spec_ok / "rules").mkdir(parents=True)
    (spec_ok / "schema").mkdir(parents=True)
    (spec_ok / "rules" / "00-core.md").write_text(
        "# Multi-clause contrasting bullets\n"
        "- Completed orders use orders.status = 'Complete'; open orders use orders.status != 'Complete'.\n"
        "- Actuals filter orders.status = 'Complete', whereas cancellations use orders.status != 'Complete'.\n"
        "- Fulfilled revenue uses orders.status = 'Complete' (rows with orders.status != 'Complete' are unfulfilled).\n"
        "- Completed orders require orders.status = 'Complete'.\n",
        encoding="utf-8",
    )
    (spec_ok / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )
    rep_ok = lint(read_spec(spec_ok))
    assert rep_ok.passed, [f"{f.where}: {f.detail}" for f in rep_ok.refusals]
    assert not any(
        f.where.split(" vs ")[0] == f.where.split(" vs ")[1]
        for f in rep_ok.findings
        if " vs " in f.where
    )

    # Genuine contradiction across two different bullets on the same subject MUST still REFUSE.
    spec_bad = tmp_path / "spec_bad"
    (spec_bad / "rules").mkdir(parents=True)
    (spec_bad / "schema").mkdir(parents=True)
    (spec_bad / "rules" / "00-core.md").write_text(
        "- Completed orders use orders.status = 'Complete'; open orders use orders.status != 'Complete'.\n"
        "- Completed orders require orders.status != 'Complete'.\n",
        encoding="utf-8",
    )
    (spec_bad / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status"}}),
        encoding="utf-8",
    )
    rep_bad = lint(read_spec(spec_bad))
    assert not rep_bad.passed
    assert any(
        f.check == "conflicting rule" and f.severity == REFUSE and "00-core:1 vs 00-core:2" in f.where
        for f in rep_bad.refusals
    )


def test_same_column_literal_contradiction_is_refused_while_distinct_enum_defs_pass(tmp_path):
    # Contradicting positive literals on the same column in the same scope -> REFUSE.
    spec_bad = tmp_path / "spec_bad"
    (spec_bad / "rules").mkdir(parents=True)
    (spec_bad / "schema").mkdir(parents=True)
    (spec_bad / "rules" / "00-ledger.md").write_text(
        "- Financial reports filter gl.status = 'AVG_MTH'.\n"
        "- Financial reports filter gl.status = 'BUDGET'.\n",
        encoding="utf-8",
    )
    (spec_bad / "schema" / "gl.json").write_text(
        json.dumps({"columns": {"status": "scenario status", "amount": "amount"}}),
        encoding="utf-8",
    )
    rep_bad = lint(read_spec(spec_bad))
    assert not rep_bad.passed
    hits = [f for f in rep_bad.refusals if f.check == "conflicting rule"]
    assert hits
    assert "'AVG_MTH'" in hits[0].detail and "'BUDGET'" in hits[0].detail

    # Blanket assertions on the same column with disjoint literals -> REFUSE.
    spec_blanket = tmp_path / "spec_blanket"
    (spec_blanket / "rules").mkdir(parents=True)
    (spec_blanket / "rules" / "00-a.md").write_text("- Always filter status = 'A'.\n", encoding="utf-8")
    (spec_blanket / "rules" / "10-b.md").write_text("- Use status = 'B'.\n", encoding="utf-8")
    rep_blanket = lint(read_spec(spec_blanket))
    assert not rep_blanket.passed
    assert any(f.check == "conflicting rule" and f.severity == REFUSE for f in rep_blanket.refusals)

    # Distinct subjects documenting distinct enum values on the same column -> PASS.
    spec_distinct = tmp_path / "spec_distinct"
    (spec_distinct / "rules").mkdir(parents=True)
    (spec_distinct / "schema").mkdir(parents=True)
    (spec_distinct / "rules" / "00-tiers.md").write_text(
        "- Enterprise customers have customers.tier = 'enterprise'.\n"
        "- Pro customers have customers.tier = 'pro'.\n",
        encoding="utf-8",
    )
    (spec_distinct / "schema" / "customers.json").write_text(
        json.dumps({"columns": {"tier": "plan tier"}}),
        encoding="utf-8",
    )
    rep_distinct = lint(read_spec(spec_distinct))
    assert rep_distinct.passed, [f.detail for f in rep_distinct.refusals]


def test_lint_polarity_does_not_double_negate_exclusion_with_negative_sql(tmp_path):
    # Explicit SQL negative operators must stay -1 even when English opens with Exclude/Drop/Omit/Filter out.
    cases = [
        ('"operating entities" -> Exclude intercompany holding: company_code != \'00999\'', -1),
        ('"operating entities" -> Exclude intercompany holding: company_code = \'00999\'', -1),
        ('"operating entities" -> Include intercompany holding: company_code != \'00999\'', -1),
        ('"operating entities" -> Include intercompany holding: company_code = \'00999\'', 1),
        ("Drop holding entity: company_code <> '00999'", -1),
        ("Omit holding entity: company_code NOT IN ('00999')", -1),
        ("Filter out holding entity: company_code IS NOT '00999'", -1),
        ("Exclude test codes: company_code NOT LIKE '009%'", -1),
    ]
    for bullet, expected_pol in cases:
        assertions = _extract_filter_assertions(bullet, "org", "00-core:1")
        assert len(assertions) == 1, f"expected 1 assertion for {bullet!r}, got {assertions}"
        assert assertions[0].polarity == expected_pol, (
            f"wrong polarity for {bullet!r}: got {assertions[0].polarity}, expected {expected_pol}"
        )

    # Consistent exclusion rules across bullets must pass without false contradiction.
    spec_ok = tmp_path / "spec_excl_ok"
    (spec_ok / "rules").mkdir(parents=True)
    (spec_ok / "schema").mkdir(parents=True)
    (spec_ok / "rules" / "00-core.md").write_text(
        '- "operating entities" -> Exclude intercompany holding: company_code != \'00999\'.\n'
        "- Always exclude holding company (company_code = '00999').\n"
        "- Revenue filters company_code != '00999'.\n",
        encoding="utf-8",
    )
    (spec_ok / "schema" / "gl.json").write_text(
        json.dumps({"columns": {"company_code": "entity code"}}),
        encoding="utf-8",
    )
    rep_ok = lint(read_spec(spec_ok))
    assert rep_ok.passed, [f"{f.where}: {f.detail}" for f in rep_ok.refusals]

    # Genuine contradiction (excluding vs requiring the same code for the same subject) must still refuse.
    spec_bad = tmp_path / "spec_excl_bad"
    (spec_bad / "rules").mkdir(parents=True)
    (spec_bad / "schema").mkdir(parents=True)
    (spec_bad / "rules" / "00-core.md").write_text(
        '- "operating entities" -> Exclude intercompany holding: company_code != \'00999\'.\n'
        '- "operating entities" -> Include intercompany holding: company_code = \'00999\'.\n',
        encoding="utf-8",
    )
    (spec_bad / "schema" / "gl.json").write_text(
        json.dumps({"columns": {"company_code": "entity code"}}),
        encoding="utf-8",
    )
    rep_bad = lint(read_spec(spec_bad))
    assert not rep_bad.passed
    assert any(f.check == "conflicting rule" and f.severity == REFUSE for f in rep_bad.refusals)


def test_lint_term_eq_sql_predicate_subject_extraction_and_conflict_scoping(tmp_path):
    # `Term = <SQL predicate>` extracts the term subject cleanly (with or without leading bullet or col_key).
    assert _extract_clause_subject(
        "Open pipeline = stage_cd NOT IN ('CW_WON', 'CL_LOST')", "stage_cd"
    ) == "open pipeline"
    assert _extract_clause_subject(
        "- Open pipeline = stage_cd NOT IN ('CW_WON', 'CL_LOST')", "stage_cd"
    ) == "open pipeline"
    assert _extract_clause_subject(
        "Open pipeline = stage_cd NOT IN ('CW_WON', 'CL_LOST')"
    ) == "open pipeline"
    assert _extract_clause_subject(
        "Active accounts = status = 'ACTIVE'", "status"
    ) == "active account"
    assert _extract_clause_subject(
        "Active accounts = status = 'ACTIVE'"
    ) == "active account"
    assert _extract_clause_subject(
        "Closed-Won win rate = stage_cd IN ('CW_WON', 'CL_LOST')", "stage_cd"
    ) == "closed won win rate"

    # Bare SQL predicates must NOT be misparsed as named business terms.
    for bare_sql, col in (
        ("status = 'POSTED'", "status"),
        ("status = 'POSTED'", ""),
        ("orders.status = 'POSTED'", "orders.status"),
        ("orders.status = 'POSTED'", ""),
        ("`status` = 'POSTED'", "status"),
        ("`status` = 'POSTED'", ""),
        ("status = 'POSTED' AND region = 'US'", ""),
        ("a = b AND status = 'POSTED'", ""),
    ):
        assert _extract_clause_subject(bare_sql, col) == "", f"misparsed bare SQL: {bare_sql!r}"

    # Distinct metrics (`Open pipeline` vs `Closed-Won win rate`) must not falsely conflict.
    spec_ok = tmp_path / "spec_pipeline_ok"
    (spec_ok / "rules").mkdir(parents=True)
    (spec_ok / "schema").mkdir(parents=True)
    (spec_ok / "rules" / "00-sales.md").write_text(
        "- Open pipeline = stage_cd NOT IN ('CW_WON', 'CL_LOST').\n"
        '- "Closed-Won win rate" -> deals with stage_cd IN (\'CW_WON\', \'CL_LOST\').\n',
        encoding="utf-8",
    )
    (spec_ok / "schema" / "opps.json").write_text(
        json.dumps({"columns": {"stage_cd": "opportunity stage"}}),
        encoding="utf-8",
    )
    rep_ok = lint(read_spec(spec_ok))
    assert rep_ok.passed, [f"{f.where}: {f.detail}" for f in rep_ok.refusals]

    # Genuine same-subject contradiction (`Open pipeline` NOT IN vs IN) must still REFUSE.
    spec_bad = tmp_path / "spec_pipeline_bad"
    (spec_bad / "rules").mkdir(parents=True)
    (spec_bad / "schema").mkdir(parents=True)
    (spec_bad / "rules" / "00-sales.md").write_text(
        "- Open pipeline = stage_cd NOT IN ('CW_WON', 'CL_LOST').\n"
        "- Open pipeline = stage_cd IN ('CW_WON', 'CL_LOST').\n",
        encoding="utf-8",
    )
    (spec_bad / "schema" / "opps.json").write_text(
        json.dumps({"columns": {"stage_cd": "opportunity stage"}}),
        encoding="utf-8",
    )
    rep_bad = lint(read_spec(spec_bad))
    assert not rep_bad.passed
    assert any(
        f.check == "conflicting rule" and f.severity == REFUSE and "00-sales" in f.where
        for f in rep_bad.refusals
    )

    # Bare SQL predicate contradiction with no subject must still REFUSE.
    spec_bare = tmp_path / "spec_bare_bad"
    (spec_bare / "rules").mkdir(parents=True)
    (spec_bare / "schema").mkdir(parents=True)
    (spec_bare / "rules" / "00-gl.md").write_text(
        "- status = 'POSTED'.\n"
        "- status = 'DRAFT'.\n",
        encoding="utf-8",
    )
    (spec_bare / "schema" / "gl.json").write_text(
        json.dumps({"columns": {"status": "posting status"}}),
        encoding="utf-8",
    )
    rep_bare = lint(read_spec(spec_bare))
    assert not rep_bare.passed
    assert any(f.check == "conflicting rule" and f.severity == REFUSE for f in rep_bare.refusals)


def test_lint_rule_term_def_forwards_default_subject_to_parenthetical_filters(tmp_path):
    # Backticked table name (`opportunities`) causes _split_clauses to move the
    # parenthetical predicate into clause_idx=1 where _extract_clause_subject
    # returns "", requiring default_subject propagation from term_def.
    win_rate_backtick = (
        '- "Closed-Won win rate" -> On `opportunities` '
        "(stage_cd IN ('CW_WON', 'CL_LOST')): "
        "SUM(CASE WHEN stage_cd = 'CW_WON' THEN 1 ELSE 0 END) / COUNT(*)\n"
    )
    win_rate_plain = (
        '- "Closed-Won win rate" -> On opportunities '
        "(stage_cd IN ('CW_WON', 'CL_LOST')): "
        "SUM(CASE WHEN stage_cd = 'CW_WON' THEN 1 ELSE 0 END) / COUNT(*)\n"
    )
    schema_json = json.dumps({"columns": {"stage_cd": "opportunity stage"}})

    # 1. Quoted win-rate rule (both backticked and plain table forms) alongside
    # `"Open pipeline" -> ...` and `Open pipeline = ...` must pass with 0 conflicts.
    cases = [
        ("bt_arrow", win_rate_backtick, '- "Open pipeline" -> stage_cd NOT IN (\'CW_WON\', \'CL_LOST\')\n'),
        ("bt_eq", win_rate_backtick, "- Open pipeline = stage_cd NOT IN ('CW_WON', 'CL_LOST')\n"),
        ("plain_arrow", win_rate_plain, '- "Open pipeline" -> stage_cd NOT IN (\'CW_WON\', \'CL_LOST\')\n'),
        ("plain_eq", win_rate_plain, "- Open pipeline = stage_cd NOT IN ('CW_WON', 'CL_LOST')\n"),
    ]
    for name, win_rule, open_rule in cases:
        spec_ok = tmp_path / f"spec_{name}"
        (spec_ok / "rules").mkdir(parents=True)
        (spec_ok / "schema").mkdir(parents=True)
        (spec_ok / "rules" / "00-sales.md").write_text(
            win_rule + open_rule,
            encoding="utf-8",
        )
        (spec_ok / "schema" / "opportunities.json").write_text(schema_json, encoding="utf-8")
        rep_ok = lint(read_spec(spec_ok))
        assert rep_ok.passed, f"{name}: {[f'{f.where}: {f.detail}' for f in rep_ok.refusals]}"
        assert not [f for f in rep_ok.findings if f.check == "conflicting rule"], name

    # 2. Two bullets defining the SAME `"Closed-Won win rate"` with contradictory
    # parenthetical filters must still trigger a `conflicting rule` REFUSE.
    spec_same_bad = tmp_path / "spec_same_bad"
    (spec_same_bad / "rules").mkdir(parents=True)
    (spec_same_bad / "schema").mkdir(parents=True)
    (spec_same_bad / "rules" / "00-sales.md").write_text(
        win_rate_backtick
        + '- "Closed-Won win rate" -> On `opportunities` '
        + "(stage_cd NOT IN ('CW_WON', 'CL_LOST')): "
        + "SUM(CASE WHEN stage_cd = 'CW_WON' THEN 1 ELSE 0 END) / COUNT(*)\n",
        encoding="utf-8",
    )
    (spec_same_bad / "schema" / "opportunities.json").write_text(schema_json, encoding="utf-8")
    rep_same_bad = lint(read_spec(spec_same_bad))
    assert not rep_same_bad.passed
    assert any(
        f.check == "conflicting rule" and f.severity == REFUSE and "00-sales" in f.where
        for f in rep_same_bad.refusals
    )

    # 3. Contradictory filter via `Closed-Won win rate = ...` (without duplicate
    # TermDef) exercises filter-level subject matching on clause_idx=1 and MUST REFUSE.
    spec_same_eq_bad = tmp_path / "spec_same_eq_bad"
    (spec_same_eq_bad / "rules").mkdir(parents=True)
    (spec_same_eq_bad / "schema").mkdir(parents=True)
    (spec_same_eq_bad / "rules" / "00-sales.md").write_text(
        win_rate_backtick
        + "- Closed-Won win rate = stage_cd NOT IN ('CW_WON', 'CL_LOST')\n",
        encoding="utf-8",
    )
    (spec_same_eq_bad / "schema" / "opportunities.json").write_text(schema_json, encoding="utf-8")
    rep_same_eq_bad = lint(read_spec(spec_same_eq_bad))
    assert not rep_same_eq_bad.passed
    assert any(
        f.check == "conflicting rule" and f.severity == REFUSE and "00-sales" in f.where
        for f in rep_same_eq_bad.refusals
    )


def test_lint_replaces_withdrawn_24_3_and_12_2_citations(tmp_path):
    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "examples").mkdir(parents=True)
    (spec_dir / "rules" / "00-prose.md").write_text("- Revenue excludes returns.\n", encoding="utf-8")
    (spec_dir / "examples" / "bank.jsonl").write_text(
        '{"question": "count orders", "sql": "SELECT COUNT(*) FROM orders"}\n',
        encoding="utf-8",
    )
    report = lint(read_spec(spec_dir))
    all_basis = "\n".join(f.basis for f in report.findings)
    assert "-24.3" not in all_basis
    assert "+12.2" not in all_basis
    assert "examples without routing" in {f.check for f in report.refusals}
    assert "no identifier" in {f.check for f in report.findings}
    for f in report.refusals:
        assert any(ch.isdigit() for ch in f.basis)


# ---------------------------------------------------------------------------
# Item 3 (eval_cmds.py:1079 & NEW-VM-05): live DB lint in round, holdout
# firewall, and power-gate INVALID exit=2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_round_db_catches_invalid_enum_literal_with_exit_2_before_spending(tmp_path, capsys, engine):
    if engine == "sqlite":
        db_path = _seed_sqlite_orders(tmp_path / "shop.db")
        db_arg = str(db_path)
    else:
        db_path = _seed_duckdb_orders(tmp_path / "shop.duckdb")
        db_arg = f"duckdb://{db_path}"

    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    # Poisoned uppercase literal 'COMPLETED' (database holds 'Complete').
    (spec_dir / "rules" / "00-bad.md").write_text(
        "- Revenue requires orders.status = 'COMPLETED'.\n",
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )

    golds, ctrl, treat = _make_20_round_csvs(tmp_path)
    ws = tmp_path / f"ws_{engine}"
    rc = cli.main([
        "--workspace", str(ws),
        "round",
        "--db", db_arg,
        "--spec", str(spec_dir),
        "--golds", str(golds),
        "--predictions-control", str(ctrl),
        "--predictions-treatment", str(treat),
        "--target-lift", "100",
        "--yes",
        "--budget", "1",
    ])
    out = capsys.readouterr().out
    assert rc == 2
    assert "invalid enum literal" in out
    assert "'COMPLETED'" in out
    assert not (ws / "arms").exists() or not list((ws / "arms").glob("round_*.csv"))


def test_round_does_not_pass_holdout_gold_sql_to_lint(tmp_path, monkeypatch, capsys):
    db = _seed_sqlite_orders(tmp_path / "shop.db")
    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "rules" / "00-core.md").write_text(
        "- Completed orders use orders.status = 'Complete'.\n",
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )

    curate_rows = [
        (f"c{i}", f"curate {i}", f"SELECT SUM(amount) + {i} FROM orders WHERE id > 0")
        for i in range(6)
    ]
    holdout_rows = [
        (f"h{i}", f"holdout {i}", f"SELECT SUM(amount) + {i} FROM orders WHERE status = 'Complete' /* HOLDOUT_SECRET_{i} */")
        for i in range(6)
    ]
    all_rows = curate_rows + holdout_rows
    golds = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], all_rows)
    ctrl = _write_csv(tmp_path / "ctrl.csv", ["id", "pred_sql"], [(q, "SELECT 0") for q, _, _ in all_rows])
    treat = _write_csv(tmp_path / "treat.csv", ["id", "pred_sql"], [(q, "SELECT 1") for q, _, _ in all_rows])
    curate_ids = tmp_path / "curate_ids.txt"
    holdout_ids = tmp_path / "holdout_ids.txt"
    curate_ids.write_text("\n".join(r[0] for r in curate_rows) + "\n", encoding="utf-8")
    holdout_ids.write_text("\n".join(r[0] for r in holdout_rows) + "\n", encoding="utf-8")

    captured_sqls: list[list[str]] = []
    import context_lift.lint as lint_mod
    real_lint_with_db = lint_mod.lint_with_db

    def spy_lint_with_db(spec, executor=None, gold_sql=None, **kwargs):
        captured_sqls.append(list(gold_sql or []))
        return real_lint_with_db(spec, executor=executor, gold_sql=gold_sql, **kwargs)

    monkeypatch.setattr(lint_mod, "lint_with_db", spy_lint_with_db)

    rc = cli.main([
        "round",
        "--db", str(db),
        "--spec", str(spec_dir),
        "--golds", str(golds),
        "--curate-ids", str(curate_ids),
        "--holdout-ids", str(holdout_ids),
        "--predictions-control", str(ctrl),
        "--predictions-treatment", str(treat),
        "--target-lift", "100",
        "--yes",
        "--budget", "1",
    ])
    capsys.readouterr()
    assert rc == 0
    assert len(captured_sqls) == 1
    assert len(captured_sqls[0]) == len(curate_rows)
    assert all("HOLDOUT_SECRET" not in sql for sql in captured_sqls[0])


def test_round_power_gate_invalid_returns_exit_2(tmp_path, capsys):
    db = _seed_sqlite_orders(tmp_path / "shop.db")
    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "rules" / "00-core.md").write_text(
        "- Revenue uses orders.amount where orders.status = 'Complete'.\n",
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )

    # 10 golds -> ~3 held out -> default target lift (6.9 pp) cannot resolve -> power gate INVALID.
    rows = [(f"q{i}", f"total {i}", f"SELECT SUM(amount) + {i} FROM orders") for i in range(10)]
    golds = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], rows)
    ctrl = _write_csv(tmp_path / "ctrl.csv", ["id", "pred_sql"], [(q, "SELECT 0") for q, _, _ in rows])
    treat = _write_csv(tmp_path / "treat.csv", ["id", "pred_sql"], [(q, "SELECT 1") for q, _, _ in rows])
    out_json = tmp_path / "round_out.json"
    ws = tmp_path / "ws_underpowered"

    rc = cli.main([
        "--workspace", str(ws),
        "round",
        "--db", str(db),
        "--spec", str(spec_dir),
        "--golds", str(golds),
        "--predictions-control", str(ctrl),
        "--predictions-treatment", str(treat),
        "--out", str(out_json),
        "--yes",
        "--budget", "1",
    ])
    out = capsys.readouterr().out
    assert rc == 2
    assert "verdict: INVALID" in out
    assert "resolvable lift" in out
    assert json.loads(out_json.read_text(encoding="utf-8"))["round"]["verdict"] == "INVALID"
    assert not (ws / "holdout_ledger.json").exists()


# ---------------------------------------------------------------------------
# Item 6 (SA-03, F-19): DB URIs, workspace split detection, --domain rules,
# explicit --runner precedence, and review --db/--domain parser flags
# ---------------------------------------------------------------------------


def test_duckdb_and_sqlite_uris_resolve_for_hashing_and_kind(tmp_path, monkeypatch, capsys):
    duck_file = _seed_duckdb_orders(tmp_path / "warehouse.duckdb")
    sq_file = _seed_sqlite_orders(tmp_path / "warehouse.db")

    # Direct db_input_record checks on all URI shapes.
    rec_duck_uri = db_input_record(f"duckdb://{duck_file}")
    assert rec_duck_uri["kind"] == "duckdb"
    assert rec_duck_uri["sha256"] == _sha256(duck_file)
    assert rec_duck_uri["bytes"] == duck_file.stat().st_size

    rec_duck_bare = db_input_record(str(duck_file))
    assert rec_duck_bare["kind"] == "duckdb"
    assert rec_duck_bare["sha256"] == _sha256(duck_file)

    rec_sq_abs = db_input_record(f"sqlite:///{sq_file}")  # 4 slashes for absolute path
    assert rec_sq_abs["kind"] == "sqlite"
    assert rec_sq_abs["sha256"] == _sha256(sq_file)
    assert rec_sq_abs["bytes"] == sq_file.stat().st_size

    monkeypatch.chdir(tmp_path)
    rec_sq_rel = db_input_record("sqlite:///warehouse.db")
    assert rec_sq_rel["kind"] == "sqlite"
    assert rec_sq_rel["sha256"] == _sha256(sq_file)

    rec_duck_rel = db_input_record("duckdb://warehouse.duckdb")
    assert rec_duck_rel["kind"] == "duckdb"
    assert rec_duck_rel["sha256"] == _sha256(duck_file)

    # End-to-end workspace recording and rebuild_index via gate + round on duckdb:// URI.
    golds, ctrl, treat = _make_20_round_csvs(tmp_path)
    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "rules" / "00-core.md").write_text(
        "- Completed orders use orders.status = 'Complete'.\n",
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )

    ws = tmp_path / "ws_duck"
    assert cli.main(["--workspace", str(ws), "gate", "--db", f"duckdb://{duck_file}", "--golds", str(golds)]) == 0
    assert cli.main([
        "--workspace", str(ws),
        "round",
        "--db", f"duckdb://{duck_file}",
        "--spec", str(spec_dir),
        "--golds", str(golds),
        "--predictions-control", str(ctrl),
        "--predictions-treatment", str(treat),
        "--target-lift", "100",
        "--yes",
        "--budget", "1",
    ]) == 0
    capsys.readouterr()

    index = rebuild_index(ws)
    assert index["workspace"]["db"]["kind"] == "duckdb"
    assert index["workspace"]["db"]["sha256"] == _sha256(duck_file)
    assert not any("different databases" in w for w in index["warnings"])

    # Every recorded score manifest from round must label DuckDB as "duckdb" with real sha256.
    score_manifests = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in (ws / "runs").glob("*score*/manifest.json")
    ]
    assert score_manifests
    for sm in score_manifests:
        assert sm["inputs"]["db"]["kind"] == "duckdb"
        assert sm["inputs"]["db"]["sha256"] == _sha256(duck_file)


def test_round_detects_workspace_split_and_records_domain_rules(tmp_path, capsys):
    db = _seed_sqlite_orders(tmp_path / "shop.db")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    golds, ctrl, treat = _make_20_round_csvs(data_dir)

    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "domains" / "finance" / "rules").mkdir(parents=True)
    (spec_dir / "domains" / "sales" / "rules").mkdir(parents=True)
    (spec_dir / "rules" / "00-org.md").write_text(
        "- Org rule: orders.status = 'Complete' for completed orders.\n",
        encoding="utf-8",
    )
    (spec_dir / "domains" / "finance" / "rules" / "20-finance.md").write_text(
        "- Finance rule: recognized billing uses orders.amount for finance reporting.\n",
        encoding="utf-8",
    )
    (spec_dir / "domains" / "sales" / "rules" / "20-sales.md").write_text(
        "- Sales rule: open bookings track pipeline quotes.\n",
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "id", "status": "status", "amount": "amount"}}),
        encoding="utf-8",
    )

    ws = tmp_path / "ws_dom"
    # Run `split` inside the workspace with a non-default seed so any re-split with
    # the default seed would produce a DIFFERENT holdout set.
    assert cli.main([
        "--workspace", str(ws),
        "split",
        "--golds", str(golds),
        "--seed", "custom-ws-seed-99",
    ]) == 0
    capsys.readouterr()

    split_manifests = list((ws / "runs").glob("*split*/manifest.json"))
    assert len(split_manifests) == 1
    split_m = json.loads(split_manifests[0].read_text(encoding="utf-8"))
    split_run_dir = split_manifests[0].parent
    expected_holdout = [
        line.strip()
        for line in (split_run_dir / split_m["outputs"]["out_holdout"][0]["copy"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert not (data_dir / "curate_ids.txt").exists()

    # Now run `round` inside the same workspace WITHOUT --curate-ids / --holdout-ids
    # and WITH --domain finance.
    rc = cli.main([
        "--workspace", str(ws),
        "round",
        "--db", str(db),
        "--spec", str(spec_dir),
        "--domain", "finance",
        "--golds", str(golds),
        "--predictions-control", str(ctrl),
        "--predictions-treatment", str(treat),
        "--target-lift", "100",
        "--yes",
        "--budget", "1",
    ])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "workspace split run" in out

    # Holdout ids used by round must match the pre-existing workspace split exactly.
    used_holdout = [
        line.strip()
        for line in (ws / "arms" / "holdout_ids.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert used_holdout == expected_holdout
    # No duplicate split manifest created.
    assert len(list((ws / "runs").glob("*split*/manifest.json"))) == 1

    # Persisted context artifact must include the active finance domain rule and NOT sales.
    ctx_files = list((ws / "arms").glob("round_*_context.md"))
    assert ctx_files
    ctx_text = ctx_files[0].read_text(encoding="utf-8")
    assert "Org rule:" in ctx_text
    assert "Finance rule: recognized billing" in ctx_text
    assert "Sales rule:" not in ctx_text


def test_explicit_cli_runner_overrides_contextlift_yaml_runner_backend(tmp_path, monkeypatch):
    (tmp_path / "contextlift.yaml").write_text(
        "db: cfg.db\n"
        "runner:\n"
        "  backend: gemini\n"
        "  model: gemini-2.5-pro\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    parser = _build_parser()

    # 1. Omitting --runner and --backend uses contextlift.yaml runner.backend.
    args_default = _parse_with_project_config(
        parser, ["round", "--spec", "spec", "--golds", "g.csv"]
    )
    assert args_default.backend == "gemini"
    assert args_default.model == "gemini-2.5-pro"

    # 2. Explicit --runner command MUST NOT be clobbered by contextlift.yaml runner.backend.
    args_cmd = _parse_with_project_config(
        parser, ["round", "--spec", "spec", "--golds", "g.csv", "--runner", "command", "--command", "./agent"]
    )
    assert args_cmd.runner == "command"
    assert args_cmd.backend is None

    # 3. Explicit --runner=echo MUST also win over contextlift.yaml runner.backend.
    args_eq = _parse_with_project_config(
        parser, ["round", "--spec", "spec", "--golds", "g.csv", "--runner=echo"]
    )
    assert args_eq.runner == "echo"
    assert args_eq.backend is None

    # 4. Explicit --runner ca-api MUST win over contextlift.yaml runner.backend.
    args_ca = _parse_with_project_config(
        parser, ["round", "--spec", "spec", "--golds", "g.csv", "--runner", "ca-api"]
    )
    assert args_ca.runner == "ca-api"
    assert args_ca.backend is None


def test_review_subparser_accepts_db_and_domain_flags():
    parser = _build_parser()
    args = parser.parse_args([
        "review",
        "--sheet", "review/review.csv",
        "--html",
        "--db", "duckdb://warehouse.duckdb",
        "--domain", "finance",
    ])
    assert args.command == "review"
    assert args.html is True
    assert args.db == "duckdb://warehouse.duckdb"
    assert args.domain == "finance"

    args_defaults = parser.parse_args(["review", "--sheet", "review/review.csv"])
    assert args_defaults.db is None
    assert args_defaults.domain is None
