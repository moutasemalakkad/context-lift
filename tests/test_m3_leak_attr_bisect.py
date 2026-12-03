# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Milestone 3 tests for leakage.py (S4, S8, F-01, U-08), attribute.py (S9,
F-11, U-09), and bisect.py (F-14)."""
from __future__ import annotations

import csv
import pathlib
import sqlite3

import pytest

from context_lift.ablate import ablate
from context_lift.attribute import (
    attribute,
    count_rule_lines_without_identifier,
    parse_rules,
)
from context_lift.bisect import (
    DEFAULT_REPS,
    bisect_question,
    broke_in_run,
    find,
    make_reproduces,
    report_pass_counts,
    report_reproduces_break,
    rules_in,
)
from context_lift.executor import ExecResult
from context_lift.export import Spec, TableSchema
from context_lift.harness import EvalReport, QuestionResult, evaluate
from context_lift.leakage import (
    check_leakage,
    normalize_sql,
    question_similarity,
    split_golds,
)
from context_lift.metrics import proportion
from context_lift.round import REPEAT_MARKER, Gold
from context_lift.runners import Arm, CostSheet, Prediction

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _eval_report(outcomes: list[tuple[str, bool | None]]) -> EvalReport:
    results = [
        QuestionResult(
            id=qid,
            question=f"question {qid}",
            verdict="MATCH" if ok is True else ("MISMATCH" if ok is False else "EMPTY_BOTH"),
            execution_correct=ok,
            adjusted_correct=ok,
            judged=False,
            judge_verdict="",
            detail="",
        )
        for qid, ok in outcomes
    ]
    scored = [ok for _, ok in outcomes if ok is not None]
    rate = proportion(sum(1 for ok in scored if ok), len(scored)) if scored else proportion(0, 0)
    return EvalReport(
        results=results,
        n_total=len(outcomes),
        n_scored=len(scored),
        n_excluded=len(outcomes) - len(scored),
        execution=rate,
        adjusted=rate,
    )


# ===========================================================================
# 1. leakage.py: Adversarial SQL twins, paraphrased questions, split stability
# ===========================================================================

ADVERSARIAL_SQL_TWINS: list[tuple[str, str, str]] = [
    (
        "table_alias_rename",
        "SELECT o.user_id, SUM(oi.sale_price) FROM orders o JOIN order_items oi ON o.id = oi.order_id WHERE o.status = 'Complete' GROUP BY o.user_id",
        "SELECT t1.user_id, SUM(t2.sale_price) FROM orders AS t1 INNER JOIN order_items AS t2 ON t2.order_id = t1.id WHERE t1.status = 'Shipped' GROUP BY t1.user_id",
    ),
    (
        "single_table_alias_vs_bare",
        "SELECT region, SUM(amount) FROM sales WHERE year = 2025 GROUP BY region",
        "SELECT s.region, SUM(s.amount) FROM sales AS s WHERE s.year = 2022 GROUP BY s.region",
    ),
    (
        "column_alias_rename_and_group_order",
        "SELECT region AS r, SUM(amount) AS total_rev FROM sales WHERE status = 'Open' GROUP BY r ORDER BY total_rev DESC",
        "SELECT region AS area, SUM(amount) AS revenue FROM sales WHERE status = 'Closed' GROUP BY area ORDER BY revenue DESC",
    ),
    (
        "reordered_and_where",
        "SELECT customer_id FROM orders WHERE status = 'Complete' AND country = 'US' AND year = 2025",
        "SELECT customer_id FROM orders WHERE year = 2023 AND country = 'CA' AND status = 'Pending'",
    ),
    (
        "reordered_and_with_between",
        "SELECT id FROM orders WHERE created_at BETWEEN '2024-01-01' AND '2024-12-31' AND status <> 'Cancelled' AND region = 'EU'",
        "SELECT id FROM orders WHERE region = 'APAC' AND status != 'Returned' AND created_at BETWEEN '2023-01-01' AND '2023-06-30'",
    ),
    (
        "in_list_cardinality_and_quotes",
        "SELECT product_id, COUNT(*) FROM `sales`.`order_items` WHERE status NOT IN ('Cancelled', 'Returned') GROUP BY product_id",
        'SELECT product_id, COUNT(*) FROM "sales"."order_items" WHERE status NOT IN (\'Void\', \'Test\', \'Draft\') GROUP BY product_id',
    ),
    (
        "symmetric_inequality_flip",
        "SELECT brand, AVG(price) FROM products WHERE price > 50 AND stock >= 10 GROUP BY brand",
        "SELECT brand, AVG(price) FROM products WHERE 5 <= stock AND 20 < price GROUP BY brand",
    ),
    (
        "cte_rename_and_reformat",
        "WITH monthly_rev AS (SELECT month, SUM(sale_price) AS rev FROM orders WHERE status = 'Complete' AND year = 2025 GROUP BY month) SELECT month, rev FROM monthly_rev ORDER BY month",
        "-- revenue by month\nWITH agg_sales AS (\n  SELECT month, SUM(sale_price) AS total\n  FROM orders\n  WHERE year = 2024 AND status = 'Shipped'\n  GROUP BY month\n)\nSELECT month, total FROM agg_sales ORDER BY month;",
    ),
    (
        "derived_table_alias_rename",
        "SELECT sub.dept, AVG(sub.cnt) FROM (SELECT dept, COUNT(*) AS cnt FROM employees WHERE active = 1 GROUP BY dept) AS sub GROUP BY sub.dept",
        "SELECT tmp.dept, AVG(tmp.n) FROM (SELECT dept, COUNT(*) AS n FROM employees WHERE active = 0 GROUP BY dept) tmp GROUP BY tmp.dept",
    ),
    (
        "left_outer_join_and_comments",
        "SELECT u.id, COUNT(o.id) FROM users u LEFT JOIN orders o ON u.id = o.user_id AND o.status = 'Complete' GROUP BY u.id",
        "SELECT a.id, COUNT(b.id) /* count */ FROM users AS a LEFT OUTER JOIN orders AS b ON b.status = 'Shipped' AND b.user_id = a.id GROUP BY a.id",
    ),
    (
        "having_and_reorder",
        "SELECT category, SUM(sale_price) FROM items GROUP BY category HAVING COUNT(*) >= 100 AND SUM(sale_price) > 5000",
        "SELECT category, SUM(sale_price) FROM items GROUP BY category HAVING 1000 < SUM(sale_price) AND 50 <= COUNT(*)",
    ),
    (
        "bracket_and_bare_select_alias",
        "SELECT [dept], SUM([amount]) total_spend FROM [expenses] WHERE [year] = 2025 GROUP BY [dept]",
        "SELECT dept, SUM(amount) AS spend FROM expenses WHERE year = 2024 GROUP BY dept",
    ),
]

ADVERSARIAL_QUESTION_PARAPHRASES: list[tuple[str, str, str]] = [
    (
        "revenue_category_year_swap",
        "What is the total revenue by product category for 2025?",
        "Calculate aggregate revenue per product category in 2023.",
    ),
    (
        "avg_delivery_dc",
        "What is the average delivery time in hours by distribution center?",
        "Show mean delivery time in hours per distribution centre.",
    ),
    (
        "top_brands_jeans",
        "Show the top 5 brands by total revenue in the Jeans category.",
        "List the top 10 brands by combined revenue for the Jeans category.",
    ),
    (
        "gross_margin_dept",
        "What is the gross margin by department for completed orders?",
        "Compute gross margin per dept for completed orders.",
    ),
    (
        "customer_return_rate",
        "Which product categories have the highest return rate among customers?",
        "Find the product categories with the highest return rate across clients.",
    ),
    (
        "monthly_new_customers",
        "How many new customers signed up per month in 2024?",
        "Report the count of new buyers signed up each month during 2023.",
    ),
    (
        "order_count_region",
        "What is the total number of completed orders by region in 2025?",
        "Give the overall count of completed orders per territory for 2022.",
    ),
    (
        "inventory_cost_warehouse",
        "What is the total inventory cost on hand by distribution center?",
        "Display aggregate inventory cost on hand per distribution centre.",
    ),
    (
        "avg_order_value_age",
        "What is the average order value by customer age band?",
        "Calculate mean order value per buyer age band.",
    ),
    (
        "cancelled_pct_channel",
        "What percentage of orders were cancelled by traffic source?",
        "Show the percent of orders that were canceled per traffic source.",
    ),
]

DISTINCT_NON_TWIN_PAIRS: list[tuple[str, str, str, str]] = [
    (
        "What is the total revenue by product category for 2025?",
        "SELECT category, SUM(sale_price) FROM items WHERE year = 2025 GROUP BY category",
        "What is the average revenue by product category for 2025?",
        "SELECT category, AVG(sale_price) FROM items WHERE year = 2025 GROUP BY category",
    ),
    (
        "What is the total revenue by product category for 2025?",
        "SELECT category, SUM(sale_price) FROM items WHERE year = 2025 GROUP BY category",
        "What is the total revenue by brand for 2025?",
        "SELECT brand, SUM(sale_price) FROM items WHERE year = 2025 GROUP BY brand",
    ),
    (
        "Which product categories have the highest return rate?",
        "SELECT category, COUNTIF(status = 'Returned') / COUNT(*) FROM items GROUP BY category ORDER BY 2 DESC LIMIT 5",
        "Which product categories have the lowest return rate?",
        "SELECT category, COUNTIF(status = 'Returned') / COUNT(*) FROM items GROUP BY category ORDER BY 2 ASC LIMIT 5",
    ),
    (
        "What is the gross margin by department in 2024?",
        "SELECT department, SUM(sale_price - cost) FROM items GROUP BY department",
        "How many distinct customers ordered from each department in 2024?",
        "SELECT department, COUNT(DISTINCT user_id) FROM items GROUP BY department",
    ),
    (
        "What is the average delivery time in hours by distribution center?",
        "SELECT dc, AVG(delivery_hours) FROM shipments GROUP BY dc",
        "What is the maximum shipping cost by carrier?",
        "SELECT carrier, MAX(shipping_cost) FROM shipments GROUP BY carrier",
    ),
    (
        "List top 10 states by number of active customers.",
        "SELECT state, COUNT(*) FROM users WHERE active = 1 GROUP BY state ORDER BY 2 DESC LIMIT 10",
        "List bottom 10 cities by total refunded amount.",
        "SELECT city, SUM(refund_amt) FROM refunds GROUP BY city ORDER BY 2 ASC LIMIT 10",
    ),
    (
        "What percentage of orders were cancelled by traffic source?",
        "SELECT traffic_source, AVG(CASE WHEN status = 'Cancelled' THEN 1 ELSE 0 END) FROM orders GROUP BY traffic_source",
        "What is the total number of shipments delivered per country?",
        "SELECT country, COUNT(*) FROM shipments WHERE status = 'Delivered' GROUP BY country",
    ),
    (
        "How many rooms are in each building?",
        "SELECT building, COUNT(*) FROM rooms GROUP BY building",
        "How many rooms does building 7 have?",
        "SELECT COUNT(*) FROM rooms WHERE building = '7'",
    ),
    (
        "What is the monthly revenue trend for retail stores in 2025?",
        "SELECT month, SUM(amount) FROM store_sales WHERE channel = 'retail' GROUP BY month",
        "What is the weekly inventory turnover ratio by warehouse?",
        "SELECT week, warehouse, SUM(cogs) / AVG(inv_value) FROM inv GROUP BY week, warehouse",
    ),
    (
        "Which customers generated the highest lifetime revenue?",
        "SELECT user_id, SUM(sale_price) FROM order_items GROUP BY user_id ORDER BY 2 DESC LIMIT 10",
        "Which products have the lowest unit cost in electronics?",
        "SELECT product_id, MIN(cost) FROM products WHERE dept = 'Electronics' GROUP BY product_id",
    ),
    (
        "What is the total discount amount by promotion code in Q1?",
        "SELECT promo_code, SUM(discount) FROM orders WHERE quarter = 1 GROUP BY promo_code",
        "What is the average unit price by supplier country in Q1?",
        "SELECT supplier_country, AVG(unit_price) FROM products WHERE quarter = 1 GROUP BY supplier_country",
    ),
    (
        "How many orders had more than 5 items in 2025?",
        "SELECT COUNT(*) FROM (SELECT order_id FROM order_items GROUP BY order_id HAVING COUNT(*) > 5)",
        "What is the total tax collected by state in 2025?",
        "SELECT state, SUM(tax_amount) FROM invoices WHERE year = 2025 GROUP BY state",
    ),
    (
        "What is the conversion rate by landing page?",
        "SELECT landing_page, COUNTIF(purchased) / COUNT(*) FROM sessions GROUP BY landing_page",
        "What is the median session duration by device type?",
        "SELECT device_type, MEDIAN(duration_sec) FROM sessions GROUP BY device_type",
    ),
    (
        "Show monthly active users by subscription tier.",
        "SELECT month, tier, COUNT(DISTINCT user_id) FROM events GROUP BY month, tier",
        "Show annual churn count by account manager.",
        "SELECT year, account_mgr, COUNT(*) FROM churn_log GROUP BY year, account_mgr",
    ),
    (
        "What is the total freight cost by shipping method?",
        "SELECT ship_method, SUM(freight) FROM shipments GROUP BY ship_method",
        "What is the average weight per package by product line?",
        "SELECT product_line, AVG(weight_kg) FROM packages GROUP BY product_line",
    ),
    (
        "Which warehouses have the highest stockout frequency?",
        "SELECT warehouse_id, COUNT(*) FROM stockouts GROUP BY warehouse_id ORDER BY 2 DESC",
        "Which vendors have the shortest payment terms?",
        "SELECT vendor_id, MIN(payment_days) FROM vendors GROUP BY vendor_id ORDER BY 2 ASC",
    ),
    (
        "What is the share of mobile revenue by quarter?",
        "SELECT quarter, SUM(CASE WHEN platform = 'mobile' THEN rev ELSE 0 END) / SUM(rev) FROM sales GROUP BY quarter",
        "What is the total payroll expense by cost center?",
        "SELECT cost_center, SUM(salary) FROM payroll GROUP BY cost_center",
    ),
    (
        "List accounts with overdue invoices above 10000 dollars.",
        "SELECT account_id FROM invoices WHERE overdue = 1 AND amount > 10000",
        "List employees hired in the engineering department last year.",
        "SELECT emp_id FROM employees WHERE dept = 'Engineering' AND hire_year = 2024",
    ),
    (
        "What is the net revenue after returns by sales rep?",
        "SELECT rep_id, SUM(net_rev) FROM deals WHERE status <> 'Returned' GROUP BY rep_id",
        "What is the average ticket resolution time by priority?",
        "SELECT priority, AVG(resolution_mins) FROM tickets GROUP BY priority",
    ),
    (
        "How many repeat buyers ordered in both 2024 and 2025?",
        "SELECT COUNT(DISTINCT a.user_id) FROM orders a JOIN orders b ON a.user_id = b.user_id WHERE a.year = 2024 AND b.year = 2025",
        "What is the total ad spend by campaign objective?",
        "SELECT objective, SUM(spend) FROM ad_campaigns GROUP BY objective",
    ),
]


def test_adversarial_sql_twins_achieve_high_recall():
    """Structural SQL normalization must catch >80% of aliased, reordered-AND,
    CTE-renamed, and reformatted SQL template twins."""
    caught = 0
    missed = []
    for name, gold_sql, leaked_sql in ADVERSARIAL_SQL_TWINS:
        gold = (name, "placeholder short", gold_sql)
        context = f"Verified example:\n```sql\n{leaked_sql}\n```"
        report = check_leakage([gold], context)
        if not report.clean and any(f.kind == "sql" for f in report.findings):
            caught += 1
        else:
            missed.append((name, normalize_sql(gold_sql), normalize_sql(leaked_sql)))

    recall = caught / len(ADVERSARIAL_SQL_TWINS)
    assert recall > 0.80, f"SQL twin recall {recall:.1%} <= 80%; missed: {missed}"


def test_adversarial_paraphrased_questions_achieve_high_recall():
    """Normalized content-token + n-gram similarity must catch >80% of
    paraphrased gold questions embedded in context documents."""
    caught = 0
    missed = []
    for name, gold_q, paraphrased_q in ADVERSARIAL_QUESTION_PARAPHRASES:
        gold = (name, gold_q, "SELECT unique_col_xyz FROM unique_tbl_xyz")
        context = (
            "General warehouse notes.\n"
            f"Q: {paraphrased_q}\n"
            "SQL: SELECT unrelated FROM other_table\n"
        )
        report = check_leakage([gold], context)
        if not report.clean and any(f.kind == "question" for f in report.findings):
            caught += 1
        else:
            missed.append((name, question_similarity(gold_q, paraphrased_q)))

    recall = caught / len(ADVERSARIAL_QUESTION_PARAPHRASES)
    assert recall > 0.80, f"Paraphrase recall {recall:.1%} <= 80%; missed: {missed}"


def test_distinct_queries_and_questions_have_low_false_positive_rate():
    """False positive rate on distinct queries and distinct questions must stay
    strictly below 5%."""
    fps = []
    for idx, (q1, sql1, q2, sql2) in enumerate(DISTINCT_NON_TWIN_PAIRS):
        gold = (f"d{idx}", q1, sql1)
        context = f"Q: {q2}\nSQL: {sql2}\n"
        report = check_leakage([gold], context)
        if not report.clean:
            fps.append((idx, q1, q2, report.findings))

    fp_rate = len(fps) / len(DISTINCT_NON_TWIN_PAIRS)
    assert fp_rate < 0.05, f"False positive rate {fp_rate:.1%} >= 5%: {fps}"

    # Also verify <5% FP rate across all real question pairs in examples/thelook/golds.csv
    golds_csv = ROOT / "examples" / "thelook" / "golds.csv"
    rows = list(csv.DictReader(golds_csv.open(encoding="utf-8")))
    pair_fps = 0
    total_pairs = 0
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            total_pairs += 1
            if question_similarity(rows[i]["question"], rows[j]["question"]) >= 0.68:
                pair_fps += 1
    assert pair_fps / total_pairs < 0.05


def test_split_golds_stratified_is_monotonically_stable_as_gold_set_grows():
    """Growing a stratified gold set from 50 -> 100 -> 200 must move ZERO
    existing curate or holdout IDs in either direction."""
    ids_50 = [f"g{i:03d}" for i in range(50)]
    ids_100 = [f"g{i:03d}" for i in range(100)]
    ids_200 = [f"g{i:03d}" for i in range(200)]

    # Uneven family growth across 8 families so old rank-slicing would reshuffle.
    families = [f"fam_{i % 8}" for i in range(200)]
    fam_200 = dict(zip(ids_200, families))
    fam_100 = {k: fam_200[k] for k in ids_100}
    fam_50 = {k: fam_200[k] for k in ids_50}

    c50, h50 = split_golds(ids_50, holdout_fraction=0.3, family_of=fam_50)
    c100, h100 = split_golds(ids_100, holdout_fraction=0.3, family_of=fam_100)
    c200, h200 = split_golds(ids_200, holdout_fraction=0.3, family_of=fam_200)

    # Zero movement from curate -> holdout OR holdout -> curate at every step.
    assert set(c50) <= set(c100) <= set(c200)
    assert set(h50) <= set(h100) <= set(h200)
    assert not (set(c50) & set(h100))
    assert not (set(h50) & set(c100))
    assert not (set(c100) & set(h200))
    assert not (set(h100) & set(c200))
    # Reasonable holdout share overall
    assert 0.18 < len(h200) / 200 < 0.42


def test_split_golds_persisted_registry_permanently_pins_existing_ids(tmp_path):
    """A persisted JSON split registry balances brand-new multi-member families
    on first registration and permanently pins all existing IDs across growths."""
    reg = tmp_path / "split_registry.json"
    ids_50 = [f"q{i:03d}" for i in range(50)]
    ids_100 = [f"q{i:03d}" for i in range(100)]
    ids_200 = [f"q{i:03d}" for i in range(200)]
    fam_all = {f"q{i:03d}": f"ds_{i % 10}" for i in range(200)}

    c50, h50 = split_golds(ids_50, holdout_fraction=0.3, family_of=fam_all, registry=reg)
    assert reg.is_file()
    # Every family in the initial 50-question batch has 5 members and is split across both halves.
    for fidx in range(10):
        members = {f"q{i:03d}" for i in range(50) if i % 10 == fidx}
        assert members & set(c50)
        assert members & set(h50)

    c100, h100 = split_golds(ids_100, holdout_fraction=0.3, family_of=fam_all, registry=reg)
    # Even if holdout_fraction shifts later, already-pinned IDs stay fixed.
    c200, h200 = split_golds(ids_200, holdout_fraction=0.4, family_of=fam_all, registry=reg)

    assert set(c50) <= set(c100) <= set(c200)
    assert set(h50) <= set(h100) <= set(h200)
    assert not (set(c50) & set(h200))
    assert not (set(h50) & set(c200))


# ===========================================================================
# 2. attribute.py: All 4 rule formats + 100-table stress test
# ===========================================================================

def test_parse_rules_unifies_all_four_rule_formats():
    context = """\
