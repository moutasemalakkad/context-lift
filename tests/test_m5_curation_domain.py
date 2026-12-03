# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Tests for Milestone 5: curation safety, multi-domain scoping, conflict radar,
worklist uncitable labeling, sealed-holdout examples, and PR gate summaries.
"""
from __future__ import annotations

import csv
import inspect
import json
import pathlib
import sqlite3

import pytest
import yaml

from context_lift.executor import DuckDBExecutor, SQLiteExecutor
from context_lift.export import Spec, TableSchema, read_spec

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "contextlift-pr-gate.yml"


def _make_schema_spec(rules: list[tuple[str, str]], root: pathlib.Path | None = None) -> Spec:
    spec = Spec(root=root or pathlib.Path("(test)"))
    spec.schemas["proj.sales.orders"] = TableSchema(columns={
        "order_id": {"description": "", "synonyms": [], "tags": []},
        "status": {"description": "", "synonyms": [], "tags": []},
        "country_code": {"description": "", "synonyms": [], "tags": []},
        "customer_id": {"description": "", "synonyms": [], "tags": []},
    })
    spec.schemas["proj.sales.order_items"] = TableSchema(columns={
        "item_id": {"description": "", "synonyms": [], "tags": []},
        "order_id": {"description": "", "synonyms": [], "tags": []},
        "sale_price": {"description": "", "synonyms": [], "tags": []},
        "country_code": {"description": "", "synonyms": [], "tags": []},
    })
    spec.schemas["proj.sales.customers"] = TableSchema(columns={
        "customer_id": {"description": "", "synonyms": [], "tags": []},
        "tier": {"description": "", "synonyms": [], "tags": []},
        "status": {"description": "", "synonyms": [], "tags": []},
    })
    spec.schemas["proj.sales.opportunities"] = TableSchema(columns={
        "opp_id": {"description": "", "synonyms": [], "tags": []},
        "stage": {"description": "", "synonyms": [], "tags": []},
    })
    spec.rules.extend(rules)
    return spec


# ---------------------------------------------------------------------------
# 1. Qualified table.column and schema.table.column parsing in lint.py
# ---------------------------------------------------------------------------

def test_lint_qualified_table_column_never_flags_table_as_unknown_or_ambiguous():
    from context_lift.lint import identifiers_in, lint

    assert identifiers_in("Revenue uses order_items.sale_price") == {"sale_price"}
    assert identifiers_in("Group by `orders.country_code`") == {"country_code"}
    assert identifiers_in("Use proj.sales.order_items.sale_price") == {"sale_price"}

    spec = _make_schema_spec([
        ("00-definitions", "\n".join([
            "- Revenue is the sum of order_items.sale_price for completed rows.",
            "- Regional totals group by `orders.country_code`, which is the shipping country.",
            "- Item geography uses sales.order_items.country_code for warehouse reporting.",
            "- Full path references proj.sales.order_items.sale_price cleanly.",
        ])),
    ])

    report = lint(spec)
    assert report.passed
    unknown = [f for f in report.findings if f.check == "unknown column"]
    ambiguous = [f for f in report.findings if f.check == "ambiguous column"]
    assert unknown == [], [f.detail for f in unknown]
    assert ambiguous == [], [f.detail for f in ambiguous]


def test_lint_still_flags_unknown_column_on_qualified_table_and_unqualified_ambiguity():
    from context_lift.lint import lint

    spec = _make_schema_spec([
        ("00-definitions", "\n".join([
            "- Filter on orders.nonexistent_metric > 0.",
            "- Group totals by `country_code` without naming a table.",
        ])),
    ])

    report = lint(spec)
    unknown = [f for f in report.findings if f.check == "unknown column"]
    ambiguous = [f for f in report.findings if f.check == "ambiguous column"]
    assert len(unknown) == 1
    assert "orders.nonexistent_metric" in unknown[0].detail
    assert len(ambiguous) == 1
    assert "country_code" in ambiguous[0].detail


# ---------------------------------------------------------------------------
# 2. --db enum / literal validation in lint.py (SQLite and DuckDB)
# ---------------------------------------------------------------------------

def _populate_enum_sqlite(db_path: pathlib.Path) -> SQLiteExecutor:
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE customers (customer_id INTEGER, tier TEXT, status TEXT);
        INSERT INTO customers VALUES
            (1, 'enterprise', 'active'),
            (2, 'pro', 'active'),
            (3, 'starter', 'churned');
        CREATE TABLE opportunities (opp_id INTEGER, stage TEXT);
        INSERT INTO opportunities VALUES
            (10, 'closed_won'),
            (11, 'open');
        CREATE TABLE orders (order_id INTEGER, status TEXT, country_code TEXT, customer_id INTEGER);
        INSERT INTO orders VALUES
            (100, 'Complete', 'US', 1),
            (101, 'Cancelled', 'CA', 2);
    """)
    conn.commit()
    conn.close()
    return SQLiteExecutor(db_path)


