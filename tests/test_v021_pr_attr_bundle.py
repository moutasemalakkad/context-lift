# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Targeted v0.2.1 regression tests for pr_summary.py, attribute.py (S9 & U-08),
and bundle.py presentation & LATEST_GA_MODEL cleanup.
"""
from __future__ import annotations

import csv
import dataclasses
import json
import pathlib
import re
import sqlite3

import pytest

from context_lift.ablate import ablate
from context_lift.attribute import attribute, parse_rules
from context_lift.bundle import collect, render
from context_lift.cli import main
from context_lift.harness import EvalReport, QuestionResult
from context_lift.metrics import proportion
from context_lift.pr_summary import (
    PR_COMMENT_MARKER,
    build_pr_summary,
    format_pr_summary,
    load_pr_summary_inputs,
)

from context_lift.bundle import BUNDLE_HTML_CSP

STRICT_CSP = (
    '<meta http-equiv="Content-Security-Policy" '
    f'content="{BUNDLE_HTML_CSP}">'
)


def _eval_report(
    outcomes: list[tuple[str, bool]],
    details: dict[str, str] | None = None,
) -> EvalReport:
    detail_map = details or {}
    results = [
        QuestionResult(
            id=qid,
            question=f"question {qid}",
            verdict="MATCH" if ok else "MISMATCH",
            execution_correct=ok,
            adjusted_correct=ok,
            judged=False,
            judge_verdict="",
            detail=detail_map.get(qid, ""),
        )
        for qid, ok in outcomes
    ]
    k = sum(1 for _, ok in outcomes if ok)
    rate = proportion(k, len(outcomes))
    return EvalReport(
        results=results,
        n_total=len(outcomes),
        n_scored=len(outcomes),
        n_excluded=0,
        execution=rate,
        adjusted=rate,
    )


def _band(page: str, n: int) -> str:
    names = {
        1: "band 1: executive summary",
        2: "band 2: steward view",
        3: "band 3: engineer forensics",
    }
    return page.split(f"<!-- {names[n]} -->", 1)[1].split(f"<!-- /band {n} -->", 1)[0]


def _assert_human_writing_style(text: str) -> None:
    assert "\u2014" not in text, "em-dash found"
    assert "\u2013" not in text, "en-dash found"
    for ch in text:
        assert ord(ch) < 0x1F300, f"emoji found: {ch!r}"


# ===========================================================================
# 1. pr_summary.py: filename:line, sorting, schema dedup, Conflict Radar SQL,
#    and literal `domain 'domain'` cleanup
# ===========================================================================


def test_pr_summary_preserves_filename_line_and_sorts_rule_diffs_by_impact():
    # Multi-file context header (`<!-- 00-finance.md -->`) parsed via parse_rules
    # preserves per-file line numbers all the way into pr-summary.
    multi_file_text = (
        "<!-- 00-finance.md -->\n"
        "# Finance\n\n"
        "# line 3\n"
        "# line 4\n"
        "# line 5\n"
        "# line 6\n"
        "# line 7\n"
        "# line 8\n"
        '- "Active ARR" -> subscriptions.mrr_usd\n'
        "\n<!-- 10-sales.md -->\n"
        "# Sales\n"
        '- "Booked Deals" -> deals.booked_amount\n'
    )
    rules = parse_rules(multi_file_text)
    assert rules[0].source_file == "00-finance.md"
    assert rules[0].source_line == 9
    assert rules[0].line_no == 10
    assert rules[1].source_file == "10-sales.md"
    assert rules[1].source_line == 2

    # Unsorted inputs: small fix first, large regression last, bare "line 9" with source_file.
    raw_diffs = [
        {
            "rule": dataclasses.asdict(rules[1]),
            "fixed": [["q1", 1]],
            "broke": [],
            "introduced": ["DEALS.BOOKED_AMOUNT"],
            "signals": ["introduced_identifier"],
        },
        {
            "file": "line 9",
            "source_file": "00-finance.md",
            "rule": dataclasses.asdict(rules[0]),
            "fixed": [],
            "broke": [["q2", 1], ["q3", 2]],
            "introduced": ["SUBSCRIPTIONS.MRR_USD"],
            "signals": ["introduced_identifier"],
        },
        {
            "file": "/tmp/local/rules/20-ops.md",
            "rule": {"id": "R003", "line_no": 4, "text": '- "SLA" -> tickets.sla_hours'},
            "fixed": [["q4", 1], ["q5", 1], ["q6", 1]],
            "broke": [],
            "introduced": ["TICKETS.SLA_HOURS"],
            "signals": ["introduced_identifier"],
        },
        {
            "file": "30-audit.md",
            "rule": {"id": "R004", "line_no": 12, "text": '- "Audit" -> logs.event_id'},
            "fixed": [],
            "broke": [["q9", 1]],
            "introduced": ["LOGS.EVENT_ID"],
            "signals": ["introduced_identifier"],
        },
    ]

    payload = build_pr_summary(rule_diffs=raw_diffs)
    ordered_files = [d["file"] for d in payload["rule_diffs"]]
    # Highest regressions first (2 broke, then 1 broke), then highest fixes (3 fixed, then 1 fixed).
    assert ordered_files == [
        "00-finance.md:9",
        "30-audit.md:12",
        "20-ops.md:4",
        "10-sales.md:2",
    ]

    md = format_pr_summary(payload, fmt="markdown")
    assert "| 00-finance.md:9 |" in md
    assert "| 30-audit.md:12 |" in md
    assert "| 20-ops.md:4 |" in md
    assert "| 10-sales.md:2 |" in md
    assert "| line 9 |" not in md
    assert "/tmp/local/" not in md
    assert md.index("00-finance.md:9") < md.index("30-audit.md:12")
    assert md.index("30-audit.md:12") < md.index("20-ops.md:4")
    assert md.index("20-ops.md:4") < md.index("10-sales.md:2")
    _assert_human_writing_style(md)


def test_pr_summary_deduplicates_referenced_schema_and_drops_prose_words():
    rule_diffs = [
        {
            "file": "00-finance.md",
            "rule": {
                "id": "R001",
                "line_no": 9,
                "text": '- "USD Revenue" -> invoices.net_amount * fx_rates_daily.usd_rate',
                "identifiers": ["fx_rates_daily.usd_rate", "invoices.net_amount"],
            },
            "fixed": [["q1", 1]],
            "broke": [],
            "introduced": ["FX_RATES_DAILY", "FX_RATES_DAILY.USD_RATE", "INVOICES.NET_AMOUNT"],
            "signals": ["introduced_identifier"],
        },
        {
            "file": "01-cleanup.md:3",
            "action": "modified",
            "rule": "Filter active rows using fx_rates_daily",
            "fixed": ["q2"],
            "broke": [],
            "tables": [
                "FX_RATES_DAILY",
                "fx_rates_daily",
                "the",
                "always",
                "filter",
                "Adjusted Net Revenue",
                "non-operating",
                "USD",
            ],
            "columns": ["USD_RATE", "usd_rate", "where", "only", "for", "rows", "e"],
        },
    ]

    payload = build_pr_summary(rule_diffs=rule_diffs)
    first = payload["rule_diffs"][0]
    second = payload["rule_diffs"][1]

    # Case-insensitive dedup keeps lowercase `fx_rates_daily` and `usd_rate` once.
    assert first["tables"] == ["fx_rates_daily", "invoices"]
    assert first["columns"] == ["usd_rate", "net_amount"]
    assert second["tables"] == ["fx_rates_daily"]
    assert second["columns"] == ["usd_rate"]

    md = format_pr_summary(payload, fmt="markdown")
    assert "FX_RATES_DAILY" not in md
    assert "USD_RATE" not in md
    assert "fx_rates_daily" in md
    assert "usd_rate" in md
    for prose_word in ("Adjusted Net Revenue", "always", "filter", "non-operating"):
        schema_cells = [
            line.split("|")[-2].strip()
            for line in md.splitlines()
            if line.startswith("| 0")
        ]
        for cell in schema_cells:
            assert prose_word not in cell


def test_pr_summary_conflict_radar_renders_readable_sql_while_blocking_xss_and_mentions():
    conflicts = [
        {
            "severity": "REFUSE",
            "check": "conflicting rule",
            "where": "00-finance.md:4 vs 10-sales.md:7",
            "detail": (
                "org requires orders.amount >= 1000 and orders.discount <= 0.15 "
                "and orders.status <> 'void' while sales requires orders.status != 'cancelled' "
                "and COUNT(*) >= 3"
            ),
        },
        {
            "severity": "WARN",
            "check": "cross-domain divergence",
            "where": "Active @team | <img src=x onerror=alert(1)>",
            "detail": (
                "threshold >= 100 <script>alert(1)</script> <!-- contextlift-pr-summary --> --> "
                "@security-team | `score <= 6` and `<script>bad()</script>`"
            ),
        },
    ]

    md = format_pr_summary(fmt="markdown", conflicts=conflicts)

    # Readable backticked SQL comparisons with zero ugly &gt;= / &lt;= / &lt;&gt; walls
    assert "`orders.amount >= 1000`" in md
    assert "`orders.discount <= 0.15`" in md
    assert "`orders.status <> 'void'`" in md
    assert "`orders.status != 'cancelled'`" in md
    assert "`COUNT(*) >= 3`" in md
    assert "`threshold >= 100`" in md
    assert "`score <= 6`" in md
    assert "&gt;=" not in md
    assert "&lt;=" not in md
    assert "&lt;&gt;" not in md

    # R2-02 XSS, HTML comment marker, @mention, and table-pipe safety preserved
    assert md.startswith(PR_COMMENT_MARKER + "\n")
    assert md.count("<!--") == 1
    assert md.count("-->") == 1
    assert "<script>" not in md
    assert "<img" not in md
    assert "&lt;script&gt;" in md
    assert "&lt;img" in md
    assert "@team" not in md
    assert "@security-team" not in md
    assert "\\|" in md
    _assert_human_writing_style(md)


def test_pr_summary_eliminates_literal_domain_domain_labels(tmp_path):
    lint_json = tmp_path / "lint.json"
    lint_json.write_text(
        json.dumps({
            "passed": True,
            "findings": [
                {
                    "check": "cross-domain divergence",
                    "severity": "WARN",
                    "where": "Active Customer (org vs domain)",
                    "detail": (
                        "domain 'domain' (domains/finance/vocabulary/terms.yaml) overrides org "
                        "definition (vocabulary:org/Active Customer) for 'Active Customer': "
                        "org='paid_at >= CURRENT_DATE - 90' vs domain='paid_at >= CURRENT_DATE - 30'."
                    ),
                    "basis": "domain override",
                },
                {
                    "check": "cross-domain divergence",
                    "severity": "WARN",
                    "where": "Net Revenue (org vs domain)",
                    "detail": (
                        "domain 'domain' (vocabulary/finance.yaml) overrides org definition: "
                        "org='gross' vs domain='net'."
                    ),
                    "basis": "domain override",
                },
                {
                    "check": "cross-domain divergence",
                    "severity": "WARN",
                    "where": "Churn Rate (org vs domain)",
                    "detail": "domain 'domain' (vocabulary:domain/Churn Rate) overrides org definition.",
                    "basis": "domain override",
                },
            ],
        }),
        encoding="utf-8",
    )

    # Without --domain: first two infer `finance` from path; third avoids tautology `domain 'domain'`.
    summary_inferred = load_pr_summary_inputs(lint_path=lint_json)
    md_inferred = format_pr_summary(summary_inferred, fmt="markdown")
    assert "domain 'domain'" not in md_inferred
    assert "Active Customer (org vs finance)" in md_inferred
    assert "domain 'finance'" in md_inferred
    assert "Net Revenue (org vs finance)" in md_inferred
    assert "domain-tier vocabulary" in md_inferred

    # With explicit --domain finance: every conflict resolves cleanly to `finance`.
    summary_scoped = load_pr_summary_inputs(lint_path=lint_json, domain="finance")
    md_scoped = format_pr_summary(summary_scoped, fmt="markdown")
    assert "domain 'domain'" not in md_scoped
    assert "Churn Rate (org vs finance)" in md_scoped
    assert "vocabulary:finance/Churn Rate" in md_scoped


# ===========================================================================
# 2. attribute.py: S9 shared utility/lookup gating & U-08 polarity matching
# ===========================================================================


def test_s9_shared_fx_and_company_code_does_not_blame_unrelated_metric_rules():
    context = """\