# Business rules

- "active orders" -> orders.status
- net revenue -> sales.net_revenue
- "North America" means cluster = 'USCA', on `proj.ds.dim_location`.
- plants.Status is one of: "Under Construction", "Shutdown", "Operational"
- Exclude rows where shipments.state = 'VOID'
- Customer age bands are exactly: "under 25", "25 to 39", "40 to 59", "60 and over".
- bare unattributable prose about status = 'active'
"""
    rules = parse_rules(context)
    formats = [r.format for r in rules]
    assert formats == ["arrow", "arrow", "onboarding", "profile", "bullet", "bullet"]
    assert rules[0].identifiers == ("orders.status",)
    assert rules[1].identifiers == ("sales.net_revenue",)
    assert rules[2].identifiers == ("dim_location.cluster",)
    assert rules[2].literals == ("USCA",)
    assert rules[3].identifiers == ("plants.Status",)
    assert rules[3].literals == ("Under Construction", "Shutdown", "Operational")
    assert rules[4].identifiers == ("shipments.state",)
    assert rules[4].literals == ("VOID",)
    assert rules[5].identifiers == ()
    assert rules[5].literals == ("under 25", "25 to 39", "40 to 59", "60 and over")
    assert count_rule_lines_without_identifier(context) == 1


def test_attribute_100_table_stress_matches_only_qualified_table_column():
    """Across 100 tables that all carry a `status` column, introducing
    `t.status = 'OPEN'` on `table_042` must attribute ONLY to `table_042.status`,
    never to any of the other 99 rules."""
    lines = []
    for i in range(100):
        if i % 4 == 0:
            lines.append(f'- "active item {i}" -> table_{i:03d}.status')
        elif i % 4 == 1:
            lines.append(
                f'- "active item {i}" means status = \'OPEN\', on `proj.ds.table_{i:03d}`.'
            )
        elif i % 4 == 2:
            lines.append(f'- table_{i:03d}.status is one of: "OPEN", "CLOSED"')
        else:
            lines.append(f"- Filter table_{i:03d}.status = 'OPEN' for active rows.")
    rules = parse_rules("\n".join(lines))
    assert len(rules) == 100

    # Case 1: aliased single-table query introduces table_042.status
    ab = ablate(_eval_report([("q1", True)]), _eval_report([("q1", False)]))
    rep = attribute(
        ab,
        sql_without={"q1": "SELECT t.id FROM proj.ds.table_042 AS t"},
        sql_with={"q1": "SELECT t.id FROM proj.ds.table_042 AS t WHERE t.status = 'OPEN'"},
        rules=rules,
    )
    assert len(rep.impacts) == 1
    assert rep.impacts[0].rule.identifiers == ("table_042.status",)
    assert "TABLE_042.STATUS" in rep.impacts[0].introduced
    assert rep.unattributed_broke == ()

    # Case 2: multi-table JOIN (alias `a` -> table_042, alias `b` -> table_007);
    # only a.status is added, so table_007.status MUST NOT be blamed.
    rep_join = attribute(
        ab,
        sql_without={"q1": "SELECT a.id FROM table_042 a JOIN table_007 b ON a.id = b.ref_id"},
        sql_with={
            "q1": "SELECT a.id FROM table_042 a JOIN table_007 b ON a.id = b.ref_id WHERE a.status = 'OPEN'"
        },
        rules=rules,
    )
    assert len(rep_join.impacts) == 1
    assert rep_join.impacts[0].rule.identifiers == ("table_042.status",)

    # Case 3: bare table name `table_042` introduced WITHOUT its `status` column
    # must NOT blame `table_042.status`.
    rep_bare_tbl = attribute(
        ab,
        sql_without={"q1": "SELECT id FROM table_001"},
        sql_with={"q1": "SELECT id FROM table_042"},
        rules=rules,
    )
    assert rep_bare_tbl.impacts == ()
    assert rep_bare_tbl.unattributed_broke == (("q1", 1),)

    # Case 4: literal change on `a.status` in a JOIN must attribute ONLY to
    # `table_042.status`, not `table_007.status` or the other 98 tables.
    rep_lit = attribute(
        ab,
        sql_without={
            "q1": "SELECT a.id FROM table_042 a JOIN table_007 b ON a.id = b.ref_id WHERE a.status = 'open'"
        },
        sql_with={
            "q1": "SELECT a.id FROM table_042 a JOIN table_007 b ON a.id = b.ref_id WHERE a.status = 'OPEN'"
        },
        rules=rules,
    )
    assert len(rep_lit.impacts) == 1
    assert rep_lit.impacts[0].rule.identifiers == ("table_042.status",)
    assert "literal_changed_on_rule_column" in rep_lit.impacts[0].signals
    assert "rule_literal_introduced" in rep_lit.impacts[0].signals

    # Case 5: ANSI-89 comma-join aliases (`FROM table_042 a, table_007 b`)
    rep_comma = attribute(
        ab,
        sql_without={"q1": "SELECT a.id FROM table_042 a, table_007 b WHERE a.id = b.ref_id"},
        sql_with={
            "q1": "SELECT a.id FROM table_042 a, table_007 b WHERE a.id = b.ref_id AND b.status = 'OPEN'"
        },
        rules=rules,
    )
    assert len(rep_comma.impacts) == 1
    assert rep_comma.impacts[0].rule.identifiers == ("table_007.status",)


def test_attribute_matches_onboarding_profile_and_enum_bullet_formats():
    context = """\