def test_lint_with_db_catches_poisoned_enum_literals_on_sqlite(tmp_path):
    from context_lift.lint import REFUSE, lint, lint_with_db

    # Free lint() signature must remain strictly 2 parameters (spec, gold_sql)
    assert set(inspect.signature(lint).parameters) == {"spec", "gold_sql"}

    executor = _populate_enum_sqlite(tmp_path / "warehouse.db")
    poisoned = _make_schema_spec([
        ("00-poisoned", "\n".join([
            "- Enterprise customers have customers.tier = 'ENTERPRISE'.",
            "- Active accounts require customers.status = 'ACTIVE'.",
            "- Won revenue filters opportunities.stage IN ('CLOSED_WON', 'open').",
        ])),
    ])

    report = lint_with_db(poisoned, executor=executor)
    assert not report.passed
    invalid = [f for f in report.findings if f.check == "invalid enum literal"]
    assert len(invalid) == 3, [f.detail for f in invalid]
    assert all(f.severity == REFUSE for f in invalid)
    assert all(any(ch.isdigit() for ch in f.basis) for f in invalid)
    joined = "\n".join(f.detail for f in invalid)
    assert "'ENTERPRISE'" in joined and "enterprise" in joined
    assert "'ACTIVE'" in joined and "active" in joined
    assert "'CLOSED_WON'" in joined and "closed_won" in joined


def test_lint_with_db_passes_for_valid_enum_literals_on_duckdb(tmp_path):
    import duckdb
    from context_lift.lint import lint_with_db

    db_path = tmp_path / "warehouse.duckdb"
    conn = duckdb.connect(str(db_path))
    conn.execute("CREATE TABLE customers (customer_id INTEGER, tier VARCHAR, status VARCHAR)")
    conn.execute("INSERT INTO customers VALUES (1, 'enterprise', 'active'), (2, 'pro', 'churned')")
    conn.execute("CREATE TABLE opportunities (opp_id INTEGER, stage VARCHAR)")
    conn.execute("INSERT INTO opportunities VALUES (10, 'closed_won'), (11, 'open')")
    conn.close()

    executor = DuckDBExecutor(db_path)
    clean_spec = _make_schema_spec([
        ("00-clean", "\n".join([
            "- Enterprise customers have customers.tier = 'enterprise'.",
            "- Active accounts require customers.status = 'active'.",
            "- Won revenue filters opportunities.stage = 'closed_won'.",
        ])),
    ])

    clean_report = lint_with_db(clean_spec, executor=executor)
    assert clean_report.passed, [f.detail for f in clean_report.refusals]

    poisoned_spec = _make_schema_spec([
        ("00-bad", "- Enterprise customers have customers.tier = 'ENTERPRISE'."),
    ])
    bad_report = lint_with_db(poisoned_spec, executor=executor)
    assert not bad_report.passed
    assert any(f.check == "invalid enum literal" and "'ENTERPRISE'" in f.detail
               for f in bad_report.refusals)


# ---------------------------------------------------------------------------
# 3. Multi-domain enterprise scoping & Cross-Domain Conflict Detector
# ---------------------------------------------------------------------------

