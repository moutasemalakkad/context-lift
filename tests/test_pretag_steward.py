# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Targeted regression tests for Pre-Tag Polish Item 4:

- `ux NEW-01` / `NEW-02`: Steward HTML Review Pack `--db` previews, decimal/float
  masking integrity, CTE/ratio Answer Contracts, partial-export warnings,
  mandatory `business_note` on `wrong_definition`, `localStorage` autosave,
  domain filtering (`--domain` + client-side UI), and WCAG AA `.pill` contrast.
- `ux NEW-08`: `bundle.py` zero-baseline safety honesty (no green `SAFE` at 0%).
- `R2-01`: CSV formula injection escaping on `gold_sql`, `comment`, and
  `human_verified_by` in `review.csv`, with clean round-trip unescaping.
- `NEW-07`: dbt-style `columns:` YAML lists in `export.py`.
"""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal
import json
import pathlib
import re
import sqlite3

import duckdb
import pytest

from context_lift import bundle
from context_lift.commands.curate_cmds import _cmd_review
from context_lift.export import build_arms, read_spec
from context_lift.review import draft, finish, harvest, prepare
from context_lift.steward_review import (
    HUMAN_VERIFIED_COLUMN,
    STEWARD_HTML_CSP,
    compute_sql_sha256,
    import_steward_decisions,
    mask_preview_rows,
    render_steward_review_html,
    summarize_sql_contract,
)

yaml = pytest.importorskip("yaml")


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


# ---------------------------------------------------------------------------
# 1. Float/Decimal masking & _cmd_review --html --db masked previews
# ---------------------------------------------------------------------------


def test_mask_preview_rows_preserves_long_decimals_and_masks_long_id_strings():
    rows = [
        {
            "metric": "Net Revenue",
            "dollar_float": 7712484.1234567890123,
            "dollar_str": "7712484.1234567890123",
            "nps_float": 42.123456789012,
            "nps_decimal": Decimal("42.123456789012"),
            "narrative": "Avg was 42.123456789012 on account 987654321098",
            "acct_text": "987654321012",
            "big_int_id": 987654321012,
        }
    ]
    masked = mask_preview_rows(rows)
    assert len(masked) == 1
    r0 = masked[0]
    assert "[REDACTED_ID]" not in r0["dollar_str"]
    assert r0["dollar_str"] == "7,712,484.12"
    assert "[REDACTED_ID]" not in r0["dollar_float"]
    assert r0["dollar_float"] == "7,712,484.12"
    assert "[REDACTED_ID]" not in r0["nps_float"]
    assert r0["nps_float"] == "42.12"
    assert r0["nps_decimal"] == "42.12"
    assert "42.123456789012" in r0["narrative"]
    assert "987654321098" not in r0["narrative"]
    assert r0["narrative"].endswith("[REDACTED_ID]")
    assert r0["acct_text"] == "[REDACTED_ID]"
    assert r0["big_int_id"] == "[REDACTED_ID]"

    # format_numbers=False keeps full exact digits while still preventing [REDACTED_ID] corruption
    exact = mask_preview_rows(rows, format_numbers=False)[0]
    assert exact["dollar_str"] == "7712484.1234567890123"
    assert exact["dollar_float"].startswith("7712484.123456789")
    assert exact["nps_decimal"] == "42.123456789012"


def test_cmd_review_html_with_duckdb_and_sqlite_passes_masked_previews(tmp_path):
    duck_path = tmp_path / "metrics.duckdb"
    dcon = duckdb.connect(str(duck_path))
    dcon.execute(
        "CREATE TABLE rev (region VARCHAR, customer_email VARCHAR, acct_num VARCHAR, total DOUBLE)"
    )
    dcon.execute(
        "INSERT INTO rev VALUES ('West', 'alice@example.com', '123456789012', 7712484.1234567890123)"
    )
    dcon.close()

    candidates = tmp_path / "candidates.csv"
    with candidates.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql", "table", "gate_status"])
        writer.writerow([
            "q_ok",
            "Revenue and masked PII",
            "SELECT region, customer_email, acct_num, total FROM rev",
            "rev",
            "ok",
        ])
        writer.writerow([
            "q_bad",
            "Broken query should not crash HTML generation",
            "SELECT missing_col FROM nonexistent_table",
            "rev",
            "EXEC_FAIL",
        ])

    out_dir = tmp_path / "review_duck"
    args = argparse.Namespace(
        candidates=str(candidates),
        sheet=None,
        out=str(out_dir),
        html=True,
        db=str(duck_path),
        domain=None,
        spec=None,
        timeout=60.0,
        agreement=False,
        import_decisions=None,
        harvest=False,
        draft=False,
    )
    rc = _cmd_review(args)
    assert rc == 0

    pack = out_dir / "steward_review.html"
    assert pack.is_file()
    html_text = pack.read_text(encoding="utf-8")
    assert "Sample output (up to 5 rows, PII masked)" in html_text
    assert "West" in html_text
    assert "7,712,484.12" in html_text
    assert "7712484.[REDACTED_ID]" not in html_text
    assert "alice@example.com" not in html_text
    assert "[REDACTED_EMAIL]" in html_text
    assert "123456789012" not in html_text
    assert "[REDACTED_ID]" in html_text

    # Verify --sheet + --html + --db also renders masked previews on SQLite.
    sqlite_path = tmp_path / "metrics.db"
    scon = sqlite3.connect(sqlite_path)
    scon.execute("CREATE TABLE rev (region TEXT, nps REAL)")
    scon.execute("INSERT INTO rev VALUES ('EMEA', 42.123456789012)")
    scon.commit()
    scon.close()

    sheet_path = tmp_path / "review_sqlite" / "review.csv"
    sheet_path.parent.mkdir(parents=True)
    with sheet_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql", "table", "keep", "reason", "source"])
        writer.writerow([
            "s1",
            "What is NPS?",
            "SELECT region, nps FROM rev",
            "rev",
            "",
            "",
            "mined",
        ])

    args_sheet = argparse.Namespace(
        candidates=None,
        sheet=str(sheet_path),
        out=None,
        html=True,
        db=str(sqlite_path),
        domain=None,
        spec=None,
        timeout=60.0,
        agreement=False,
        import_decisions=None,
        harvest=False,
        draft=False,
    )
    assert _cmd_review(args_sheet) == 0
    sqlite_html = (sheet_path.parent / "steward_review.html").read_text(encoding="utf-8")
    assert "EMEA" in sqlite_html
    assert "42.12" in sqlite_html
    assert "42.[REDACTED_ID]" not in sqlite_html


# ---------------------------------------------------------------------------
# 2. summarize_sql_contract: CTE traversal and NPS / ratio formulas
# ---------------------------------------------------------------------------


def test_summarize_sql_contract_extracts_cte_clauses_and_nps_ratio_formula():
    sql = """
    WITH eligible_responses AS (
        SELECT
            region,
            score,
            CASE WHEN score >= 9 THEN 1 ELSE 0 END AS is_promoter,
            CASE WHEN score <= 6 THEN 1 ELSE 0 END AS is_detractor
        FROM cx.survey_responses
        WHERE responded_at >= '2026-01-01'
          AND channel != 'bot'
          AND score IS NOT NULL
    ),
    regional_nps AS (
        SELECT
            region,
            100.0 * (SUM(CASE WHEN score >= 9 THEN 1 ELSE 0 END)
                     - SUM(CASE WHEN score <= 6 THEN 1 ELSE 0 END)) / COUNT(*) AS nps_score
        FROM eligible_responses
        GROUP BY region
    )
    SELECT region, nps_score
    FROM regional_nps
    ORDER BY nps_score DESC
    """
    contract = summarize_sql_contract(sql, question="What is NPS by region?")

    assert "cx.survey_responses" in contract.sources
    assert "eligible_responses" not in contract.sources
    assert "regional_nps" not in contract.sources

    assert any("responded_at" in inc and "2026-01-01" in inc for inc in contract.inclusions)
    assert any("channel" in exc and "bot" in exc for exc in contract.exclusions)
    assert any("score" in exc and "missing" in exc for exc in contract.exclusions)
    assert all("IS NOT NULL" not in exc for exc in contract.exclusions)

    assert contract.grain == ("region",)
    assert contract.grain != ("row-level records",)

    assert len(contract.metrics) == 1
    metric_desc = contract.metrics[0]
    assert "Ratio of" in metric_desc
    assert "nps_score" in metric_desc
    assert "percentage" in metric_desc
    assert "Count of rows" not in metric_desc


# ---------------------------------------------------------------------------
# 3. Steward HTML UX: partial-export warning, wrong_definition note,
#    localStorage autosave, domain filter UI & --domain, WCAG contrast
# ---------------------------------------------------------------------------


def test_steward_html_ux_warnings_validation_autosave_domain_and_contrast(tmp_path):
    candidates = [
        {
            "id": "c1",
            "question": "Total billed revenue?",
            "gold_sql": "SELECT SUM(amount) FROM finance.invoices",
            "table": "finance.invoices",
            "domain": "finance",
            "source": "mined",
        },
        {
            "id": "c2",
            "question": "Open pipeline deals?",
            "gold_sql": "SELECT COUNT(*) FROM sales.deals",
            "table": "sales.deals",
            "domain": "sales",
            "source": "mined",
        },
    ]

    # Full pack without --domain includes both candidates + client-side domain filter UI
    full_pack = render_steward_review_html(candidates, tmp_path / "full.html")
    html_text = full_pack.read_text(encoding="utf-8")

    assert f'content="{STEWARD_HTML_CSP}"' in html_text
    assert 'id="partial-export-warning"' in html_text
    assert 'id="confirm-partial-export"' in html_text
    assert "Partial exports leave undecided rows blank" in html_text

    assert "Business note is required when Wrong definition is selected." in html_text
    assert "dec === 'wrong_definition' && !noteVal" in html_text
    assert "missing-note" in html_text

    assert "localStorage" in html_text
    assert "try {" in html_text and "} catch (e)" in html_text
    assert 'id="clear-draft"' in html_text
    assert 'data-pack-id="contextlift_steward_pack_' in html_text

    assert 'id="domain-filter-select"' in html_text
    assert '<option value="finance">finance (1)</option>' in html_text
    assert '<option value="sales">sales (1)</option>' in html_text
    assert 'data-domains="finance"' in html_text

    # Compute WCAG contrast ratios for amber pending/pill colors in both steward HTML and bundle.py
    css = html_text.split("<style>", 1)[1].split("</style>", 1)[0]
    m_bg = re.search(r"--pending-bg:\s*(#[0-9a-fA-F]{3,6})", css)
    m_ink = re.search(r"--pending-ink:\s*(#[0-9a-fA-F]{3,6})", css)
    assert m_bg and m_ink
    steward_ratio = _wcag_contrast_ratio(m_ink.group(1), m_bg.group(1))
    assert steward_ratio >= 4.5, f"steward amber contrast too low: {steward_ratio:.2f}:1"

    bundle_src = (pathlib.Path(__file__).resolve().parents[1] / "src" / "context_lift" / "bundle.py").read_text()
    m_pill = re.search(r"\.pill\.unstable\{background:(#[0-9a-fA-F]{3,6});color:(#[0-9a-fA-F]{3,6})\}", bundle_src)
    assert m_pill
    bundle_pill_ratio = _wcag_contrast_ratio(m_pill.group(2), m_pill.group(1))
    assert bundle_pill_ratio >= 4.5, f"bundle .pill.unstable contrast too low: {bundle_pill_ratio:.2f}:1"

    # Pre-filtering via --domain scopes candidates via _cmd_review and sets header badge
    sheet = tmp_path / "sheet.csv"
    with sheet.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "question", "gold_sql", "table", "domain", "source"])
        writer.writeheader()
        writer.writerows(candidates)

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
    scoped_html = (tmp_path / "steward_review.html").read_text(encoding="utf-8")
    assert "Domain: finance" in scoped_html
    assert "Total billed revenue?" in scoped_html
    assert "Open pipeline deals?" not in scoped_html

    # Pre-filtering via --domain + --spec without a `domain` column uses spec domain tables
    spec_root = tmp_path / "spec_dom"
    (spec_root / "domains" / "finance" / "schema").mkdir(parents=True)
    (spec_root / "domains" / "finance" / "schema" / "finance.invoices.yaml").write_text(
        "description: Invoices\n", encoding="utf-8"
    )
    no_dom_sheet = tmp_path / "no_dom_sheet.csv"
    with no_dom_sheet.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "question", "gold_sql", "table", "source"])
        writer.writeheader()
        writer.writerows([
            {
                "id": "d1",
                "question": "Invoice sum?",
                "gold_sql": "SELECT SUM(amount) FROM finance.invoices",
                "table": "finance.invoices",
                "source": "mined",
            },
            {
                "id": "d2",
                "question": "Lead count?",
                "gold_sql": "SELECT COUNT(*) FROM crm.leads",
                "table": "crm.leads",
                "source": "mined",
            },
        ])
    args_spec = argparse.Namespace(
        candidates=None,
        sheet=str(no_dom_sheet),
        out=None,
        html=True,
        db=None,
        domain="finance",
        spec=str(spec_root),
        timeout=60.0,
        agreement=False,
        import_decisions=None,
        harvest=False,
        draft=False,
    )
    assert _cmd_review(args_spec) == 0
    spec_html = (tmp_path / "steward_review.html").read_text(encoding="utf-8")
    assert "Domain: finance" in spec_html
    assert "Invoice sum?" in spec_html
    assert "Lead count?" not in spec_html


# ---------------------------------------------------------------------------
# 4. bundle.py: 0% baseline safety must NOT render green SAFE badge
# ---------------------------------------------------------------------------


def test_bundle_zero_baseline_does_not_render_green_safe_and_keeps_zero_js_csp():
    questions = [
        {
            "id": f"q{i}",
            "question": f"Question {i}?",
            "gold_sql": "SELECT 1",
            "base_sql": ["SELECT 0"],
            "ctx_sql": ["SELECT 0"],
            "base": [False],
            "ctx": [False],
            "status": "wrong",
            "bucket": "WRONG_VALUES",
            "bucket_meaning": "wrong values",
            "evidence": "",
            "suspect_rules": [],
            "credited_rules": [],
            "scorer_saw": None,
        }
        for i in range(9)
    ]
    verdict = {
        "contextlift_version": "0.2.0",
        "workspace": {"name": "ws", "db": {"sha256": "abc123456789", "kind": "sqlite", "path": "t.db"}},
        "generated_at": "2026-12-03T00:00:00Z",
        "identity": "same questions, same model, same database",
        "n_holdout": 0,
        "answer_key": None,
        "rule_lines": [],
        "retrieval": None,
        "p_text": {"defended": "1", "pooled": "1", "clustered": None, "luck_pct": 100, "luck_text": "about 100"},
        "baseline": {"arm_id": "base0", "label": "0d control", "score_runs": ["r1"], "on_holdout": False, "model": "echo", "cost_usd": None},
        "candidate": {"arm_id": "cand1", "label": "1 rules", "score_runs": ["r2"], "on_holdout": False, "model": "echo", "cost_usd": None},
        "verdict": {"word": "UNDERPOWERED", "p_defended": 1.0, "ungated": ""},
        "ablation": {
            "without_context": {"k": 0, "n": 9, "point": 0.0, "low": 0.0, "high": 0.30},
            "with_context": {"k": 0, "n": 9, "point": 0.0, "low": 0.0, "high": 0.30},
            "lift": 0.0,
            "mcnemar": {"b": 0, "c": 0, "p_value": 1.0},
            "clustered": None,
            "n_paired": 9,
            "n_questions": 9,
            "n_reps": 1,
        },
        "lift_interval_text": "[-34.0 pts, +34.0 pts]",
        "verdict_sentences": [],
        "questions": questions,
        "rules": [],
        "attribution": None,
        "gate": {"run_id": "g1", "n": 9, "flagged": 0},
        "leak": {"status": "clean", "run_id": "l1"},
        "holdout_looks": 0,
        "warnings": [],
        "strict_tolerate": None,
        "cost_per_correct": {"text": "N/A", "reason": "no spend"},
        "forensics": {"baseline": {"runs": 1}, "candidate": {"runs": 1}, "rule_diff": ""},
        "holdout_readings": [],
        "failure_shapes": {"buckets": [], "n_failed": {"without": 9, "with": 9}},
        "rounds": [],
        "routing": [],
        "funnel": {},
        "spend": {"text": "$0.0000", "runs_with_spend": 0, "model_usd": 0.0, "warehouse_usd": 0.0},
    }

    html_text = bundle.render(verdict)
    assert '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\';">' in html_text
    assert "<script" not in html_text.lower()
    assert "<div class='v green'>SAFE</div>" not in html_text
    assert "<div class='card v-green'><div class='k'>Safety</div>" not in html_text
    assert "<div class='v amber'>ZERO BASELINE</div>" in html_text
    assert "0 of 9 questions were answered right without context" in html_text

    # 0/9 -> 3/9 (fixed=3, broke=0, baseline still 0%) also must NOT show green SAFE
    verdict_fixed = json.loads(json.dumps(verdict))
    for idx in range(3):
        verdict_fixed["questions"][idx]["status"] = "fixed"
        verdict_fixed["questions"][idx]["ctx"] = [True]
    verdict_fixed["ablation"]["with_context"] = {"k": 3, "n": 9, "point": 1 / 3, "low": 0.12, "high": 0.65}
    verdict_fixed["ablation"]["lift"] = 1 / 3
    verdict_fixed["ablation"]["mcnemar"] = {"b": 0, "c": 3, "p_value": 0.25}
    html_fixed = bundle.render(verdict_fixed)
    assert "<div class='v green'>SAFE</div>" not in html_fixed
    assert "<div class='v amber'>ZERO BASELINE</div>" in html_fixed

    # Non-zero baseline with broke=0 still renders green SAFE cleanly
    verdict_ok = json.loads(json.dumps(verdict_fixed))
    verdict_ok["questions"][4]["status"] = "right"
    verdict_ok["questions"][4]["base"] = [True]
    verdict_ok["questions"][4]["ctx"] = [True]
    verdict_ok["ablation"]["without_context"] = {"k": 1, "n": 9, "point": 1 / 9, "low": 0.02, "high": 0.44}
    verdict_ok["ablation"]["with_context"] = {"k": 4, "n": 9, "point": 4 / 9, "low": 0.19, "high": 0.73}
    html_ok = bundle.render(verdict_ok)
    assert "<div class='v green'>SAFE</div>" in html_ok


# ---------------------------------------------------------------------------
# 5. R2-01: CSV formula injection escaping across gold_sql & steward fields
# ---------------------------------------------------------------------------


def test_r2_01_csv_formula_escaping_on_gold_sql_and_steward_fields_roundtrips_cleanly(tmp_path):
    evil_sql = '=cmd|"/C calc"!A0'
    plus_sql = "+1+1"
    dash_comment_sql = "-- comment\nSELECT 1"
    evil_note = "=HYPERLINK(\"http://evil\", \"click\")"
    evil_reviewer = "+Dana@corp"

    candidates = tmp_path / "candidates.csv"
    with candidates.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql", "table", "gate_status"])
        writer.writerow(["c1", "Formula SQL 1?", evil_sql, "t", "ok"])
        writer.writerow(["c2", "Formula SQL 2?", plus_sql, "t", "ok"])
        writer.writerow(["c3", "Comment SQL?", dash_comment_sql, "t", "ok"])

    review_dir = tmp_path / "review"
    prepare(candidates, review_dir)
    sheet = review_dir / "review.csv"

    # review.csv on disk must escape formula-triggering gold_sql cells
    with sheet.open(newline="", encoding="utf-8") as handle:
        raw_rows = {r["id"]: r for r in csv.DictReader(handle)}
    assert raw_rows["c1"]["gold_sql"] == "'" + evil_sql
    assert raw_rows["c2"]["gold_sql"] == "'" + plus_sql
    assert raw_rows["c3"]["gold_sql"] == "'" + dash_comment_sql

    # draft() preserves escaping on disk while prompting raw SQL
    seen_prompts: list[str] = []

    def _fake_draft(prompt: str) -> str:
        seen_prompts.append(prompt)
        return json.dumps([
            {"id": "c1", "keep": "yes", "reason": "matches"},
            {"id": "c2", "keep": "yes", "reason": "matches"},
            {"id": "c3", "keep": "yes", "reason": "matches"},
        ])

    draft(sheet, _fake_draft, model="gemini-2.5-pro")
    assert evil_sql in seen_prompts[0]
    assert ("'" + evil_sql) not in seen_prompts[0]

    with sheet.open(newline="", encoding="utf-8") as handle:
        draft_raw = {r["id"]: r for r in csv.DictReader(handle)}
    assert draft_raw["c1"]["gold_sql"] == "'" + evil_sql

    # import_steward_decisions escapes gold_sql, comment, and human_verified_by
    decisions = tmp_path / "decisions.json"
    decisions.write_text(json.dumps({
        "schema_version": "1",
        "human_verified_by": evil_reviewer,
        "decisions": [
            {"id": "c1", "decision": "approve", "business_note": "", "sql_sha256": compute_sql_sha256(evil_sql)},
            {"id": "c2", "decision": "wrong_definition", "business_note": evil_note, "sql_sha256": compute_sql_sha256(plus_sql)},
            {"id": "c3", "decision": "approve", "business_note": "", "sql_sha256": compute_sql_sha256(dash_comment_sql)},
        ],
    }), encoding="utf-8")
    import_steward_decisions(sheet, decisions)

    with sheet.open(newline="", encoding="utf-8") as handle:
        imported_raw = {r["id"]: r for r in csv.DictReader(handle)}
    assert imported_raw["c1"]["gold_sql"] == "'" + evil_sql
    assert imported_raw["c2"]["gold_sql"] == "'" + plus_sql
    assert imported_raw["c2"]["comment"] == "'" + evil_note
    assert imported_raw["c1"][HUMAN_VERIFIED_COLUMN] == "'" + evil_reviewer

    # HTML renderer and harvest unescape cleanly without stray leading apostrophe
    pack = render_steward_review_html(sheet, tmp_path / "pack.html")
    pack_html = pack.read_text(encoding="utf-8")
    assert "+Dana@corp" in pack_html
    assert "&#x27;+Dana@corp" not in pack_html

    seen_harvest_prompts: list[str] = []

    def _fake_harvest(prompt: str) -> str:
        seen_harvest_prompts.append(prompt)
        return "- Use clean metric definition."

    harvested = harvest(sheet, _fake_harvest)
    assert harvested["comments"] == 1
    assert evil_note in seen_harvest_prompts[0]
    assert ("'" + evil_note) not in seen_harvest_prompts[0]

    # finish() unescapes gold_sql cleanly into golds.csv and does not report false edited_sql
    golds_path = tmp_path / "golds.csv"
    res = finish(sheet, golds_path)
    assert res["edited_sql"] == []
    with golds_path.open(newline="", encoding="utf-8") as handle:
        gold_rows = {r["id"]: r for r in csv.DictReader(handle)}
    assert gold_rows["c1"]["gold_sql"] == evil_sql
    assert gold_rows["c3"]["gold_sql"] == dash_comment_sql


# ---------------------------------------------------------------------------
# 6. NEW-07: export.py reads dbt-style `columns:` YAML lists cleanly
# ---------------------------------------------------------------------------


def test_export_reads_dbt_style_columns_yaml_lists(tmp_path):
    spec_root = tmp_path / "spec"
    (spec_root / "schema").mkdir(parents=True)
    (spec_root / "authored").mkdir(parents=True)

    schema_yaml = {
        "description": "Orders fact table.",
        "tags": ["finance"],
        "columns": [
            {
                "name": "order_id",
                "description": "Primary order key.",
                "data_type": "INT64",
                "tags": ["pk"],
            },
            {
                "name": "net_amount",
                "description": "Order net revenue in USD.",
                "data_type": "NUMERIC",
                "synonyms": ["net_rev", "net_sales"],
            },
        ],
    }
    (spec_root / "schema" / "analytics.orders.yaml").write_text(
        yaml.safe_dump(schema_yaml), encoding="utf-8"
    )

    authored_yaml = {
        "columns": [
            {
                "name": "net_amount",
                "description": "Order net revenue excluding cancelled orders.",
            }
        ]
    }
    (spec_root / "authored" / "analytics.orders.yaml").write_text(
        yaml.safe_dump(authored_yaml), encoding="utf-8"
    )

    spec = read_spec(spec_root)
    orders_schema = spec.schemas["analytics.orders"]
    assert orders_schema.columns["order_id"]["description"] == "Primary order key."
    assert orders_schema.columns["order_id"]["data_type"] == "INT64"
    assert orders_schema.columns["order_id"]["tags"] == ["pk"]
    assert orders_schema.columns["net_amount"]["synonyms"] == ["net_rev", "net_sales"]

    control, treatment = build_arms(spec)
    assert control.field_descriptions["analytics.orders"]["net_amount"] == "Order net revenue in USD."
    assert (
        treatment.field_descriptions["analytics.orders"]["net_amount"]
        == "Order net revenue excluding cancelled orders."
    )
    assert treatment.field_synonyms["analytics.orders"]["net_amount"] == ["net_rev", "net_sales"]