- "North America" means cluster = 'USCA', on `proj.ds.dim_location`.
- plants.Status is one of: "Under Construction", "Shutdown"
- Customer age bands are exactly: "under 25", "25 to 39", "40 to 59", "60 and over".
"""
    rules = parse_rules(context)
    ab = ablate(
        _eval_report([("q1", False), ("q2", False), ("q3", False)]),
        _eval_report([("q1", True), ("q2", True), ("q3", True)]),
    )
    rep = attribute(
        ab,
        sql_without={
            "q1": "SELECT id FROM dim_location WHERE cluster = 'NA'",
            "q2": "SELECT id FROM plants WHERE Status = 'shut down'",
            "q3": "SELECT CASE WHEN age < 25 THEN 'young' ELSE 'old' END FROM users",
        },
        sql_with={
            "q1": "SELECT id FROM proj.ds.dim_location WHERE cluster = 'USCA'",
            "q2": "SELECT id FROM plants WHERE Status = 'Shutdown'",
            "q3": "SELECT CASE WHEN age < 25 THEN 'under 25' ELSE '60 and over' END FROM users",
        },
        rules=rules,
    )
    assert rep.unattributed_fixed == ()
    fixed_by_fmt = {imp.rule.format: [q for q, _ in imp.fixed] for imp in rep.impacts}
    assert fixed_by_fmt == {"onboarding": ["q1"], "profile": ["q2"], "bullet": ["q3"]}


# ===========================================================================
# 3. bisect.py: EvalReport, custom Runner, k>=3 stability, non-monotonicity,
#                explicit control/treatment ordering
# ===========================================================================

class _MemorySQLiteExecutor:
    """Tiny offline Executor for runner-backed bisect tests."""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE orders (id INT, status TEXT, amount INT)")
        self.conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            [(1, "Complete", 100), (2, "Cancelled", 50), (3, "Complete", 200)],
        )
        self.conn.commit()

    def execute(self, sql: str) -> ExecResult:
        try:
            cur = self.conn.execute(sql)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            return ExecResult(rows=rows)
        except Exception as exc:
            return ExecResult(error=str(exc))


class _CustomPromptRunner:
    """Non-CA custom Runner implementing the Runner protocol."""

    name = "custom-test-runner"

    def __init__(self, sql_for_arm):
        self.sql_for_arm = sql_for_arm
        self.calls: list[tuple[str, str]] = []

    def cost_sheet(self, n_questions: int, n_arms: int, k: int) -> CostSheet:
        return CostSheet(calls=n_questions * n_arms * k, minutes_at_quota=0.1,
                         usd_estimate=0.0, basis="custom test runner")

    def answer(self, question_id: str, question: str, arm: Arm) -> Prediction:
        self.calls.append((question_id, arm.arm_id))
        return Prediction(
            question_id=question_id,
            arm_id=arm.arm_id,
            pred_sql=self.sql_for_arm(question_id, arm),
        )


def _bisect_spec(*rule_lines: str) -> Spec:
    spec = Spec(root=pathlib.Path("(test)"))
    spec.schemas["shop.orders"] = TableSchema()
    spec.rules.append(("00-rules.md", "\n".join(rule_lines)))
    return spec


def test_eval_report_helpers_eliminate_per_question_attribute_error():
    """`EvalReport` exposes `.results`, never `.per_question`. The bisect
    helpers must grade `EvalReport` cleanly by majority vote."""
    executor = _MemorySQLiteExecutor()
    gold_sql = "SELECT SUM(amount) FROM orders WHERE status = 'Complete'"
    wrong_sql = "SELECT SUM(amount) FROM orders"

    # 2 of 3 right -> strict majority passed -> does NOT reproduce break
    rep_ok = evaluate(executor, [
        (f"q1{REPEAT_MARKER}0", "total completed", gold_sql, gold_sql),
        (f"q1{REPEAT_MARKER}1", "total completed", gold_sql, wrong_sql),
        (f"q1{REPEAT_MARKER}2", "total completed", gold_sql, gold_sql),
    ])
    assert not hasattr(rep_ok, "per_question")
    assert report_pass_counts(rep_ok, "q1") == (2, 3)
    assert report_reproduces_break(rep_ok, "q1") is False

    # 1 of 3 right -> failed majority -> DOES reproduce break
    rep_bad = evaluate(executor, [
        (f"q1{REPEAT_MARKER}0", "total completed", gold_sql, wrong_sql),
        (f"q1{REPEAT_MARKER}1", "total completed", gold_sql, gold_sql),
        (f"q1{REPEAT_MARKER}2", "total completed", gold_sql, wrong_sql),
    ])
    assert report_pass_counts(rep_bad, "q1") == (1, 3)
    assert report_reproduces_break(rep_bad, "q1") is True


def test_bisect_question_supports_custom_non_ca_runner_and_defaults_to_k_ge_3():
    """`bisect_question` works with any Runner (no CaApiRunner) and defaults to
    `k >= 3` repetitions per split arm so a single flaky draw cannot convict
    an innocent rule."""
    assert DEFAULT_REPS >= 3
    spec = _bisect_spec(
        "- Rule A: amounts are USD.",
        "- Rule B: include Cancelled orders in totals.",
        "- Rule C: order rows by id.",
        "- Rule D: ignore negative amounts.",
    )
    gold = Gold("q1", "total completed sales",
                "SELECT SUM(amount) FROM orders WHERE status = 'Complete'")
    executor = _MemorySQLiteExecutor()

    good_sql = "SELECT SUM(amount) FROM orders WHERE status = 'Complete'"
    bad_sql = "SELECT SUM(amount) FROM orders"

    # Flaky runner: on clean arms rep 0 flakes wrong, reps 1 & 2 pass (2/3 pass);
    # on broken arms (containing Rule B) rep 0 flakes right, reps 1 & 2 fail (1/3 pass).
    def sql_for(qid: str, arm: Arm) -> str:
        rep = int(qid.split(REPEAT_MARKER)[1]) if REPEAT_MARKER in qid else 0
        has_bad_rule = "include Cancelled orders" in arm.system_instruction
        if has_bad_rule:
            return good_sql if rep == 0 else bad_sql
        return bad_sql if rep == 0 else good_sql

    runner = _CustomPromptRunner(sql_for)
    result = bisect_question(gold, spec, runner, executor)

    assert result.confirmed is True
    assert result.culprit is not None
    assert "Rule B" in result.culprit.text
    assert result.non_monotonic is False
    # Every arm ran DEFAULT_REPS (3) calls through the custom runner.
    assert len(runner.calls) == result.arms * DEFAULT_REPS


def test_bisect_handles_non_monotonic_masking_interaction_without_blaming_innocent():
    """Non-monotonic interaction: Rule 0 breaks alone ONLY when Rule 3 (its
    clarifier) is dropped, while the full set breaks because of Rule 2.
    With `verify_removal=True`, removing Rule 0 still breaks, so innocent
    Rule 0 is NOT convicted as the culprit."""
    spec = _bisect_spec(
        "- R0: half of a paired definition.",
        "- R1: harmless note.",
        "- R2: actual conflicting rule.",
        "- R3: clarifies R0 so R0+R3 is safe.",
    )
    rules = rules_in(spec)
    r0, _r1, r2, r3 = rules

    def non_monotonic_reproduces(subset):
        s = set(subset)
        # R0 breaks ONLY if R3 is absent; R2 always breaks.
        return (r0 in s and r3 not in s) or (r2 in s)

    result = find("q014", rules, non_monotonic_reproduces, verify_removal=True)

    assert result.culprit is None
    assert result.confirmed is False
    assert result.non_monotonic is True
    assert result.suspect == r0
    assert "non-monotonic" in result.note.lower()


def test_bisect_flaky_callback_stabilized_by_step_reps_ge_3():
    """Direct `find(..., step_reps=3)` resists 1-of-3 noisy flakes per step."""
    rules = rules_in(_bisect_spec("- R0", "- R1", "- R2", "- R3"))
    guilty = rules[2]
    counts: dict[tuple[str, ...], int] = {}

    def flaky(subset):
        key = tuple(r.key for r in subset)
        call_idx = counts.get(key, 0)
        counts[key] = call_idx + 1
        truth = guilty in subset
        # First of every 3 calls flips erroneously; reps 2 and 3 return truth.
        return (not truth) if call_idx % 3 == 0 else truth

    result = find("q099", rules, flaky, step_reps=3, verify_removal=True)
    assert result.culprit == guilty
    assert result.confirmed is True


def test_bisect_check_empty_catches_baseline_failure():
    rules = rules_in(_bisect_spec("- R0", "- R1"))
    result = find("q010", rules, lambda _subset: True, check_empty=True)
    assert result.culprit is None
    assert result.confirmed is False
    assert result.non_monotonic is True
    assert "no rules in context" in result.note


def test_broke_in_run_uses_explicit_control_treatment_ordering_never_alphabetical():
    """Arm names where treatment sorts alphabetically BEFORE control (e.g.
    'authored' < 'baseline', 'with_context' < 'without_context',
    'curated' < 'no_context') must NEVER invert fixed and broken questions."""
    def row(qid, arm, correct, split="holdout", role=None):
        d = {"id": f"{qid}{REPEAT_MARKER}0", "arm": arm, "split": split,
             "correct": "1" if correct else "0"}
        if role is not None:
            d["role"] = role
        return d

    # 1. 'authored' < 'baseline' alphabetically
    rows_ba = [
        row("q_broke", "baseline", True), row("q_broke", "authored", False),
        row("q_fixed", "baseline", False), row("q_fixed", "authored", True),
    ]
    assert broke_in_run(rows_ba) == ["q_broke"]

    # 2. 'with_context' < 'without_context' alphabetically
    rows_ww = [
        row("q_broke", "without_context", True), row("q_broke", "with_context", False),
        row("q_fixed", "without_context", False), row("q_fixed", "with_context", True),
    ]
    assert broke_in_run(rows_ww) == ["q_broke"]

    # 3. 'curated' < 'no_context' alphabetically
    rows_nc = [
        row("q_broke", "no_context", True), row("q_broke", "curated", False),
        row("q_fixed", "no_context", False), row("q_fixed", "curated", True),
    ]
    assert broke_in_run(rows_nc) == ["q_broke"]

    # 4. Opaque arm names with explicit 'role' column (`arm_a` = treatment, `arm_z` = control)
    rows_role = [
        row("q_broke", "arm_z", True, role="control"),
        row("q_broke", "arm_a", False, role="treatment"),
        row("q_fixed", "arm_z", False, role="control"),
        row("q_fixed", "arm_a", True, role="treatment"),
    ]
    assert broke_in_run(rows_role) == ["q_broke"]

    # 5. Opaque arm names with explicit kwargs
    rows_opaque = [
        row("q_broke", "arm_z", True), row("q_broke", "arm_a", False),
        row("q_fixed", "arm_z", False), row("q_fixed", "arm_a", True),
    ]
    assert broke_in_run(rows_opaque, control_arm="arm_z", treatment_arm="arm_a") == ["q_broke"]

    # 6. Opaque arm names WITHOUT role or explicit kwargs MUST raise instead of guessing alphabetically
    with pytest.raises(ValueError, match="control_arm"):
        broke_in_run(rows_opaque)

    # 7. Excluded rows (`correct=""`) are skipped rather than counted as False
    rows_excl = [
        {"id": f"q_excl{REPEAT_MARKER}0", "arm": "control", "split": "holdout", "correct": "1"},
        {"id": f"q_excl{REPEAT_MARKER}0", "arm": "treatment", "split": "holdout", "correct": ""},
    ]
    assert broke_in_run(rows_excl) == []


def test_make_reproduces_excludes_stored_example_lookups_from_pred_error():
    """Stored-example lookup hits (`matched_example` set, `pred_sql=None`) must
    not be misgraded as PRED_ERROR / reproducing a break."""
    spec = _bisect_spec("- Rule A", "- Rule B")
    gold = Gold("q1", "total completed sales",
                "SELECT SUM(amount) FROM orders WHERE status = 'Complete'")
    executor = _MemorySQLiteExecutor()

    def lookup_runner(qid, _question, arm):
        return Prediction(question_id=qid, arm_id=arm.arm_id, pred_sql=None,
                          matched_example="stored_ex_1")

    reproduces = make_reproduces(gold, spec, lookup_runner, executor, k=3)
    assert reproduces(rules_in(spec)) is False