def _build_multi_domain_spec(root: pathlib.Path) -> pathlib.Path:
    (root / "rules").mkdir(parents=True)
    (root / "rules" / "00-org.md").write_text(
        '- "Revenue" -> sum of order_items.sale_price excluding cancelled orders.\n',
        encoding="utf-8",
    )
    (root / "schema").mkdir()
    (root / "schema" / "proj.sales.orders.json").write_text(
        json.dumps({"columns": {"order_id": "", "status": "", "country_code": ""}}),
        encoding="utf-8",
    )
    (root / "schema" / "proj.sales.order_items.json").write_text(
        json.dumps({"columns": {"item_id": "", "sale_price": "", "country_code": ""}}),
        encoding="utf-8",
    )

    # Finance domain
    (root / "domains" / "finance" / "rules").mkdir(parents=True)
    (root / "domains" / "finance" / "rules" / "20-finance.md").write_text(
        '- "Active Customer" -> accounts with a paid invoice in the last 90 days.\n',
        encoding="utf-8",
    )
    (root / "domains" / "finance" / "vocabulary").mkdir(parents=True)
    (root / "domains" / "finance" / "vocabulary" / "terms.yaml").write_text(
        yaml.safe_dump({
            "terms": [{
                "name": "Active Customer",
                "definition": "Accounts with a paid invoice in the last 90 days.",
            }]
        }),
        encoding="utf-8",
    )

    # Sales domain
    (root / "domains" / "sales" / "rules").mkdir(parents=True)
    (root / "domains" / "sales" / "rules" / "20-sales.md").write_text(
        '- "Active Customer" -> accounts with an open opportunity in the last 30 days.\n',
        encoding="utf-8",
    )
    (root / "domains" / "sales" / "vocabulary").mkdir(parents=True)
    (root / "domains" / "sales" / "vocabulary" / "terms.yaml").write_text(
        yaml.safe_dump({
            "terms": [{
                "name": "Active Customer",
                "definition": "Accounts with an open opportunity in the last 30 days.",
            }]
        }),
        encoding="utf-8",
    )

    # Product domain
    (root / "domains" / "product" / "rules").mkdir(parents=True)
    (root / "domains" / "product" / "rules" / "20-product.md").write_text(
        '- "Active Customer" -> accounts with 3 or more product events in the last 7 days.\n',
        encoding="utf-8",
    )
    return root


def test_multi_domain_scoping_inherits_org_rules_and_isolates_peer_domains(tmp_path):
    from context_lift.lint import WARN, lint, list_domains, load_domain_spec

    spec_root = _build_multi_domain_spec(tmp_path / "spec")
    assert list_domains(spec_root) == ["finance", "product", "sales"]

    finance = load_domain_spec(spec_root, domain="finance")
    instruction = finance.system_instruction()
    assert "paid invoice in the last 90 days" in instruction
    assert "order_items.sale_price" in instruction
    assert "open opportunity" not in instruction
    assert "product events" not in instruction
    # Org rule appears before domain rule
    assert instruction.index("order_items.sale_price") < instruction.index("paid invoice")
    # Finance vocabulary is loaded, sales vocabulary is excluded
    assert any(t.name == "Active Customer" and "90 days" in t.definition for t in finance.terms)
    assert not any("30 days" in t.definition for t in finance.terms)

    # Linting a single scoped domain passes (no refusal) while surfacing peer divergence as WARN
    report = lint(finance)
    assert report.passed, [f.detail for f in report.refusals]
    divergences = [f for f in report.findings if f.check == "cross-domain divergence"]
    assert divergences, "expected WARN noting peer domains define Active Customer differently"
    assert all(f.severity == WARN for f in divergences)
    combined = " ".join(f.where + " " + f.detail for f in divergences).lower()
    assert "finance" in combined and "sales" in combined

    with pytest.raises(ValueError, match="finance"):
        load_domain_spec(spec_root, domain="nonexistent")


def test_conflict_detector_refuses_unscoped_multi_domain_collision(tmp_path):
    from context_lift.lint import REFUSE, lint, load_domain_spec

    spec_root = _build_multi_domain_spec(tmp_path / "spec")
    merged = load_domain_spec(spec_root, domain=["finance", "sales"])
    report = lint(merged)

    assert not report.passed
    conflicts = [f for f in report.refusals if f.check == "cross-domain conflict"]
    assert conflicts, [f.detail for f in report.findings]
    assert all(f.severity == REFUSE for f in conflicts)
    assert all(any(ch.isdigit() for ch in f.basis) for f in conflicts)
    msg = conflicts[0].where + " " + conflicts[0].detail
    assert "finance" in msg.lower() and "sales" in msg.lower()
    assert "active customer" in msg.lower()


