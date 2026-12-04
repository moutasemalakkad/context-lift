# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Tests for the Business Steward Review Pack HTML generator, decision importer,
and review audit / deduplication helpers (Milestone 5 Item 3, U-11, A-1..A-6).
"""
from __future__ import annotations

import csv
import json
import pathlib
import re

import pytest

from context_lift.review import draft, finish, harvest, prepare
from context_lift.steward_review import (
    HUMAN_VERIFIED_COLUMN,
    STEWARD_HTML_CSP,
    compute_human_model_agreement,
    compute_sql_sha256,
    import_steward_decisions,
    mask_preview_rows,
    parse_gate_pass_funnel,
    questions_are_near_duplicates,
    render_steward_review_html,
    summarize_sql_contract,
)


# ---------------------------------------------------------------------------
# 1. Plain-English Answer Contract extractor
# ---------------------------------------------------------------------------

def test_summarize_sql_contract_extracts_metrics_sources_filters_exclusions_and_limit():
    sql = """
    -- Finance approved revenue query
    WITH recent_orders AS (
        SELECT order_id, customer_id, status, sale_price, order_date
        FROM analytics.orders
    )
    SELECT
        o.region,
        SUM(r.sale_price) AS total_revenue,
        COUNT(DISTINCT r.customer_id) AS unique_buyers
    FROM recent_orders r
    JOIN analytics.regions o ON r.order_id = o.order_id
    WHERE r.order_date >= '2025-01-01'
      AND r.status NOT IN ('Cancelled', 'Returned')
      AND r.customer_id IS NOT NULL
      AND o.region != 'TEST'
    GROUP BY o.region
    ORDER BY total_revenue DESC
    LIMIT 10
    """
    contract = summarize_sql_contract(sql, question="Top 10 regions by revenue?")

    assert any("Sum of sale_price (as total_revenue)" in m for m in contract.metrics)
    assert any("Distinct count of customer_id (as unique_buyers)" in m for m in contract.metrics)
    # Real warehouse tables kept; CTE alias `recent_orders` excluded
    assert "analytics.orders" in contract.sources
    assert "analytics.regions" in contract.sources
    assert "recent_orders" not in contract.sources
    # Inclusions vs exclusions separated cleanly
    assert any("order_date" in inc and "2025-01-01" in inc for inc in contract.inclusions)
    assert any("status" in exc and "Cancelled" in exc for exc in contract.exclusions)
    assert any("customer_id" in exc for exc in contract.exclusions)
    assert any("region" in exc and "TEST" in exc for exc in contract.exclusions)
    assert contract.grain == ("region",)
    assert contract.ordering == ("total_revenue (highest first)",)
    assert contract.limit == 10
    assert "Finance approved revenue query" in contract.notes
    assert "top 10 row(s)" in contract.summary
    assert contract.to_dict()["limit"] == 10


def test_summarize_sql_contract_handles_ratios_between_and_single_row_summary():
    sql = (
        "SELECT SAFE_DIVIDE(SUM(margin), SUM(revenue)) AS gross_margin_pct "
        "FROM finance.ledger "
        "WHERE posted_date BETWEEN '2025-01-01' AND '2025-03-31' "
        "AND is_internal <> 1"
    )
    contract = summarize_sql_contract(sql, comment="Excludes intercompany entries.")
    assert any("Ratio of" in m and "gross_margin_pct" in m for m in contract.metrics)
    assert any("between '2025-01-01' and '2025-03-31'" in inc for inc in contract.inclusions)
    assert any("excludes is_internal = 1" in exc for exc in contract.exclusions)
    assert contract.grain == ("overall summary (single row)",)
    assert "Excludes intercompany entries." in contract.notes


# ---------------------------------------------------------------------------
# 2. Masked 5-row result preview
# ---------------------------------------------------------------------------

def test_mask_preview_rows_caps_at_five_and_masks_pii_without_hiding_metrics():
    raw_rows = [
        {
            "region": "US",
            "order_date": "2025-01-15",
            "revenue": 14250.5,
            "order_count": 42,
            "product_name": "Widget Pro",
            "customer_email": f"alice{i}@example.com",
            "notes": f"Call (415) 555-01{i:02d}, SSN 123-45-678{i}, uuid 550e8400-e29b-41d4-a716-44665544000{i}",
            "account_num_text": f"9876543210{i:02d}",
            "big_id": 123456789012 + i,
            "account_id": f"acct-{i}",
            "first_name": "Alice",
        }
        for i in range(9)
    ]
    masked = mask_preview_rows(raw_rows)
    assert len(masked) == 5

    row0 = masked[0]
    # Business metrics, dates, and non-PII dimensions preserved (numbers formatted cleanly)
    assert row0["region"] == "US"
    assert row0["order_date"] == "2025-01-15"
    assert row0["revenue"] == "14,250.5"
    assert row0["order_count"] == "42"
    assert row0["product_name"] == "Widget Pro"
    assert mask_preview_rows(raw_rows, format_numbers=False)[0]["revenue"] == "14250.5"
    # PII masked across column-name and value patterns
    assert row0["customer_email"] == "[REDACTED_EMAIL]"
    assert row0["account_id"] == "[REDACTED_ID]"
    assert row0["first_name"] == "[REDACTED_PII]"
    assert row0["account_num_text"] == "[REDACTED_ID]"
    assert row0["big_id"] == "[REDACTED_ID]"
    assert "alice0@example.com" not in str(row0)
    assert "415" not in row0["notes"]
    assert "123-45-6780" not in row0["notes"]
    assert "550e8400" not in row0["notes"]
    assert "[REDACTED_PHONE]" in row0["notes"]
    assert "[REDACTED_SSN]" in row0["notes"]
    assert "[REDACTED_ID]" in row0["notes"]


# ---------------------------------------------------------------------------
# 3. Self-contained Steward Review Pack HTML generator
# ---------------------------------------------------------------------------

def test_render_steward_review_html_security_ux_and_human_style(tmp_path):
    xss = '<script>alert("xss")</script><img src=x onerror=alert(1)>'
    candidates = [
        {
            "id": 'q1" onclick="evil()',
            "question": f"What is net revenue? {xss}",
            "gold_sql": f"SELECT SUM(amount) FROM sales.orders WHERE tag != '{xss}'",
            "table": "sales.orders",
            "keep": "yes",
            "reason": "matches",
            "model_keep": "yes",
            "model_reason": "matches",
            "source": "model-reviewed:gemini-2.5-pro",
            "comment": "",
        },
        {
            "id": "q2",
            "question": "How many active accounts?",
            "gold_sql": "SELECT COUNT(*) FROM crm.accounts WHERE status = 'Active'",
            "table": "crm.accounts",
            "keep": "yes",
            "reason": "matches",
            "model_keep": "no",
            "model_reason": "ambiguous_question",
            "source": "reviewed",
            "human_verified_by": "Priya Patel",
            "comment": "Active means last login within 30 days.",
        },
    ]
    previews = {
        'q1" onclick="evil()': [
            {"region": xss, "email": "secret@corp.com", "revenue": 100.0},
        ],
    }
    out = render_steward_review_html(
        candidates,
        tmp_path / "steward_pack.html",
        title=f"Q1 Review {xss}",
        previews=previews,
    )
    html_text = out.read_text(encoding="utf-8")

    # Strict CSP & offline guarantee (zero external URLs beyond static footer repo link)
    assert f'content="{STEWARD_HTML_CSP}"' in html_text
    assert "http://" not in html_text
    assert "https://" not in html_text.replace("https://github.com/moutasemalakkad/context-lift", "")
    assert "<noscript>" in html_text

    # XSS payloads strictly escaped everywhere
    assert '<script>alert("xss")</script>' not in html_text
    assert "<img src=x onerror=alert(1)>" not in html_text
    assert 'data-candidate-id="q1&quot; onclick=&quot;evil()"' in html_text
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_text

    # PII masked before rendering
    assert "secret@corp.com" not in html_text
    assert "[REDACTED_EMAIL]" in html_text

    # Collapsed SQL disclosure (no open attribute)
    assert '<details class="sql-toggle">' in html_text
    assert "<summary>View SQL</summary>" in html_text
    assert "<details open" not in html_text

    # AI pre-check strictly separated from human sign-off:
    # q1 has source=model-reviewed:..., so human sign-off MUST remain pending
    # and its approve radio MUST NOT be pre-checked.
    assert "AI pre-check (gemini-2.5-pro): suggested keep [matches] (not human sign-off)" in html_text
    assert "Human sign-off: pending" in html_text
    assert "Human decision: Approved (by Priya Patel)" in html_text
    assert "human-approved" in html_text
    # Exactly one radio pre-checked (only q2, which has source=reviewed)
    assert html_text.count(' checked>') == 1

    # Offline JSON export controls present
    assert "Export decisions.json" in html_text
    assert "human_verified_by" in html_text

    # Human writing style: zero em-dashes, en-dashes, or emojis
    assert "\u2014" not in html_text
    assert "\u2013" not in html_text
    assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", html_text)


# ---------------------------------------------------------------------------
# 4. End-to-end round-trip: review.csv -> HTML -> decisions.json -> review.csv
#    -> review.finish() + review.harvest()
# ---------------------------------------------------------------------------

def test_steward_review_round_trip_compatible_with_review_finish_and_harvest(tmp_path):
    # 1. Start from a real review.prepare() + review.draft() sheet
    candidates_csv = tmp_path / "candidates.csv"
    with candidates_csv.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql", "table", "gate_status"])
        writer.writerow([
            "c1", "What is total revenue?",
            "SELECT SUM(sale_price) FROM sales.orders WHERE status = 'Complete'",
            "sales.orders", "ok",
        ])
        writer.writerow([
            "c2", "What is revenue by shipping country?",
            "SELECT country, SUM(sale_price) FROM sales.orders GROUP BY country",
            "sales.orders", "ok",
        ])
        writer.writerow([
            "c3", "List dropdown status values",
            "SELECT DISTINCT status FROM sales.orders",
            "sales.orders", "ok",
        ])

    review_dir = tmp_path / "review"
    prepare(candidates_csv, review_dir)
    sheet_path = review_dir / "review.csv"

    # Model pre-check drafts all three rows
    model_reply = json.dumps([
        {"id": "c1", "keep": "yes", "reason": "matches"},
        {"id": "c2", "keep": "yes", "reason": "matches"},
        {"id": "c3", "keep": "no", "reason": "dropdown_or_metadata"},
    ])
    draft(sheet_path, lambda _prompt: model_reply, model="gemini-2.5-pro")

    # 2. Render HTML review pack directly from review.csv
    pack_path = render_steward_review_html(sheet_path, review_dir / "review_pack.html")
    assert pack_path.is_file()

    # 3. Steward exports decisions.json (approves c1, flags c2 wrong_definition
    #    with a business rule note, marks c3 not_a_question)
    decisions_path = review_dir / "decisions.json"
    decisions_payload = {
        "schema_version": "1",
        "human_verified_by": "Sam Finance",
        "exported_at": "2026-12-02T16:00:00Z",
        "decisions": [
            {
                "id": "c1",
                "decision": "approve",
                "business_note": "",
                "sql_sha256": compute_sql_sha256(
                    "SELECT SUM(sale_price) FROM sales.orders WHERE status = 'Complete'"
                ),
            },
            {
                "id": "c2",
                "decision": "wrong_definition",
                "business_note": "Use shipping_country, not customer signup country.",
                "sql_sha256": compute_sql_sha256(
                    "SELECT country, SUM(sale_price) FROM sales.orders GROUP BY country"
                ),
            },
            {
                "id": "c3",
                "decision": "not_a_question",
                "business_note": "",
                "sql_sha256": compute_sql_sha256(
                    "SELECT DISTINCT status FROM sales.orders"
                ),
            },
            {"id": "missing_id", "decision": "approve", "business_note": ""},
        ],
    }
    decisions_path.write_text(json.dumps(decisions_payload), encoding="utf-8")

    # 4. Import steward decisions back into review.csv
    summary = import_steward_decisions(sheet_path, decisions_path)
    assert summary["updated"] == 3
    assert summary["approved"] == 1
    assert summary["wrong_definition"] == 1
    assert summary["not_a_question"] == 1
    assert summary["comments_added"] == 1
    assert summary["unknown_ids"] == ["missing_id"]

    with sheet_path.open(newline="", encoding="utf-8") as handle:
        updated_rows = list(csv.DictReader(handle))
    by_id = {r["id"]: r for r in updated_rows}

    assert by_id["c1"]["keep"] == "yes"
    assert by_id["c1"]["source"] == "reviewed"
    assert by_id["c1"][HUMAN_VERIFIED_COLUMN] == "Sam Finance"
    assert by_id["c1"]["model_keep"] == "yes"  # model column preserved

    assert by_id["c2"]["keep"] == "no"
    assert by_id["c2"]["reason"] == "does_not_match"
    assert by_id["c2"]["comment"] == "Use shipping_country, not customer signup country."
    assert by_id["c2"]["source"] == "reviewed"
    assert by_id["c2"]["model_keep"] == "yes"  # disagreement preserved!

    assert by_id["c3"]["keep"] == "no"
    assert by_id["c3"]["reason"] == "not_a_question"
    assert by_id["c3"]["source"] == "reviewed"

    # 5. review.finish() produces golds.csv with 1 human-reviewed gold, 0 model-reviewed
    golds_path = tmp_path / "golds.csv"
    finished = finish(sheet_path, golds_path)
    assert finished["kept"] == 1
    assert finished["person_reviewed"] == 1
    assert finished["model_reviewed"] == 0

    # 6. review.harvest() automatically picks up the wrong_definition business note
    harvested = harvest(
        sheet_path,
        lambda _prompt: "- Shipping geography uses `shipping_country`, not signup `country`.",
    )
    assert harvested["comments"] == 1
    assert harvested["lines"] == [
        "- Shipping geography uses `shipping_country`, not signup `country`."
    ]

    # 7. Agreement audit sees 2 agreed (c1, c3) and 1 disagreed (c2) -> 2/3
    agr = compute_human_model_agreement(updated_rows)
    assert agr["human_reviewed"] == 3
    assert agr["compared"] == 3
    assert agr["agreed"] == 2
    assert agr["disagreed"] == 1
    assert agr["rate"] == pytest.approx(2 / 3)


def test_import_steward_decisions_rejects_invalid_decision_or_missing_reviewer(tmp_path):
    sheet = tmp_path / "review.csv"
    sheet.write_text("id,question,keep,reason,comment,source\nq1,?, , , ,mined\n")

    bad_dec = tmp_path / "bad_dec.json"
    bad_dec.write_text(json.dumps({
        "human_verified_by": "Sam",
        "decisions": [{"id": "q1", "decision": "maybe"}],
    }))
    with pytest.raises(ValueError, match="invalid decision"):
        import_steward_decisions(sheet, bad_dec)

    no_rev = tmp_path / "no_rev.json"
    no_rev.write_text(json.dumps({
        "human_verified_by": "",
        "decisions": [{"id": "q1", "decision": "approve"}],
    }))
    with pytest.raises(ValueError, match="missing human_verified_by"):
        import_steward_decisions(sheet, no_rev)


# ---------------------------------------------------------------------------
# 5. Human-vs-model agreement, gate-pass funnel, and near-duplicate checks
# ---------------------------------------------------------------------------

def test_compute_human_model_agreement_refuses_to_fabricate_100_percent_on_ai_drafts():
    """Untouched AI-drafted rows have keep == model_keep and source ==
    'model-reviewed:<model>'. Agreement must report human_reviewed == 0 and
    rate is None, NEVER 100%.
    """
    untouched = [
        {"id": f"q{i}", "keep": "yes", "model_keep": "yes", "source": "model-reviewed:gemini-2.5-pro"}
        for i in range(5)
    ]
    res = compute_human_model_agreement(untouched)
    assert res["human_reviewed"] == 0
    assert res["untouched_model_drafts"] == 5
    assert res["compared"] == 0
    assert res["rate"] is None

    # Mixed sheet: 2 human-reviewed rows (1 agree, 1 disagree) + 3 untouched drafts
    mixed = [
        {"id": "q1", "keep": "yes", "model_keep": "yes", "source": "reviewed"},
        {"id": "q2", "keep": "no", "model_keep": "yes", "source": "reviewed"},
        {"id": "q3", "keep": "yes", "model_keep": "yes", "source": "model-reviewed:gemini-2.5-pro"},
        {"id": "q4", "keep": "no", "model_keep": "no", "source": "model-reviewed:gemini-2.5-pro"},
        {"id": "q5", "keep": "no", "model_keep": "no", "source": "gate-refused:EMPTY"},
    ]
    res_mixed = compute_human_model_agreement(mixed)
    assert res_mixed["human_reviewed"] == 2
    assert res_mixed["untouched_model_drafts"] == 2
    assert res_mixed["compared"] == 2
    assert res_mixed["agreed"] == 1
    assert res_mixed["disagreed"] == 1
    assert res_mixed["rate"] == pytest.approx(0.5)


def test_parse_gate_pass_funnel_handles_ok_warnings_and_multi_defects():
    rows = [
        {"gate_status": "ok", "table": "sales.orders"},
        {"gate_status": "ok (row cap warning)", "table": "sales.orders"},
        {"gate_status": " OK ", "table": "sales.items"},
        {"gate_status": "", "table": "sales.items"},
        {"gate_status": "EMPTY+WHOLE_ROW", "table": "sales.orders"},
        {"gate_status": "MISSING_LITERAL", "table": "crm.users"},
    ]
    funnel = parse_gate_pass_funnel(rows)
    assert funnel["candidates"] == 6
    assert funnel["clean"] == 4
    assert funnel["failed"] == 2
    assert funnel["clean"] + funnel["failed"] == funnel["candidates"]
    assert funnel["pass_rate"] == pytest.approx(4 / 6)
    assert funnel["defects"] == {"EMPTY": 1, "WHOLE_ROW": 1, "MISSING_LITERAL": 1}
    assert "ok (row cap warning)" not in funnel["defects"]

    # Prose parsing support
    parsed = parse_gate_pass_funnel("20 candidates, 14 passed the gate, defects: EMPTY 4, WHOLE_ROW 2")
    assert parsed["candidates"] == 20
    assert parsed["clean"] == 14
    assert parsed["failed"] == 6
    assert parsed["defects"] == {"EMPTY": 4, "WHOLE_ROW": 2}


def test_questions_are_near_duplicates_preserves_distinguishing_business_qualifiers():
    # Must NEVER merge questions differing on financial / cohort / cadence / metric qualifiers
    distinct_pairs = [
        ("What is Net MRR by month?", "What is Gross MRR by month?"),
        ("Active users by region", "Churned users by region"),
        ("Monthly revenue by plan", "Annual revenue by plan"),
        ("New customers by quarter", "Returning customers by quarter"),
        ("Total revenue by product", "Total margin by product"),
        ("Conversion count by channel", "Conversion rate by channel"),
        ("Q1 revenue by store", "Q2 revenue by store"),
        ("Top 5 products by revenue", "Top 10 products by revenue"),
        ("Revenue in 2024 by state", "Revenue in 2025 by state"),
    ]
    for q1, q2 in distinct_pairs:
        assert not questions_are_near_duplicates(q1, q2), (q1, q2)

    # Genuine formatting and minor wording duplicates still caught
    duplicate_pairs = [
        ("What is Net MRR by month?", "what is net mrr by month"),
        ("Total sales in each order state", "Total sales by order state"),
        ("How many orders were shipped?", "How many orders were shipped"),
    ]
    for q1, q2 in duplicate_pairs:
        assert questions_are_near_duplicates(q1, q2), (q1, q2)