<!-- 00-finance.md -->
- "Active ARR" -> SUM(subscriptions.mrr_local * fx_rates_daily.usd_rate) * 12 WHERE subscriptions.status = 'ACTIVE' AND subscriptions.company_code != '00999'
- "Adjusted Net Revenue" -> SUM(invoices.net_amount * fx_rates_daily.usd_rate) WHERE invoices.invoice_type = 'STANDARD' AND invoices.company_code != '00999'
- "Intercompany Filter" -> Exclude rows where ledger_entries.company_code = '00999'
"""
    rules = parse_rules(context)

    # q03: unrelated marketing spend query joining fx_rates_daily + company_code -> MUST NOT blame Active ARR or Adjusted Net Revenue
    # q06: invoice freight query touching invoices + fx_rates_daily + company_code (NOT net_amount / invoice_type) -> MUST NOT blame Adjusted Net Revenue or Active ARR
    # q09: extra-column mismatch adding currency_code to SELECT on subscriptions -> MUST NOT blame Adjusted Net Revenue or Active ARR
    # q10: genuine regression where Adjusted Net Revenue introduced wrong invoices.invoice_type = 'STANDARD' -> MUST blame Adjusted Net Revenue
    ab = ablate(
        _eval_report([("q03", True), ("q06", True), ("q09", True), ("q10", True)]),
        _eval_report(
            [("q03", False), ("q06", False), ("q09", False), ("q10", False)],
            details={"q09": "different column count: gold 2, prediction 3"},
        ),
    )

    sql_without = {
        "q03": "SELECT region, SUM(m.spend_local) FROM marketing_spend m GROUP BY region",
        "q06": "SELECT i.country, SUM(i.freight_local) FROM invoices i GROUP BY i.country",
        "q09": "SELECT s.region, SUM(s.mrr_local) FROM subscriptions s GROUP BY s.region",
        "q10": "SELECT i.region, SUM(i.net_amount) FROM invoices i GROUP BY i.region",
    }
    sql_with = {
        "q03": (
            "SELECT m.region, SUM(m.spend_local * fx.usd_rate) "
            "FROM marketing_spend m JOIN fx_rates_daily fx ON m.ccy = fx.ccy "
            "WHERE m.company_code != '00999' GROUP BY m.region"
        ),
        "q06": (
            "SELECT i.country, SUM(i.freight_local * fx.usd_rate) "
            "FROM invoices i JOIN fx_rates_daily fx ON i.ccy = fx.ccy "
            "WHERE i.company_code != '00999' GROUP BY i.country"
        ),
        "q09": (
            "SELECT s.region, s.company_code, SUM(s.mrr_local) "
            "FROM subscriptions s GROUP BY s.region, s.company_code"
        ),
        "q10": (
            "SELECT i.region, SUM(i.net_amount) FROM invoices i "
            "WHERE i.invoice_type = 'STANDARD' GROUP BY i.region"
        ),
    }

    report = attribute(
        ab,
        sql_without,
        sql_with,
        rules,
        failure_details={"q09": "different column count: gold 2, prediction 3"},
    )

    blamed_by_phrase = {imp.rule.phrase: [q for q, _ in imp.broke] for imp in report.impacts}
    assert "active arr" not in blamed_by_phrase
    assert blamed_by_phrase.get("adjusted net revenue") == ["q10"]
    unattr_broke = {q for q, _ in report.unattributed_broke}
    assert {"q03", "q06", "q09"} <= unattr_broke


def test_s9_metric_rule_with_only_fx_dotted_identifier_not_blamed_on_unrelated_query():
    # Even when a metric rule only dotted fx_rates_daily.usd_rate in prose,
    # it must not be blamed for an unrelated table query; a dedicated FX rule IS blamed.
    context = """\