def test_conflict_detector_refuses_same_domain_contradicting_rules(tmp_path):
    from context_lift.lint import REFUSE, lint

    # Case A: same term defined two different ways in the same scope
    term_conflict = _make_schema_spec([
        ("00-rules", "\n".join([
            '- "Active Customer" -> accounts with a paid invoice in the last 90 days.',
            '- "Active Customer" -> accounts with any login in the last 30 days.',
        ])),
    ])
    report_a = lint(term_conflict)
    assert not report_a.passed
    assert any(f.check == "conflicting rule" and f.severity == REFUSE
               and any(ch.isdigit() for ch in f.basis)
               for f in report_a.refusals)

    # Case B: direct predicate polarity contradiction on the same column/value
    polarity_conflict = _make_schema_spec([
        ("00-rules", "\n".join([
            "- Default order counts require orders.status = 'Complete'.",
            "- Default order counts require orders.status != 'Complete'.",
        ])),
    ])
    report_b = lint(polarity_conflict)
    assert not report_b.passed
    assert any(f.check == "conflicting rule" and f.severity == REFUSE
               and "orders.status" in f.detail.lower()
               for f in report_b.refusals)


# ---------------------------------------------------------------------------
# 4. Sealed-holdout example curation in examples.py
# ---------------------------------------------------------------------------

def test_examples_accepts_sealed_id_question_targets_without_gold_sql(tmp_path):
    from context_lift.examples import build_example_bank, curate_examples, load_targets

    pool_csv = tmp_path / "pool.csv"
    with open(pool_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "question", "gold_sql"])
        w.writerow(["p1", "how many rooms are in each building?",
                    "SELECT building, COUNT(*) FROM rooms GROUP BY building"])
        w.writerow(["p2", "list the names of all departments",
                    "SELECT dept_name FROM departments"])
        w.writerow(["p_twin", "list rooms in building 9",
                    "SELECT room FROM rooms WHERE building = '9'"])

    # Sealed holdout CSV: id and question ONLY, no gold_sql column!
    targets_csv = tmp_path / "sealed_holdout.csv"
    with open(targets_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "question"])
        w.writerow(["h1", "list rooms in building 3"])
        w.writerow(["h2", "how many rooms does building 7 have?"])

    loaded = load_targets(targets_csv)
    assert len(loaded) == 2
    assert loaded[0][:2] == ("h1", "list rooms in building 3")

    # Also works directly with 2-tuples (id, question)
    pool = [
        ("p1", "how many rooms are in each building?",
         "SELECT building, COUNT(*) FROM rooms GROUP BY building"),
        ("p2", "list the names of all departments",
         "SELECT dept_name FROM departments"),
        ("p_twin", "list rooms in building 9",
         "SELECT room FROM rooms WHERE building = '9'"),
    ]
    bank_2tuple = build_example_bank(
        pool, [("h1", "list rooms in building 3"), ("h2", "how many rooms does building 7 have?")],
        per_question=2,
    )
    assert "p_twin" in bank_2tuple.banned_ids
    assert "building = '9'" not in bank_2tuple.contexts["h1"]
    assert "GROUP BY building" in bank_2tuple.contexts["h2"]

    # End-to-end CSV helper
    bank_csv = curate_examples(pool_csv, targets_csv, per_question=2)
    assert "p_twin" in bank_csv.banned_ids
    assert "h1" in bank_csv.contexts and "h2" in bank_csv.contexts


# ---------------------------------------------------------------------------
# 5. Worklist uncitable rule files & uncitable runners (U-07)
# ---------------------------------------------------------------------------

