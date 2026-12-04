# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Targeted regression tests for v0.2.1 Business Steward HTML & SQL Contract polish:

1. JOIN ... ON constant filters and SCD-2 / date-as-of join rules surfaced in
   AnswerContract and rendered HTML (pure equi-join links excluded).
2. Multi-CTE formula expansion (source tables, grain, exclusions, and separate
   aggregation / anti-fan-out semantics) with zero raw SQL leaks in plain-English
   contract text.
3. Human-readable numeric preview formatting with IEEE-754 tail cleanup while
   preserving IDs, years, timestamps, small rates, and PII redaction.
4. Semantic human sign-off badges (never green verified on rejections) with
   WCAG AA contrast >= 4.5:1.
5. Fail-closed --domain filtering with CLI stderr and HTML warning banners
   instead of silently dumping unrelated rows, plus data-domains and
   #domain-filter-select rendering from explicit tags or table-schema inference.
"""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal
import pathlib
import re

from context_lift.commands.curate_cmds import _cmd_review
from context_lift.steward_review import (
    STEWARD_HTML_CSP,
    mask_preview_rows,
    render_steward_review_html,
    row_domains,
    summarize_sql_contract,
)


def _wcag_luminance(hex_color: str) -> float:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(ch * 2 for ch in cleaned)
    rgb = [int(cleaned[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
        for c in rgb
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _wcag_contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1 = _wcag_luminance(fg_hex)
    l2 = _wcag_luminance(bg_hex)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _contract_section_html(full_html: str) -> str:
    """Extract only the Plain-English Answer Contract HTML (excluding collapsed View SQL)."""
    sections = re.findall(r'<section class="contract">.*?</section>', full_html, re.S)
    return "\n".join(sections)


# ---------------------------------------------------------------------------
# 1. JOIN ... ON constant filters & SCD-2 date-as-of join semantics
# ---------------------------------------------------------------------------


def test_join_on_constant_exclusions_and_ap_payment_filters_surface_in_contract_and_html(
    tmp_path: pathlib.Path,
):
    sql_tickets = """
    SELECT
        c.segment,
        COUNT(DISTINCT t.tkt_id) AS open_tickets
    FROM sup_cust c
    LEFT JOIN sup_tkt_hdr t
        ON t.cust_id = c.cust_id
        AND t.tkt_status != 'SPAM'
        AND t.deleted_at IS NULL
        AND t.is_internal = 0
    GROUP BY c.segment
    """
    c_tkt = summarize_sql_contract(sql_tickets)

    # Pure equi-join key link (cust_id = cust_id) must NOT clutter filters or join rules
    assert not any("cust_id" in item for item in c_tkt.inclusions)
    assert not any("cust_id" in item for item in c_tkt.exclusions)
    assert not any("cust_id" in item for item in c_tkt.join_rules)

    # Constant exclusions from LEFT JOIN ... ON must appear in Exclusions AND Join & As-Of Rules
    assert any("tkt_status" in e and "SPAM" in e for e in c_tkt.exclusions)
    assert any("deleted_at" in e and "deleted" in e for e in c_tkt.exclusions)
    assert any("is_internal" in e and "internal" in e for e in c_tkt.exclusions)
    assert any("sup_tkt_hdr" in jr and "SPAM" in jr and "deleted_at" in jr for jr in c_tkt.join_rules)

    # Zero raw SQL fragments in plain-English fields
    plain_tkt = " ".join(
        [c_tkt.summary, *c_tkt.metrics, *c_tkt.inclusions, *c_tkt.exclusions, *c_tkt.join_rules]
    )
    assert "IS NULL" not in plain_tkt
    assert "IS NOT NULL" not in plain_tkt
    assert "t." not in plain_tkt
    assert "c." not in plain_tkt

    sql_ap = """
    SELECT
        i.vendor_id,
        SUM(i.inv_amt_usd) - SUM(COALESCE(p.pmt_amt_usd, 0)) AS open_ap_usd
    FROM erp_ap_inv i
    LEFT JOIN erp_ap_pmt_ln p
        ON p.inv_id = i.inv_id
        AND p.pmt_status = 'POSTED'
        AND p.pmt_dt <= '2025-12-31'
    WHERE i.inv_status != 'VOID'
    GROUP BY i.vendor_id
    """
    c_ap = summarize_sql_contract(sql_ap)
    assert any("pmt_status" in inc and "POSTED" in inc for inc in c_ap.inclusions)
    assert any("pmt_dt" in inc and "2025-12-31" in inc for inc in c_ap.inclusions)
    assert any("inv_status" in exc and "VOID" in exc for exc in c_ap.exclusions)
    assert any("erp_ap_pmt_ln" in jr and "POSTED" in jr and "2025-12-31" in jr for jr in c_ap.join_rules)
    assert all("COALESCE" not in m and "i." not in m and "p." not in m for m in c_ap.metrics)

    # Rendered HTML surfaces Join & As-Of Rules and Exclusions inside the contract section
    out = render_steward_review_html(
        [
            {"id": "t1", "question": "Open tickets by segment?", "gold_sql": sql_tickets, "table": "sup_tkt_hdr"},
            {"id": "a1", "question": "Open AP by vendor?", "gold_sql": sql_ap, "table": "erp_ap_inv"},
        ],
        tmp_path / "joins.html",
    )
    html_text = out.read_text(encoding="utf-8")
    contract_html = _contract_section_html(html_text)
    assert "Join &amp; As-Of Rules" in contract_html
    assert "SPAM" in contract_html
    assert "deleted_at" in contract_html
    assert "POSTED" in contract_html
    assert "2025-12-31" in contract_html
    assert "COALESCE(" not in contract_html
    assert "IS NULL" not in contract_html


def test_scd2_date_as_of_interval_between_and_is_current_join_rules(tmp_path: pathlib.Path):
    sql_interval = """
    SELECT
        t.region,
        SUM(COALESCE(l.amt, 0) * fx.rate) AS rev_usd
    FROM rev_txn t
    JOIN rev_txn_ln l ON l.txn_id = t.txn_id
    JOIN fx_rates fx
        ON fx.ccy = t.ccy
        AND fx.rate_type = 'SPOT'
        AND t.txn_dt >= fx.valid_from
        AND t.txn_dt < fx.valid_to
    GROUP BY t.region
    """
    c_int = summarize_sql_contract(sql_interval)
    assert any("rate_type" in inc and "SPOT" in inc for inc in c_int.inclusions)
    assert any(
        "matched as of txn_dt between valid_from and valid_to" in jr
        for jr in c_int.join_rules
    )
    assert not any("ccy" in jr for jr in c_int.join_rules)
    assert all("COALESCE" not in m and "l." not in m and "fx." not in m for m in c_int.metrics)

    sql_between_and_current = """
    SELECT c.tier, SUM(o.amount) AS total_rev
    FROM orders o
    JOIN dim_customer c
        ON c.cust_id = o.cust_id
        AND o.order_dt BETWEEN c.valid_from AND c.valid_to
    JOIN dim_product p
        ON p.prod_id = o.prod_id
        AND p.is_current = 1
    GROUP BY c.tier
    """
    c_bc = summarize_sql_contract(sql_between_and_current)
    assert any(
        "matched as of order_dt between valid_from and valid_to" in jr
        for jr in c_bc.join_rules
    )
    assert any("current record only" in jr for jr in c_bc.join_rules)
    assert any("current record only" in inc for inc in c_bc.inclusions)

    sql_open_ended = """
    SELECT t.region, SUM(t.amt * fx.rate) AS rev
    FROM txns t
    JOIN fx_rates fx
        ON fx.ccy = t.ccy
        AND t.txn_dt >= fx.valid_from
        AND (fx.valid_to IS NULL OR t.txn_dt < fx.valid_to)
    GROUP BY t.region
    """
    c_open = summarize_sql_contract(sql_open_ended)
    assert any(
        "matched as of txn_dt between valid_from and valid_to" in jr
        and "open-ended" in jr
        for jr in c_open.join_rules
    )

    pack = render_steward_review_html(
        [{"id": "fx1", "question": "FX-adjusted revenue by region?", "gold_sql": sql_interval}],
        tmp_path / "scd2.html",
    )
    contract_html = _contract_section_html(pack.read_text(encoding="utf-8"))
    assert "matched as of txn_dt between valid_from and valid_to" in contract_html
    assert "SPOT" in contract_html
    assert "fx." not in contract_html
    assert "COALESCE" not in contract_html


# ---------------------------------------------------------------------------
# 2. Multi-CTE formula expansion & zero raw SQL leaks
# ---------------------------------------------------------------------------


def test_multi_cte_formula_expansion_and_zero_raw_sql_leaks_in_html(tmp_path: pathlib.Path):
    sql = """
    WITH inv AS (
        SELECT
            h.acct_id,
            SUM(CASE WHEN l.is_tax = 0 THEN l.line_amt_usd ELSE 0 END) AS inv_net_usd
        FROM bill_inv_ln l
        JOIN bill_inv_hdr h ON h.inv_id = l.inv_id
        WHERE h.inv_status != 'VOID'
        GROUP BY h.acct_id
    ),
    crm AS (
        SELECT
            c.acct_id,
            SUM(c.cr_amt_usd) AS cr_usd
        FROM bill_cr_memo c
        WHERE c.status = 'POSTED'
          AND c.deleted_at IS NULL
        GROUP BY c.acct_id
    ),
    adj AS (
        SELECT
            a.acct_id,
            SUM(a.adj_amt_usd) AS adj_usd
        FROM rev_adj_bak a
        WHERE a.is_void = 0
        GROUP BY a.acct_id
    )
    SELECT
        inv.acct_id,
        COALESCE(inv.inv_net_usd, 0) - COALESCE(crm.cr_usd, 0) + COALESCE(adj.adj_usd, 0) AS net_recognized_rev_usd
    FROM inv
    LEFT JOIN crm ON crm.acct_id = inv.acct_id
    LEFT JOIN adj ON adj.acct_id = inv.acct_id
    ORDER BY net_recognized_rev_usd DESC
    """
    contract = summarize_sql_contract(sql, question="What is net recognized revenue by account?")

    # Real warehouse tables surfaced; CTE aliases excluded from sources
    assert set(contract.sources) == {"bill_inv_ln", "bill_inv_hdr", "bill_cr_memo", "rev_adj_bak"}
    assert contract.grain == ("acct_id",)

    # Outer metric formula expands each CTE's meaning and source table in plain English
    assert len(contract.metrics) == 1
    metric = contract.metrics[0]
    assert "bill_inv_ln" in metric
    assert "bill_cr_memo" in metric
    assert "rev_adj_bak" in metric
    assert "minus" in metric and "plus" in metric
    assert "net_recognized_rev_usd" in metric

    # Calculation steps document each CTE's source, grain, exclusions, and separate aggregation
    steps_blob = " ".join(contract.cte_steps)
    assert "bill_inv_ln" in steps_blob
    assert "bill_cr_memo" in steps_blob
    assert "rev_adj_bak" in steps_blob
    assert "acct_id" in steps_blob
    assert "VOID" in steps_blob
    assert "tax" in steps_blob.lower()
    assert "deleted_at" in steps_blob
    assert "is_void" in steps_blob
    assert "aggregates independently" in steps_blob
    assert "fan-out" in steps_blob

    # Zero raw SQL leaks anywhere in plain-English contract fields
    plain_blob = " ".join([
        contract.summary,
        *contract.metrics,
        *contract.inclusions,
        *contract.exclusions,
        *contract.join_rules,
        *contract.cte_steps,
        *contract.grain,
        *contract.ordering,
    ])
    for forbidden in ("COALESCE", "CASE WHEN", "THEN 1 ELSE 0", "IS NULL", "IS NOT NULL", "inv.", "crm.", "adj.", "l.", "h."):
        assert forbidden not in plain_blob, f"raw SQL leaked into contract: {forbidden!r}"

    # Verify rendered HTML contract section stays clean and offline
    out = render_steward_review_html(
        [{"id": "rev1", "question": "Net recognized revenue by account?", "gold_sql": sql}],
        tmp_path / "multi_cte.html",
    )
    html_text = out.read_text(encoding="utf-8")
    contract_html = _contract_section_html(html_text)
    assert "Calculation Steps" in contract_html
    assert "bill_cr_memo" in contract_html
    assert "rev_adj_bak" in contract_html
    assert "aggregates independently" in contract_html
    assert "COALESCE(" not in contract_html
    assert "CASE WHEN" not in contract_html
    assert "IS NULL" not in contract_html


# ---------------------------------------------------------------------------
# 3. Numeric preview formatting & PII masking integrity
# ---------------------------------------------------------------------------


def test_mask_preview_rows_formats_floats_cleanly_while_preserving_ids_timestamps_and_pii(
    tmp_path: pathlib.Path,
):
    rows = [
        {
            "gross_rev": 8241395.670000001,
            "nps_score": -34.42622950819672,
            "order_total": 265649.0,
            "conv_rate": 0.0045,
            "noisy_rate": 0.0045000000000000005,
            "fx_rate": 1.08450000001,
            "neg_zero": -0.0,
            "year": 2025,
            "fiscal_year": 2026.0,
            "order_id": 123456,
            "order_count": 12500,
            "created_at": "2025-01-15T10:30:00Z",
            "str_float": "8241395.670000001",
            "dec_nps": Decimal("-34.42622950819672"),
            "customer_email": "alice@corp.example",
            "acct_num": "987654321012",
            "big_id": 987654321012,
            "notes": "Call (415) 555-0199 SSN 123-45-6789",
        }
    ]
    masked = mask_preview_rows(rows)
    r0 = masked[0]

    assert r0["gross_rev"] == "8,241,395.67"
    assert r0["nps_score"] == "-34.43"
    assert r0["order_total"] == "265,649"
    assert r0["conv_rate"] == "0.0045"
    assert r0["noisy_rate"] == "0.0045"
    assert r0["fx_rate"] == "1.0845"
    assert r0["neg_zero"] == "0"
    assert r0["str_float"] == "8,241,395.67"
    assert r0["dec_nps"] == "-34.43"
    assert r0["order_count"] == "12,500"

    # Never add commas to years, IDs, or timestamps
    assert r0["year"] == "2025"
    assert r0["fiscal_year"] == "2026"
    assert r0["order_id"] == "123456"
    assert r0["created_at"] == "2025-01-15T10:30:00Z"

    # PII still masked and floats never corrupted into [REDACTED_ID]
    assert r0["customer_email"] == "[REDACTED_EMAIL]"
    assert r0["acct_num"] == "[REDACTED_ID]"
    assert r0["big_id"] == "[REDACTED_ID]"
    assert "[REDACTED_PHONE]" in r0["notes"]
    assert "[REDACTED_SSN]" in r0["notes"]
    assert "[REDACTED_ID]" not in r0["gross_rev"]
    assert "[REDACTED_ID]" not in r0["nps_score"]

    # Rendered HTML displays crisp numbers and never raw IEEE-754 tails
    out = render_steward_review_html(
        [{"id": "n1", "question": "Revenue summary?", "gold_sql": "SELECT 1"}],
        tmp_path / "nums.html",
        previews={"n1": rows},
    )
    html_text = out.read_text(encoding="utf-8")
    assert "8,241,395.67" in html_text
    assert "-34.43" in html_text
    assert "265,649" in html_text
    assert "8241395.670000001" not in html_text
    assert "-34.42622950819672" not in html_text


# ---------------------------------------------------------------------------
# 4. Semantic human sign-off badges (no green verified badge on rejections)
# ---------------------------------------------------------------------------


def test_human_signoff_badges_reflect_semantic_decisions_and_wcag_aa_contrast(
    tmp_path: pathlib.Path,
):
    candidates = [
        {
            "id": "p1",
            "question": "Pending question?",
            "gold_sql": "SELECT COUNT(*) FROM t",
            "source": "mined",
        },
        {
            "id": "m1",
            "question": "AI drafted question?",
            "gold_sql": "SELECT COUNT(*) FROM t",
            "keep": "yes",
            "reason": "matches",
            "model_keep": "yes",
            "model_reason": "matches",
            "source": "model-reviewed:gemini-2.5-pro",
        },
        {
            "id": "ok1",
            "question": "Approved revenue?",
            "gold_sql": "SELECT SUM(amt) FROM t",
            "keep": "yes",
            "reason": "matches",
            "source": "reviewed",
            "human_verified_by": "Dana",
        },
        {
            "id": "wd1",
            "question": "Wrong definition revenue?",
            "gold_sql": "SELECT SUM(amt) FROM t",
            "keep": "no",
            "reason": "does_not_match",
            "comment": "Must exclude tax.",
            "source": "reviewed",
            "human_verified_by": "Dana",
        },
        {
            "id": "nq1",
            "question": "List enum values",
            "gold_sql": "SELECT DISTINCT status FROM t",
            "keep": "no",
            "reason": "not_a_question",
            "source": "reviewed",
            "human_verified_by": "Dana",
        },
        {
            "id": "rj1",
            "question": "Ambiguous metric?",
            "gold_sql": "SELECT SUM(x) FROM t",
            "keep": "no",
            "reason": "ambiguous_question",
            "source": "reviewed",
            "human_verified_by": "Dana",
        },
    ]
    out = render_steward_review_html(candidates, tmp_path / "badges.html")
    html_text = out.read_text(encoding="utf-8")

    # Extract each card by candidate id
    cards = {
        m.group(1): m.group(0)
        for m in re.finditer(r'<article class="card[^"]*" data-candidate-id="([^"]+)"[^>]*>.*?</article>', html_text, re.S)
    }
    assert set(cards) == {"p1", "m1", "ok1", "wd1", "nq1", "rj1"}

    assert 'class="badge human-pending" data-role="human-signoff">Human sign-off: pending</span>' in cards["p1"]
    assert 'class="badge human-pending" data-role="human-signoff">Human sign-off: pending</span>' in cards["m1"]
    assert 'class="badge human-approved" data-role="human-signoff">Human decision: Approved (by Dana)</span>' in cards["ok1"]

    # Rejected rows MUST NOT carry green approved/verified badges
    assert 'class="badge human-wrong-definition" data-role="human-signoff">Human decision: Wrong definition (by Dana)</span>' in cards["wd1"]
    assert "human-approved" not in cards["wd1"]
    assert "human-verified" not in cards["wd1"]
    assert "verified" not in cards["wd1"].lower()

    assert 'class="badge human-not-a-question" data-role="human-signoff">Human decision: Not a business question (by Dana)</span>' in cards["nq1"]
    assert "human-approved" not in cards["nq1"]
    assert "human-verified" not in cards["nq1"]

    assert 'class="badge human-rejected" data-role="human-signoff">Human decision: Rejected (by Dana)</span>' in cards["rj1"]
    assert "human-approved" not in cards["rj1"]
    assert "human-verified" not in cards["rj1"]

    # Verify WCAG AA contrast >= 4.5:1 on all four badge color pairs
    css = html_text.split("<style>", 1)[1].split("</style>", 1)[0]
    for prefix in ("pending", "approved", "rejected", "notq"):
        m_bg = re.search(rf"--{prefix}-bg:\s*(#[0-9a-fA-F]{{3,6}})", css)
        m_ink = re.search(rf"--{prefix}-ink:\s*(#[0-9a-fA-F]{{3,6}})", css)
        assert m_bg and m_ink, f"missing CSS vars for {prefix}"
        ratio = _wcag_contrast_ratio(m_ink.group(1), m_bg.group(1))
        assert ratio >= 4.5, f"{prefix} badge contrast {ratio:.2f}:1 below WCAG AA 4.5:1"


# ---------------------------------------------------------------------------
# 5. Hardened --domain filtering & multi-domain client-side UI
# ---------------------------------------------------------------------------


def test_domain_filter_without_spec_or_domain_column_warns_instead_of_dumping_unrelated_rows(
    tmp_path: pathlib.Path,
    capsys,
):
    sheet = tmp_path / "mixed_review.csv"
    with sheet.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql", "table", "source"])
        writer.writerow(["p1", "Daily active product events?", "SELECT COUNT(*) FROM prod_events", "prod_events", "mined"])
        writer.writerow(["s1", "P0 SRE incidents this month?", "SELECT COUNT(*) FROM sre_incidents", "sre_incidents", "mined"])
        writer.writerow(["x1", "Probe <script>alert(1)</script>?", "SELECT COUNT(*) FROM xss_probe", "xss_probe", "mined"])

    args = argparse.Namespace(
        candidates=None,
        sheet=str(sheet),
        out=None,
        html=True,
        db=None,
        domain="finance",
        spec=None,
        timeout=60.0,
        agreement=False,
        import_decisions=None,
        harvest=False,
        draft=False,
    )
    assert _cmd_review(args) == 0
    captured = capsys.readouterr()

    # Clear warning emitted on CLI stderr
    assert "warning:" in captured.err.lower()
    assert "finance" in captured.err
    assert "0 of 3" in captured.err

    html_text = (tmp_path / "steward_review.html").read_text(encoding="utf-8")
    # Prominent HTML header warning banner present; unrelated rows NOT dumped under Domain: finance
    assert 'id="domain-filter-warning"' in html_text
    assert "Domain filter: finance (0 matched)" in html_text
    assert ">Domain: finance</span>" not in html_text
    assert "Daily active product events?" not in html_text
    assert "P0 SRE incidents this month?" not in html_text
    assert "xss_probe" not in html_text

    # Direct render_steward_review_html call without CLI also fails closed and escapes XSS domain names
    direct_out = render_steward_review_html(
        sheet,
        tmp_path / "direct_domain.html",
        domain='finance"<script>alert(1)</script>',
    )
    direct_html = direct_out.read_text(encoding="utf-8")
    assert 'id="domain-filter-warning"' in direct_html
    assert "Daily active product events?" not in direct_html
    assert "<script>alert(1)</script>" not in direct_html
    assert f'content="{STEWARD_HTML_CSP}"' in direct_html


def test_multi_domain_toolbar_and_card_data_domains_from_tags_and_schema_inference(
    tmp_path: pathlib.Path,
):
    # Case A: multi-domain sheet with NO domain/tags column -> inferred from table schemas & SQL
    schema_rows = [
        {"id": "f1", "question": "Billed revenue?", "gold_sql": "SELECT SUM(amt) FROM finance.invoices", "table": "finance.invoices"},
        {"id": "p1", "question": "Product signups?", "gold_sql": "SELECT COUNT(*) FROM product.events", "table": "product.events"},
        {"id": "s1", "question": "Open SRE alerts?", "gold_sql": "SELECT COUNT(*) FROM sre.incidents", "table": "sre.incidents"},
        {"id": "sup1", "question": "Open tickets?", "gold_sql": "SELECT COUNT(*) FROM support.tickets", "table": ""},
    ]
    assert row_domains(schema_rows[0]) == ("finance",)
    assert row_domains(schema_rows[3]) == ("support",)

    inferred_pack = render_steward_review_html(schema_rows, tmp_path / "inferred.html")
    inferred_html = inferred_pack.read_text(encoding="utf-8")
    assert 'id="domain-filter-select"' in inferred_html
    assert '<option value="">All domains (4)</option>' in inferred_html
    for dom in ("finance", "product", "sre", "support"):
        assert f'data-domains="{dom}"' in inferred_html
        assert f'<option value="{dom}">{dom} (1)</option>' in inferred_html

    # --domain finance without --spec matches finance.invoices via schema prefix cleanly
    scoped_pack = render_steward_review_html(schema_rows, tmp_path / "scoped.html", domain="finance")
    scoped_html = scoped_pack.read_text(encoding="utf-8")
    assert ">Domain: finance</span>" in scoped_html
    assert "Billed revenue?" in scoped_html
    assert "Product signups?" not in scoped_html
    assert "Open SRE alerts?" not in scoped_html
    assert 'id="domain-filter-warning"' not in scoped_html

    # Case B: explicit tags column populates data-domains and #domain-filter-select
    tagged_rows = [
        {"id": "t1", "question": "Net MRR?", "gold_sql": "SELECT SUM(mrr) FROM mrr", "tags": "finance, billing"},
        {"id": "t2", "question": "Error budget?", "gold_sql": "SELECT COUNT(*) FROM errs", "tags": "sre"},
    ]
    tagged_pack = render_steward_review_html(tagged_rows, tmp_path / "tagged.html")
    tagged_html = tagged_pack.read_text(encoding="utf-8")
    assert 'id="domain-filter-select"' in tagged_html
    assert 'data-domains="finance,billing"' in tagged_html
    assert 'data-domains="sre"' in tagged_html
    assert '<option value="billing">billing (1)</option>' in tagged_html

    # Case C: generic SQLite schema `main.*` does NOT fabricate a fake domain dropdown
    sqlite_rows = [
        {"id": "q1", "question": "Orders?", "gold_sql": "SELECT COUNT(*) FROM main.orders", "table": "main.orders"},
        {"id": "q2", "question": "Users?", "gold_sql": "SELECT COUNT(*) FROM main.users", "table": "main.users"},
    ]
    assert row_domains(sqlite_rows[0]) == ()
    sqlite_pack = render_steward_review_html(sqlite_rows, tmp_path / "sqlite_main.html")
    sqlite_html = sqlite_pack.read_text(encoding="utf-8")
    assert 'id="domain-filter-select"' not in sqlite_html

    # Offline guarantee + human writing style across generated packs
    for text in (inferred_html, scoped_html, tagged_html, sqlite_html):
        assert "http://" not in text
        assert "https://" not in text.replace("https://github.com/moutasemalakkad/context-lift", "")
        assert "\u2014" not in text
        assert "\u2013" not in text
        assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", text)


# ---------------------------------------------------------------------------
# 6. v0.2.1 polish regressions (Bug 3: precedence, single-CTE entity,
#    untruncated multi-CTE summaries, clean exclusion grammar)
# ---------------------------------------------------------------------------


def test_steward_expr_preserves_add_sub_precedence_inside_mul_and_div():
    sql_sum = (
        "SELECT SUM((gross_amt_lcl - tax_amt_lcl) * fx_mult) AS net_rev_usd "
        "FROM fin_ord_ln WHERE ord_stat_cd != 'VOID' AND is_test = 0"
    )
    c_sum = summarize_sql_contract(sql_sum)
    assert "(gross_amt_lcl minus tax_amt_lcl) * fx_mult" in c_sum.metrics[0]
    assert "gross_amt_lcl minus tax_amt_lcl * fx_mult" not in c_sum.metrics[0]
    assert "(gross_amt_lcl minus tax_amt_lcl) * fx_mult" in c_sum.summary
    assert "gross_amt_lcl minus tax_amt_lcl * fx_mult" not in c_sum.summary

    sql_bare = "SELECT (gross_amt_lcl - tax_amt_lcl) * fx_mult AS net_line_usd FROM fin_ord_ln"
    c_bare = summarize_sql_contract(sql_bare)
    assert "(gross_amt_lcl minus tax_amt_lcl) * fx_mult" in c_bare.metrics[0]
    assert "gross_amt_lcl minus tax_amt_lcl * fx_mult" not in c_bare.metrics[0]

    sql_div = "SELECT (gross_amt_lcl - tax_amt_lcl) / (list_amt_lcl + fee_amt_lcl) AS net_ratio FROM fin_ord_ln"
    c_div = summarize_sql_contract(sql_div)
    assert "(gross_amt_lcl minus tax_amt_lcl)" in c_div.metrics[0]
    assert "(list_amt_lcl plus fee_amt_lcl)" in c_div.metrics[0]


def test_steward_single_cte_surfaces_inner_grouping_entity_instead_of_rows():
    sql_q32 = """
    WITH per_cust AS (
      SELECT cust_acct_id, COUNT(*) AS order_cnt
      FROM fin_ord_hdr
      WHERE ord_stat_cd != 'VOID'
      GROUP BY cust_acct_id
      HAVING COUNT(*) >= 3
    )
    SELECT COUNT(*) AS loyal_customers FROM per_cust
    """
    c = summarize_sql_contract(sql_q32)
    assert "cust_acct_id" in c.metrics[0]
    assert "Count of unique cust_acct_id" in c.metrics[0]
    assert "Count of rows" not in c.metrics[0]
    assert "Count of rows" not in c.summary
    assert "cust_acct_id" in c.summary

    # Positional GROUP BY 1 resolves to the 1st SELECT column instead of literal "1"
    sql_pos = """
    WITH per_cust AS (
      SELECT cust_acct_id, COUNT(*) AS order_cnt
      FROM fin_ord_hdr
      GROUP BY 1
      HAVING COUNT(*) >= 3
    )
    SELECT COUNT(*) AS loyal_customers FROM per_cust
    """
    c_pos = summarize_sql_contract(sql_pos)
    assert "Count of unique cust_acct_id" in c_pos.metrics[0]
    assert "unique 1" not in c_pos.metrics[0]

    # SELECT DISTINCT CTE also surfaces the distinct entity column
    sql_distinct = """
    WITH active_cust AS (
      SELECT DISTINCT cust_acct_id
      FROM fin_ord_hdr
      WHERE ord_stat_cd = 'COMPLETE'
    )
    SELECT COUNT(*) AS active_customers FROM active_cust
    """
    c_dist = summarize_sql_contract(sql_distinct)
    assert "Count of unique cust_acct_id" in c_dist.metrics[0]


def test_steward_multi_cte_summary_and_steps_are_not_truncated(tmp_path: pathlib.Path):
    sql_q18 = """
    WITH line_net AS (
      SELECT l.ord_id, l.cust_acct_id, l.prod_id,
             SUM((l.gross_amt_lcl - l.tax_amt_lcl) * fx.fx_mult) AS net_sales_usd
      FROM fin_ord_ln l
      JOIN fin_fx_rt fx ON l.ccy_cd = fx.ccy_cd
      JOIN dim_prod p ON l.prod_id = p.prod_id
      WHERE l.ord_stat_cd != 'VOID' AND l.is_test = 0
      GROUP BY l.ord_id, l.cust_acct_id, l.prod_id
    ),
    refund_agg AS (
      SELECT r.ord_id, SUM(r.refund_amt_usd) AS refund_usd
      FROM fin_refunds r
      WHERE r.refund_stat_cd = 'POSTED'
      GROUP BY r.ord_id
    )
    SELECT c.region_cd, c.tier_cd,
           SUM(n.net_sales_usd) AS gross_net_usd,
           SUM(COALESCE(rf.refund_usd, 0)) AS total_refund_usd,
           SUM(n.net_sales_usd - COALESCE(rf.refund_usd, 0)) AS final_net_usd,
           COUNT(DISTINCT n.ord_id) AS order_cnt
    FROM line_net n
    LEFT JOIN refund_agg rf ON n.ord_id = rf.ord_id
    JOIN dim_cust c ON n.cust_acct_id = c.cust_acct_id
    JOIN dim_geo g ON c.geo_id = g.geo_id
    WHERE c.is_internal = 0 AND g.country_cd != 'XX'
    GROUP BY c.region_cd, c.tier_cd
    """
    c = summarize_sql_contract(sql_q18)

    # All 4 metrics, all 6 real source tables, and complete multi-CTE formula preserved (zero truncation)
    assert len(c.metrics) == 4
    assert len(c.sources) == 6
    assert "(+" not in c.summary
    for expected in (
        "gross_net_usd",
        "total_refund_usd",
        "final_net_usd",
        "order_cnt",
        "(gross_amt_lcl minus tax_amt_lcl) * fx_mult",
        "fin_ord_ln",
        "fin_fx_rt",
        "dim_prod",
        "fin_refunds",
        "dim_cust",
        "dim_geo",
        "region_cd",
        "tier_cd",
    ):
        assert expected in c.summary, f"missing {expected!r} in multi-CTE summary"

    steps_blob = " ".join(c.cte_steps)
    assert "line_net" in steps_blob
    assert "refund_agg" in steps_blob
    assert "(gross_amt_lcl minus tax_amt_lcl) * fx_mult" in steps_blob
    assert "(+" not in steps_blob

    out = render_steward_review_html(
        [{"id": "q18", "question": "Regional net sales after refunds?", "gold_sql": sql_q18}],
        tmp_path / "q18.html",
    )
    contract_html = _contract_section_html(out.read_text(encoding="utf-8"))
    assert "final_net_usd" in contract_html
    assert "order_cnt" in contract_html
    assert "(gross_amt_lcl minus tax_amt_lcl) * fx_mult" in contract_html
    assert "(+" not in contract_html


def test_steward_summary_and_html_never_use_with_excludes_grammar(tmp_path: pathlib.Path):
    queries = [
        (
            "e1",
            "Net revenue?",
            "SELECT SUM((gross_amt_lcl - tax_amt_lcl) * fx_mult) AS net_rev "
            "FROM fin_ord_ln WHERE ord_stat_cd != 'VOID' AND is_test = 0 AND deleted_at IS NULL",
        ),
        (
            "e2",
            "Loyal customers?",
            "WITH per_cust AS ("
            "  SELECT cust_acct_id, COUNT(*) AS n FROM fin_ord_hdr "
            "  WHERE ord_stat_cd != 'VOID' AND is_internal = 0 GROUP BY cust_acct_id"
            ") SELECT COUNT(*) AS cnt FROM per_cust",
        ),
    ]
    for qid, qtext, sql in queries:
        c = summarize_sql_contract(sql, question=qtext)
        assert "with excludes" not in c.summary.lower(), c.summary
        assert "excluding " in c.summary.lower(), c.summary
        for step in c.cte_steps:
            assert "with excludes" not in step.lower(), step
        # Backward compatibility: contract.exclusions retains "excludes ..." items
        assert any(e.lower().startswith("excludes ") for e in c.exclusions)

    out = render_steward_review_html(
        [{"id": qid, "question": qtext, "gold_sql": sql} for qid, qtext, sql in queries],
        tmp_path / "grammar.html",
    )
    html_text = out.read_text(encoding="utf-8")
    assert "with excludes" not in html_text.lower()
    assert "excluding " in html_text.lower()