- "Active ARR" -> MRR * 12 converted to USD using fx_rates_daily.usd_rate
- "USD FX Conversion" -> join fx_rates_daily.usd_rate for USD amounts
"""
    rules = parse_rules(context)
    ab = ablate(_eval_report([("q03", True)]), _eval_report([("q03", False)]))
    report = attribute(
        ab,
        sql_without={"q03": "SELECT SUM(o.opex_local) FROM opex_actuals o"},
        sql_with={
            "q03": (
                "SELECT SUM(o.opex_local * fx.usd_rate) "
                "FROM opex_actuals o JOIN fx_rates_daily fx ON o.ccy = fx.ccy"
            )
        },
        rules=rules,
        questions={"q03": "What is total operating expense in USD?"},
    )
    blamed = [imp.rule.phrase for imp in report.impacts if imp.broke]
    assert "active arr" not in blamed
    assert blamed == ["usd fx conversion"]


def test_u08_negative_phrase_rules_are_not_credited_for_positive_value_fixes():
    context = """\
- "non-carcinogenic" -> molecule.label = '-'
- "not active" -> accounts.status = 'inactive'
- "exclude cancelled" -> orders.status != 'cancelled'
- "inactive users" -> users.is_active = 0
- "non-operating" -> ledger.category = 'non_operating'
"""
    rules = parse_rules(context)

    # Positive fixes that MUST NOT credit any of the negated rules above
    ab_pos = ablate(
        _eval_report([("q1", False), ("q2", False), ("q3", False), ("q4", False), ("q5", False), ("q6", False)]),
        _eval_report([("q1", True), ("q2", True), ("q3", True), ("q4", True), ("q5", True), ("q6", True)]),
    )
    rep_pos = attribute(
        ab_pos,
        sql_without={
            "q1": "SELECT COUNT(*) FROM molecule",
            "q2": "SELECT COUNT(*) FROM molecule WHERE label = 'positive'",
            "q3": "SELECT COUNT(*) FROM accounts",
            "q4": "SELECT COUNT(*) FROM orders",
            "q5": "SELECT COUNT(*) FROM users",
            "q6": "SELECT SUM(amount) FROM ledger",
        },
        sql_with={
            "q1": "SELECT COUNT(*) FROM molecule WHERE label = '+'",
            "q2": "SELECT COUNT(*) FROM molecule WHERE label = '+'",
            "q3": "SELECT COUNT(*) FROM accounts WHERE status = 'active'",
            "q4": "SELECT COUNT(*) FROM orders WHERE status = 'cancelled'",
            "q5": "SELECT COUNT(*) FROM users WHERE is_active = 1",
            "q6": "SELECT SUM(amount) FROM ledger WHERE category = 'operating'",
        },
        rules=rules,
    )
    assert rep_pos.impacts == ()
    assert {q for q, _ in rep_pos.unattributed_fixed} == {"q1", "q2", "q3", "q4", "q5", "q6"}

    # Genuine negative fixes matching each rule's polarity MUST be credited
    ab_neg = ablate(
        _eval_report([("n1", False), ("n2", False), ("n3", False), ("n4", False), ("n5", False)]),
        _eval_report([("n1", True), ("n2", True), ("n3", True), ("n4", True), ("n5", True)]),
    )
    rep_neg = attribute(
        ab_neg,
        sql_without={
            "n1": "SELECT COUNT(*) FROM molecule",
            "n2": "SELECT COUNT(*) FROM accounts",
            "n3": "SELECT COUNT(*) FROM orders",
            "n4": "SELECT COUNT(*) FROM users",
            "n5": "SELECT SUM(amount) FROM ledger",
        },
        sql_with={
            "n1": "SELECT COUNT(*) FROM molecule WHERE label = '-'",
            "n2": "SELECT COUNT(*) FROM accounts WHERE status = 'inactive'",
            "n3": "SELECT COUNT(*) FROM orders WHERE status != 'cancelled'",
            "n4": "SELECT COUNT(*) FROM users WHERE is_active = 0",
            "n5": "SELECT SUM(amount) FROM ledger WHERE category = 'non_operating'",
        },
        rules=rules,
    )
    credited_by_phrase = {imp.rule.phrase: [q for q, _ in imp.fixed] for imp in rep_neg.impacts}
    assert credited_by_phrase == {
        "non-carcinogenic": ["n1"],
        "not active": ["n2"],
        "exclude cancelled": ["n3"],
        "inactive users": ["n4"],
        "non-operating": ["n5"],
    }


def test_u08_bullet_non_carcinogenic_without_quotes_not_credited_for_plus_label():
    rules = parse_rules("- non-carcinogenic molecules refers to molecule.label = '-'\n")
    ab = ablate(_eval_report([("q1", False)]), _eval_report([("q1", True)]))
    rep = attribute(
        ab,
        sql_without={"q1": "SELECT COUNT(*) FROM molecule"},
        sql_with={"q1": "SELECT COUNT(*) FROM molecule WHERE molecule.label = '+'"},
        rules=rules,
    )
    assert rep.impacts == ()
    assert rep.unattributed_fixed == (("q1", 1),)


# ===========================================================================
# 3. bundle.py: Band 1 holdout rate & lift, LATEST_GA_MODEL cleanup,
#    rules table filename/IDs/overlap note, zero-JS strict CSP
# ===========================================================================


def _write_csv(path: pathlib.Path, header: list[str], rows: list[tuple]) -> str:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return str(path)


def test_bundle_band1_surfaces_holdout_lift_omits_latest_ga_model_and_clarifies_rules(tmp_path, capsys):
    duckdb = pytest.importorskip("duckdb")
    db_path = tmp_path / "finance.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute("CREATE TABLE orders (id INT, status VARCHAR, amount DOUBLE)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [(1, "Complete", 100.0), (2, "Cancelled", 40.0), (3, "Complete", 60.0)],
    )
    con.close()

    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "rules" / "00-finance.md").write_text(
        '# Finance rules\n- "Completed Revenue" -> orders.status\n',
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "", "status": "", "amount": ""}}),
        encoding="utf-8",
    )

    rows = [
        (f"q{i:02d}", f"completed revenue plus {i}", f"SELECT SUM(amount) + {i} FROM orders WHERE status = 'Complete'")
        for i in range(20)
    ]
    golds_csv = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], rows)
    ctrl_csv = _write_csv(
        tmp_path / "ctrl.csv",
        ["id", "pred_sql"],
        [(qid, "SELECT SUM(amount) FROM orders") for qid, _, _ in rows],
    )
    # Treatment fixes every question except q00 (breaks nothing, fixes all holdout rows)
    treat_csv = _write_csv(
        tmp_path / "treat.csv",
        ["id", "pred_sql"],
        [(qid, f"SELECT SUM(amount) + {i} FROM orders WHERE orders.status = 'Complete'")
         for i, (qid, _, _) in enumerate(rows)],
    )

    ws = tmp_path / "ws"
    rc_round = main([
        "--workspace", str(ws),
        "round",
        "--db", str(db_path),
        "--spec", str(spec_dir),
        "--golds", golds_csv,
        "--predictions-control", ctrl_csv,
        "--predictions-treatment", treat_csv,
        "--target-lift", "100",
        "--yes",
        "--budget", "1",
    ])
    assert rc_round == 0
    capsys.readouterr()

    assert main(["--workspace", str(ws), "bundle"]) == 0
    capsys.readouterr()

    page = (ws / "verdict.html").read_text(encoding="utf-8")
    verdict = json.loads((ws / "verdict.json").read_text(encoding="utf-8"))

    # Strict zero-JS CSP preserved byte-identically
    assert STRICT_CSP in page
    assert "<script" not in page.lower()
    assert not re.search(r"\son[a-z]+\s*=", page)
    assert "javascript:" not in page.lower()

    # Band 1 surfaces holdout/reserved rate & lift directly on the top fold
    band1 = _band(page, 1)
    assert verdict["holdout_readings"], "expected holdout reading from round"
    hr = verdict["holdout_readings"][-1]
    assert "Reserved (holdout) questions" in band1
    assert hr["without_text"] in band1
    assert hr["with_text"] in band1
    assert hr["lift_text"] in band1
    # Zero McNemar / arm jargon on Band 1
    assert "McNemar" not in band1
    assert not re.search(r"\barms?\b", re.sub(r"<[^>]+>", " ", band1), re.I)

    # Offline CSV / DuckDB bundle must NOT print synthetic "model LATEST_GA_MODEL"
    assert "LATEST_GA_MODEL" not in page
    assert "custom / offline predictions" in page

    # Steward view: rules table shows filename + consistent R001 ID + overlap note
    band2 = _band(page, 2)
    assert "(rules can overlap multiple questions)" in band2
    assert "R001" in band2
    assert verdict["context_file"] in band2
    assert f"{verdict['context_file']}:" in band2

    # Zero em-dashes, en-dashes, or emojis in rendered prose
    prose = re.sub(r"<style>.*?</style>|<pre[^>]*>.*?</pre>|<code>.*?</code>", "", page, flags=re.S)
    _assert_human_writing_style(prose)


def test_bundle_rules_table_shows_filename_line_and_overlap_note_when_one_rule_fixes_and_breaks(tmp_path, capsys):
    db_path = tmp_path / "shop.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE emp (name TEXT, age INT)")
    con.executemany("INSERT INTO emp VALUES (?, ?)", [("ann", 30), ("bob", 40)])
    con.commit()
    con.close()

    rules_file = tmp_path / "00-hr.md"
    rules_file.write_text(
        '- "staff" -> emp.name\n'
        "- Always round ages down.\n",
        encoding="utf-8",
    )
    base_csv = _write_csv(
        tmp_path / "base.csv",
        ["id", "question", "gold_sql", "pred_sql"],
        [
            ("q1", "Who works here?", "SELECT name FROM emp", "SELECT age FROM emp"),
            ("q2", "How old is everyone?", "SELECT age FROM emp", "SELECT age FROM emp"),
        ],
    )
    cand_csv = _write_csv(
        tmp_path / "cand.csv",
        ["id", "question", "gold_sql", "pred_sql"],
        [
            ("q1", "Who works here?", "SELECT name FROM emp", "SELECT name FROM emp"),
            ("q2", "How old is everyone?", "SELECT age FROM emp", "SELECT name FROM emp"),
        ],
    )

    ws = tmp_path / "ws"
    W = ["--workspace", str(ws)]
    assert main(W + ["import", "--predictions", base_csv]) == 0
    assert main(W + ["score", "--db", str(db_path), "--timeout", "60", "--predictions", base_csv]) == 0
    assert main(W + ["import", "--predictions", cand_csv, "--context", str(rules_file)]) == 0
    assert main(W + ["score", "--db", str(db_path), "--timeout", "60", "--predictions", cand_csv]) == 0
    capsys.readouterr()

    verdict = collect(ws)
    # Simulate stale manifest metadata carrying LATEST_GA_MODEL on an offline CSV run
    verdict["candidate"]["backend"] = "csv"
    verdict["candidate"]["model"] = "LATEST_GA_MODEL"
    verdict["n_holdout"] = 6
    verdict["holdout_looks"] = 1
    verdict["holdout_readings"] = [{
        "run_id": "20261203-000000-ablate",
        "command": "ablate",
        "word": "REAL GAIN",
        "p_text": "0.031",
        "without_text": "16.7%",
        "with_text": "100.0%",
        "lift_text": "+83.3 pts",
        "lift_interval_text": "[+37.0, +100.0]",
        "fixed": 5,
        "broke": 0,
        "n_questions": 6,
        "n_reps": 1,
        "sentences": [],
    }]

    page = render(verdict)
    assert STRICT_CSP in page
    assert "<script" not in page.lower()
    assert "LATEST_GA_MODEL" not in page
    assert "custom / offline predictions" in page

    # Band 1 surfaces holdout rate & lift cleanly without jargon
    band1 = _band(page, 1)
    assert "16.7%" in band1
    assert "100.0%" in band1
    assert "+83.3 pts" in band1
    assert "McNemar" not in band1
    assert not re.search(r"\barms?\b", re.sub(r"<[^>]+>", " ", band1), re.I)

    # Rule health and The rules file both show filename, consistent IDs, and overlap note
    band2 = _band(page, 2)
    health = band2.split("<h2>Rule health</h2>", 1)[1].split("<h2>", 1)[0]
    rules_tbl = band2.split("<h2>The rules file</h2>", 1)[1]
    assert "00-hr.md" in health
    assert "1 credited with a fix" in health and "1 blamed for a break" in health
    assert "(rules can overlap multiple questions)" in health
    assert "R001" in rules_tbl
    assert "00-hr.md:1" in rules_tbl
    assert "00-hr.md:2" in rules_tbl
    assert "(rules can overlap multiple questions)" in rules_tbl

    # Genuine ca_api backend STILL shows model LATEST_GA_MODEL when explicitly ca_api
    verdict_ca = json.loads(json.dumps(verdict))
    verdict_ca["candidate"]["backend"] = "ca_api"
    verdict_ca["candidate"]["model"] = "LATEST_GA_MODEL"
    page_ca = render(verdict_ca)
    assert "model LATEST_GA_MODEL" in page_ca


def test_lint_domain_vocab_tier_domain_uses_concrete_domain_name(tmp_path):
    from context_lift.lint import load_domain_spec

    spec_dir = tmp_path / "spec"
    vocab_dir = spec_dir / "domains" / "finance" / "vocabulary"
    vocab_dir.mkdir(parents=True)
    (vocab_dir / "terms.json").write_text(
        json.dumps([{"name": "Active ARR", "definition": "status = 'ACTIVE'", "tier": "domain"}]),
        encoding="utf-8",
    )
    loaded = load_domain_spec(spec_dir, domain="finance")
    assert loaded.terms and loaded.terms[0].tier == "finance"


# ---------------------------------------------------------------------------
# 5. v0.2.1 polish regressions (Bugs 2 & 4)
# ---------------------------------------------------------------------------


def test_attribute_cli_context_filename_flows_to_pr_summary_and_bare_line_is_idempotent(
    tmp_path, capsys
):
    db_path = tmp_path / "crm.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE crm_opp_hist (opp_id INT, stage_cd TEXT, amount REAL)")
    con.executemany(
        "INSERT INTO crm_opp_hist VALUES (?, ?, ?)",
        [(1, "CW", 100.0), (2, "OPEN", 50.0), (3, "CL", 25.0)],
    )
    con.commit()
    con.close()

    ctx_path = tmp_path / "context_r2.md"
    ctx_path.write_text(
        "# CRM Rules\n"
        "\n"
        "Line 3\n"
        "Line 4\n"
        "Line 5\n"
        "Line 6\n"
        "Line 7\n"
        "- Pipeline stages on crm_opp_hist: Open pipeline = stage_cd NOT IN ('CW', 'CL'); "
        "Closed-Won = stage_cd = 'CW'; Closed-Lost = stage_cd = 'CL'.\n",
        encoding="utf-8",
    )
    base_csv = _write_csv(
        tmp_path / "base.csv",
        ["id", "question", "gold_sql", "pred_sql"],
        [
            (
                "q1",
                "Total Closed-Won amount",
                "SELECT SUM(amount) FROM crm_opp_hist WHERE stage_cd = 'CW'",
                "SELECT SUM(amount) FROM crm_opp_hist",
            )
        ],
    )
    with_csv = _write_csv(
        tmp_path / "with.csv",
        ["id", "question", "gold_sql", "pred_sql"],
        [
            (
                "q1",
                "Total Closed-Won amount",
                "SELECT SUM(amount) FROM crm_opp_hist WHERE stage_cd = 'CW'",
                "SELECT SUM(amount) FROM crm_opp_hist WHERE stage_cd = 'CW'",
            )
        ],
    )

    rc_attr = main([
        "attribute",
        "--db", str(db_path),
        "--timeout", "60",
        "--without-context", base_csv,
        "--with-context", with_csv,
        "--context", str(ctx_path),
        "--json",
    ])
    assert rc_attr == 0
    attr_payload = json.loads(capsys.readouterr().out)
    assert attr_payload["impacts"]
    impact = attr_payload["impacts"][0]
    assert impact["file"] == "context_r2.md:8"
    assert impact["source_file"] == "context_r2.md"
    assert impact["rule"]["source_file"] == "context_r2.md"
    assert impact["rule"]["line_no"] == 8

    attr_json_path = tmp_path / "attr.json"
    attr_json_path.write_text(json.dumps(attr_payload), encoding="utf-8")

    rc_pr = main([
        "pr-summary",
        "--attribution", str(attr_json_path),
        "--format", "markdown",
    ])
    assert rc_pr == 0
    md = capsys.readouterr().out
    assert "| context_r2.md:8 |" in md
    assert "|  |" not in md
    _assert_human_writing_style(md)

    # Without any filename (only line_no=8), double-passing through
    # load_pr_summary_inputs() -> format_pr_summary() must keep "line 8" and never wipe to "".
    bare_payload = json.loads(json.dumps(attr_payload))
    for imp in bare_payload["impacts"]:
        imp.pop("file", None)
        imp.pop("source_file", None)
        imp["rule"].pop("source_file", None)
        imp["rule"].pop("source_line", None)
    bare_path = tmp_path / "bare_attr.json"
    bare_path.write_text(json.dumps(bare_payload), encoding="utf-8")

    summary = load_pr_summary_inputs(attribution_path=bare_path)
    assert summary["rule_diffs"][0]["file"] == "line 8"
    md_bare = format_pr_summary(summary, fmt="markdown")
    assert "| line 8 |" in md_bare
    assert "|  |" not in md_bare


def test_attribute_does_not_leak_prose_dotted_tokens_from_stage_rules():
    from context_lift.attribute import parse_rules

    text = (
        "- Pipeline stages on crm_opp_hist: Open pipeline = stage_cd NOT IN ('CW', 'CL'); "
        "Closed-Won = stage_cd = 'CW'; Closed-Lost = stage_cd = 'CL'.\n"
        "- Open pipeline = 'OPEN'; Closed-Won = 'WON'; Closed-Lost = 'LOST' on crm_opp_hist.\n"
        "- On crm_opp_hist, Closed-Won means stage_cd = 'CW' and Closed-Lost means stage_cd = 'CL'.\n"
    )
    rules = parse_rules(text, source_file="context_r2.md")
    assert len(rules) == 3
    all_ids = {ident for rule in rules for ident in rule.identifiers}
    assert "crm_opp_hist.stage_cd" in all_ids
    for bogus in (
        "crm_opp_hist.pipeline",
        ".Won",
        ".Lost",
        "crm_opp_hist.Won",
        "crm_opp_hist.Lost",
        "crm_opp_hist.is",
        "crm_opp_hist.in",
        "Closed-Won",
        "Closed-Lost",
    ):
        assert bogus not in all_ids, f"bogus prose token leaked into identifiers: {bogus}"
        assert all(not ident.startswith(".") for ident in all_ids)


def test_pr_summary_escape_sql_cell_clean_markdown_spans_and_security():
    from context_lift.pr_summary import _escape_sql_cell

    bold_cmp = _escape_sql_cell("accounts with **>= 3** orders")
    assert "**`>=` 3**" not in bold_cmp
    assert "**`>= 3`**" in bold_cmp

    prose_prep = _escape_sql_cell("accounts with >= 3 active seats")
    assert "`with >= 3`" not in prose_prep
    assert "accounts with `>= 3` active seats" == prose_prep

    sql_fn = _escape_sql_cell("defined as COUNT(*) >= 3 orders")
    assert "defined as `COUNT(*) >= 3` orders" == sql_fn

    bold_fn = _escape_sql_cell("has **COUNT(*) >= 3** orders")
    assert "has **`COUNT(*) >= 3`** orders" == bold_fn

    # Conflict Radar table rendering preserves clean spans while blocking XSS/comments/@mentions/pipes
    summary = build_pr_summary(
        conflicts=[
            {
                "severity": "REFUSE",
                "check": "conflicting rule",
                "where": "sales vs finance",
                "detail": (
                    "term 'loyal' conflicts: 'accounts with **>= 3** orders' vs "
                    "'accounts with >= 5 orders' or COUNT(*) >= 4 "
                    "<script>alert(1)</script> <!-- hide --> @alice | extra"
                ),
            }
        ]
    )
    md = format_pr_summary(summary, fmt="markdown")
    assert "**`>=` 3**" not in md
    assert "`with >= 5`" not in md
    assert "**`>= 3`**" in md
    assert "with `>= 5`" in md
    assert "`COUNT(*) >= 4`" in md
    assert "<script>" not in md
    assert "&lt;script&gt;" in md
    assert "<!-- hide -->" not in md
    assert "&lt;!-- hide --&gt;" in md
    assert "@alice" not in md
    assert "@\u200balice" in md
    assert "\\| extra" in md


def test_bundle_round_workspace_omits_false_standalone_warnings_and_uses_dynamic_version(
    tmp_path, capsys
):
    from context_lift import __version__

    db_path = tmp_path / "shop.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amount REAL)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [(1, "Complete", 100.0), (2, "Void", 50.0)],
    )
    con.commit()
    con.close()

    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "rules" / "00-finance.md").write_text(
        '# Finance rules\n- "Completed Revenue" -> orders.status\n',
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "", "status": "", "amount": ""}}),
        encoding="utf-8",
    )

    rows = [
        (f"q{i:02d}", f"completed revenue plus {i}", f"SELECT SUM(amount) + {i} FROM orders WHERE status = 'Complete'")
        for i in range(20)
    ]
    golds_csv = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], rows)
    ctrl_csv = _write_csv(
        tmp_path / "ctrl.csv",
        ["id", "pred_sql"],
        [(qid, "SELECT SUM(amount) FROM orders") for qid, _, _ in rows],
    )
    treat_csv = _write_csv(
        tmp_path / "treat.csv",
        ["id", "pred_sql"],
        [(qid, f"SELECT SUM(amount) + {i} FROM orders WHERE orders.status = 'Complete'")
         for i, (qid, _, _) in enumerate(rows)],
    )

    ws = tmp_path / "round_ws"
    assert main([
        "--workspace", str(ws),
        "round",
        "--db", str(db_path),
        "--spec", str(spec_dir),
        "--golds", golds_csv,
        "--predictions-control", ctrl_csv,
        "--predictions-treatment", treat_csv,
        "--target-lift", "100",
        "--yes",
        "--budget", "1",
    ]) == 0
    assert main(["--workspace", str(ws), "bundle"]) == 0
    capsys.readouterr()

    page = (ws / "verdict.html").read_text(encoding="utf-8")
    verdict = json.loads((ws / "verdict.json").read_text(encoding="utf-8"))

    # Strict zero-JS CSP and dynamic footer version
    assert STRICT_CSP in page
    assert "<script" not in page.lower()
    assert f"contextlift {__version__}" in page
    assert verdict["contextlift_version"] == __version__

    # No false standalone-ablate warnings when populated by `contextlift round`
    assert verdict["verdict"]["ungated"] is None
    assert verdict["leak"]["status"] == "clean"
    assert verdict["round_gates"] is not None
    assert len(verdict["round_gates"]["gates"]) >= 5

    band2 = _band(page, 2)
    assert "This word comes from one pair of arms" not in band2
    assert "Run <code>contextlift round</code>" not in band2
    assert "The answer key was never checked" not in band2
    assert "Leak check: <b>not run</b>" not in band2
    assert "Gated by <code>contextlift round</code>" in band2
    assert "Answer-key checks in <code>contextlift round</code>" in band2
    assert "Leak check on the context (via <code>contextlift round</code>): <b>clean</b>" in band2

    prose = re.sub(r"<style>.*?</style>|<pre[^>]*>.*?</pre>|<code>.*?</code>", "", page, flags=re.S)
    _assert_human_writing_style(prose)


def test_bundle_band1_safety_never_green_safe_when_holdout_has_regressions(tmp_path, capsys):
    from context_lift.leakage import split_golds

    db_path = tmp_path / "shop.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amount REAL)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [(1, "Complete", 100.0), (2, "Void", 50.0)],
    )
    con.commit()
    con.close()

    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "rules" / "00-finance.md").write_text(
        '# Finance rules\n- "Completed Revenue" -> orders.status\n',
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": "", "status": "", "amount": ""}}),
        encoding="utf-8",
    )

    rows = [
        (f"q{i:02d}", f"completed revenue plus {i}", f"SELECT SUM(amount) + {i} FROM orders WHERE status = 'Complete'")
        for i in range(20)
    ]
    curate_ids, holdout_ids = split_golds([r[0] for r in rows], 0.30, 0)
    assert len(holdout_ids) >= 6
    broke_holdout = set(holdout_ids[:3])
    fixed_holdout = set(holdout_ids[3:])
    base_right_curate = set(curate_ids[:4])

    ctrl_rows = []
    treat_rows = []
    for i, (qid, _q, _gold_sql) in enumerate(rows):
        wrong_sql = "SELECT SUM(amount) FROM orders"
        right_ctrl_sql = f"SELECT SUM(amount) + {i} + 0 FROM orders WHERE status = 'Complete'"
        right_treat_sql = f"SELECT SUM(amount) + {i} FROM orders WHERE orders.status = 'Complete'"
        if qid in broke_holdout:
            # Control right, treatment breaks 3 holdout questions
            ctrl_rows.append((qid, right_ctrl_sql))
            treat_rows.append((qid, wrong_sql))
        elif qid in fixed_holdout:
            # Control wrong, treatment fixes remaining holdout questions
            ctrl_rows.append((qid, wrong_sql))
            treat_rows.append((qid, right_treat_sql))
        elif qid in base_right_curate:
            # Working set has working baseline answers (base_k > 0) and 0 broke
            ctrl_rows.append((qid, right_ctrl_sql))
            treat_rows.append((qid, right_treat_sql))
        else:
            # Working set fixed with 0 broke
            ctrl_rows.append((qid, wrong_sql))
            treat_rows.append((qid, right_treat_sql))

    golds_csv = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], rows)
    ctrl_csv = _write_csv(tmp_path / "ctrl.csv", ["id", "pred_sql"], ctrl_rows)
    treat_csv = _write_csv(tmp_path / "treat.csv", ["id", "pred_sql"], treat_rows)

    ws = tmp_path / "ws_reg"
    assert main([
        "--workspace", str(ws),
        "round",
        "--db", str(db_path),
        "--spec", str(spec_dir),
        "--golds", golds_csv,
        "--predictions-control", ctrl_csv,
        "--predictions-treatment", treat_csv,
        "--holdout-share", "0.30",
        "--seed", "0",
        "--target-lift", "100",
        "--yes",
        "--budget", "1",
    ]) == 0
    assert main(["--workspace", str(ws), "bundle"]) == 0
    capsys.readouterr()

    page = (ws / "verdict.html").read_text(encoding="utf-8")
    verdict = json.loads((ws / "verdict.json").read_text(encoding="utf-8"))

    # Working set broke 0, holdout broke 3
    assert sum(1 for q in verdict["questions"] if q["status"] == "broke") == 0
    hr = verdict["holdout_readings"][-1]
    assert hr["broke"] == 3

    band1 = _band(page, 1)
    safety_card = band1.split("<div class='k'>Safety</div>", 1)[1].split("</div><div class='card", 1)[0]
    assert ">SAFE<" not in safety_card
    assert "<div class='card v-green'><div class='k'>Safety</div>" not in band1
    assert "REGRESSION" in safety_card
    assert "3 broke" in safety_card
    assert "reserved questions" in safety_card
    assert "McNemar" not in band1
    assert not re.search(r"\barms?\b", re.sub(r"<[^>]+>", " ", band1), re.I)
    assert STRICT_CSP in page
    assert "<script" not in page.lower()

    # When holdout has fixed > broke (e.g., 5 fixed, 3 broke), Band 1 Safety card renders amber MIXED (never green SAFE)
    verdict_mixed = json.loads(json.dumps(verdict))
    verdict_mixed["holdout_readings"][-1]["fixed"] = 5
    verdict_mixed["holdout_readings"][-1]["broke"] = 3
    verdict_mixed["holdout_readings"][-1]["n_questions"] = 10
    page_mixed = render(verdict_mixed)
    b1_mixed = _band(page_mixed, 1)
    safety_mixed = b1_mixed.split("<div class='k'>Safety</div>", 1)[1].split("</div><div class='card", 1)[0]
    assert ">SAFE<" not in safety_mixed
    assert "<div class='card v-green'><div class='k'>Safety</div>" not in b1_mixed
    assert "<div class='v amber'>MIXED</div>" in safety_mixed
    assert "3 broke" in safety_mixed
    assert "McNemar" not in b1_mixed
    assert not re.search(r"\barms?\b", re.sub(r"<[^>]+>", " ", b1_mixed), re.I)