def test_worklist_never_recommends_removing_uncitable_rules_or_uncitable_runners():
    from context_lift.worklist import build

    # Case A: runner cites terms/examples, but arm also includes rules/*.md
    rows_cited = [
        {"id": "q1", "arm": "control", "correct": "False", "citations": "", "gold_sql": "SELECT 1", "matched_example": ""},
        {"id": "q1", "arm": "treatment", "correct": "True", "citations": "term:revenue", "gold_sql": "SELECT 1", "matched_example": ""},
    ]
    items = [
        ("revenue", "term", "Sale price excluding returns."),
        ("margin", "term", "Sale price minus cost."),
        ("00-definitions", "rules file", "- Revenue excludes returns."),
        ("rules/20-finance.md", "rule", "- Active customer has paid invoice."),
    ]
    work = build(rows_cited, items)
    # Only the citable uncited term 'margin' is in uncited(); rule files NEVER are
    assert {i.name for i in work.uncited()} == {"margin"}
    text = work.text()
    assert "uncitable by runner: measure via classes/bisect" in text
    for line in text.splitlines():
        if "00-definitions" in line or "20-finance.md" in line:
            assert "uncitable by runner: measure via classes/bisect" in line
            assert "cited 0" not in line

    # Case B: runner writes an empty citations column on every row (provides no per-item citations)
    rows_empty_citations = [
        {"id": "q1", "arm": "control", "correct": "False", "citations": "", "gold_sql": "SELECT 1", "matched_example": ""},
        {"id": "q1", "arm": "treatment", "correct": "True", "citations": "", "gold_sql": "SELECT 1", "matched_example": ""},
        {"id": "q2", "arm": "control", "correct": "False", "citations": "", "gold_sql": "SELECT 2", "matched_example": ""},
        {"id": "q2", "arm": "treatment", "correct": "True", "citations": "", "gold_sql": "SELECT 2", "matched_example": ""},
    ]
    work_empty = build(rows_empty_citations, items)
    assert work_empty.uncited() == []
    text_empty = work_empty.text()
    assert "uncitable by runner: measure via classes/bisect" in text_empty
    assert "removing one" not in text_empty
    assert "never cited" not in text_empty


# ---------------------------------------------------------------------------
# 6. PR Summary formatter & GitHub PR Gate workflow template
# ---------------------------------------------------------------------------

def test_pr_summary_markdown_and_json_formats():
    from context_lift.lint import REFUSE, WARN, Finding
    from context_lift.pr_summary import format_pr_summary

    kwargs = dict(
        domain="finance",
        verdict={
            "ruling": "PROVEN GAIN",
            "without_rate": 0.60,
            "with_rate": 0.80,
            "lift": 0.20,
            "ci_low": 0.08,
            "ci_high": 0.32,
            "n_questions": 50,
            "fixed_ids": ["q2", "q5", "q9"],
            "broke_ids": ["q14"],
            "caveats": ["3 repetitions pooled over holdout.csv"],
        },
        safety={
            "lint_passed": True,
            "lint_refusals": 0,
            "lint_warnings": 1,
            "leakage_clean": True,
            "leaked_ids": [],
            "holdout_looks": 1,
            "gate_flagged": 0,
        },
        strict_accuracy={"without": 0.60, "with": 0.80, "lift": 0.20},
        tolerate_accuracy={"without": 0.66, "with": 0.86, "lift": 0.20},
        conflicts=[
            Finding(
                check="cross-domain divergence",
                severity=WARN,
                where="Active Customer (finance vs sales)",
                detail="finance uses 90-day paid invoice; sales uses 30-day open opportunity",
                basis="2 peer domains define the same term differently",
            ),
        ],
        cost={
            "without_usd": 1.20,
            "with_usd": 1.20,
            "without_correct": 30,
            "with_correct": 40,
        },
        rule_diffs=[
            {
                "file": "domains/finance/rules/20-finance.md",
                "action": "modified",
                "rule": '"Active Customer" -> accounts with paid invoice in last 90 days',
                "fixed": ["q2", "q5"],
                "broke": [],
                "tables": ["invoices", "accounts"],
                "columns": ["paid_at", "account_id"],
            }
        ],
    )

    md = format_pr_summary(fmt="markdown", **kwargs)
    assert "<!-- contextlift-pr-summary -->" in md
    assert "PROVEN GAIN" in md
    assert "finance" in md
    assert "q14" in md
    assert "Safety" in md
    assert "--extra-columns tolerate" in md
    assert "60.0%" in md and "80.0%" in md and "66.0%" in md and "86.0%" in md
    assert "Conflict Radar" in md
    assert "Active Customer (finance vs sales)" in md
    assert "$/correct" in md
    # $1.20/30 = $0.0400 -> $1.20/40 = $0.0300, delta -$0.0100
    assert "$0.04" in md and "$0.03" in md
    assert "20-finance.md" in md and "paid_at" in md
    # Human writing style: zero em-dashes, zero en-dashes, zero emojis
    assert "\u2014" not in md and "\u2013" not in md
    for ch in md:
        assert ord(ch) < 0x1F300, f"unexpected emoji char {ch!r} in PR summary"

    raw_json = format_pr_summary(fmt="json", **kwargs)
    parsed = json.loads(raw_json)
    assert parsed["domain"] == "finance"
    assert parsed["verdict"]["ruling"] == "PROVEN GAIN"
    assert parsed["safety"]["leakage_clean"] is True
    assert parsed["accuracy"]["strict"]["with"] == pytest.approx(0.80)
    assert parsed["accuracy"]["tolerate"]["with"] == pytest.approx(0.86)
    assert len(parsed["conflicts"]) == 1
    assert parsed["cost"]["without_usd_per_correct"] == pytest.approx(0.04)
    assert parsed["cost"]["with_usd_per_correct"] == pytest.approx(0.03)
    assert parsed["cost"]["delta_usd_per_correct"] == pytest.approx(-0.01)
    assert len(parsed["rule_diffs"]) == 1


def test_pr_summary_handles_zero_correct_cost_without_division_error():
    from context_lift.pr_summary import format_pr_summary

    raw = format_pr_summary(
        fmt="json",
        cost={"without_usd": 0.50, "with_usd": 0.50, "without_correct": 0, "with_correct": 5},
    )
    parsed = json.loads(raw)
    assert parsed["cost"]["without_usd_per_correct"] is None
    assert parsed["cost"]["with_usd_per_correct"] == pytest.approx(0.10)
    assert parsed["cost"]["delta_usd_per_correct"] is None


def test_github_pr_gate_workflow_is_valid_yaml_and_runs_lint_and_pr_summary():
    assert WORKFLOW_FILE.is_file(), f"missing workflow template: {WORKFLOW_FILE}"
    text = WORKFLOW_FILE.read_text(encoding="utf-8")
    assert "\u2014" not in text and "\u2013" not in text
    for ch in text:
        assert ord(ch) < 0x1F300, f"unexpected emoji char {ch!r} in workflow"

    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    # PyYAML parses bare `on:` key as boolean True in YAML 1.1
    triggers = data.get("on", data.get(True))
    assert isinstance(triggers, dict)
    assert "workflow_call" in triggers
    assert "pull_request" in triggers
    assert "contextlift lint" in text
    assert "contextlift pr-summary --format markdown" in text
    assert "pull-requests: write" in text


def test_org_vs_domain_override_warns_without_refusal_and_domain_context_source(tmp_path):
    from context_lift.context import DomainContextSource
    from context_lift.lint import WARN, lint, load_domain_spec

    spec_root = _build_multi_domain_spec(tmp_path / "spec")
    # Add an org-level definition of Active Customer that finance intentionally overrides
    (spec_root / "rules" / "00-org.md").write_text(
        '- "Revenue" -> sum of order_items.sale_price excluding cancelled orders.\n'
        '- "Active Customer" -> accounts with any order in the last 365 days.\n',
        encoding="utf-8",
    )

    finance = load_domain_spec(spec_root, domain="finance")
    report = lint(finance)
    assert report.passed, [f.detail for f in report.refusals]
    org_warns = [
        f for f in report.findings
        if f.check == "cross-domain divergence" and "org vs finance" in f.where.lower()
    ]
    assert len(org_warns) == 1
    assert org_warns[0].severity == WARN

    src = DomainContextSource(spec_root, domain="finance")
    prompt = src.for_question("q1", "How many active customers?")
    assert "paid invoice in the last 90 days" in prompt
    assert "open opportunity" not in prompt


def test_lint_with_db_handles_high_cardinality_prose_and_db_path_string(tmp_path):
    from context_lift.lint import lint_with_db

    db_path = tmp_path / "hi_card.db"
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE orders (order_id INTEGER, status TEXT, country_code TEXT, customer_id INTEGER);
        INSERT INTO orders VALUES
            (1, 'Complete', 'US', 1),
            (2, 'Cancelled', 'CA', 2),
            (3, 'Processing', 'GB', 3),
            (4, 'Shipped', 'DE', 4);
        CREATE TABLE customers (customer_id INTEGER, tier TEXT, status TEXT);
        INSERT INTO customers VALUES (1, 'enterprise', 'active');
    """)
    conn.commit()
    conn.close()

    # Force high-cardinality fallback (max_distinct=2 on 4 distinct statuses)
    spec_ok = _make_schema_spec([
        ("00-ok", "- A completed order has orders.status exactly 'Complete'."),
    ])
    report_ok = lint_with_db(spec_ok, db=str(db_path), max_distinct=2)
    assert report_ok.passed, [f.detail for f in report_ok.refusals]

    spec_bad = _make_schema_spec([
        ("00-bad", "\n".join([
            "- A completed order has orders.status exactly 'COMPLETED'.",
            "- Exclude rows where status = 'VOIDED'.",
        ])),
    ])
    report_bad = lint_with_db(spec_bad, db=str(db_path), max_distinct=2)
    assert not report_bad.passed
    invalid = [f for f in report_bad.refusals if f.check == "invalid enum literal"]
    assert len(invalid) == 2
    details = "\n".join(f.detail for f in invalid)
    assert "'COMPLETED'" in details and "'VOIDED'" in details


def test_conflict_detector_catches_include_vs_exclude_same_scope():
    from context_lift.lint import REFUSE, lint

    spec = _make_schema_spec([
        ("00-rules", "\n".join([
            "- Revenue excludes returned items.",
            "- Revenue includes returned items.",
        ])),
    ])
    report = lint(spec)
    assert not report.passed
    assert any(f.check == "conflicting rule" and f.severity == REFUSE for f in report.refusals)


def test_examples_sealed_verbatim_leak_and_backward_compatible_gold_csv(tmp_path):
    from context_lift.examples import curate_examples, load_targets

    pool_csv = tmp_path / "pool.csv"
    with open(pool_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "question", "gold_sql"])
        w.writerow(["p1", "what is the total net revenue by region", "SELECT region, SUM(net) FROM sales GROUP BY region"])
        w.writerow(["p2", "list all active product categories", "SELECT DISTINCT category FROM products"])

    # Sealed holdout verbatim 7-word match (no gold_sql)
    sealed_csv = tmp_path / "sealed.csv"
    with open(sealed_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "question"])
        w.writerow(["h1", "what is the total net revenue by region?"])

    bank = curate_examples(pool_csv, sealed_csv, per_question=2)
    assert bank.sealed_targets is True
    assert "p1" in bank.banned_ids
    assert "sealed targets" in bank.summary()

    # Legacy CSV with gold_sql still works identically
    legacy_csv = tmp_path / "legacy.csv"
    with open(legacy_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "question", "gold_sql"])
        w.writerow(["h2", "count products per brand", "SELECT brand, COUNT(*) FROM products GROUP BY brand"])

    legacy_bank = curate_examples(pool_csv, legacy_csv, per_question=1)
    assert legacy_bank.sealed_targets is False
    assert "h2" in legacy_bank.contexts

    # Missing required column raises ValueError
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("id,prompt\nh1,hello\n", encoding="utf-8")
    with pytest.raises(ValueError, match="question"):
        load_targets(bad_csv)


def test_pr_summary_cli_loads_saved_json_files(tmp_path):
    from context_lift.pr_summary import _main

    lint_json = tmp_path / "lint.json"
    lint_json.write_text(json.dumps({
        "passed": True,
        "findings": [{
            "check": "cross-domain divergence",
            "severity": "WARN",
            "where": "Active Customer (finance vs sales)",
            "detail": "peer domains disagree",
            "basis": "2 peer domains",
        }],
    }), encoding="utf-8")
    strict_json = tmp_path / "strict.json"
    strict_json.write_text(json.dumps({
        "ruling": "NOT PROVEN",
        "without_rate": 0.50,
        "with_rate": 0.60,
        "lift": 0.10,
        "n_questions": 20,
    }), encoding="utf-8")
    out_md = tmp_path / "comment.md"

    code = _main([
        "--format", "markdown",
        "--lint", str(lint_json),
        "--report", str(strict_json),
        "--domain", "finance",
        "--out", str(out_md),
    ])
    assert code == 0
    rendered = out_md.read_text(encoding="utf-8")
    assert "<!-- contextlift-pr-summary -->" in rendered
    assert "NOT PROVEN" in rendered
    assert "Active Customer (finance vs sales)" in rendered
    assert "finance" in rendered

