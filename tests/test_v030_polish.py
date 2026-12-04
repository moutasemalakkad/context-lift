# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Regression tests for v0.3.0 Phase 3 verdict bundle, Steward HTML, AST
attribution, and PR summary polish."""
from __future__ import annotations

import csv
import json
import pathlib
import re
import sqlite3

from context_lift.ablate import ablate
from context_lift.attest import build_attestation, write_attestation
from context_lift.attribute import attribute, parse_rules
from context_lift.bundle import collect, render
from context_lift.cli import main
from context_lift.harness import EvalReport, QuestionResult
from context_lift.metrics import proportion
from context_lift.pr_summary import (
    build_pr_summary,
    format_pr_summary,
    load_pr_summary_inputs,
)
from context_lift.steward_review import (
    mask_preview_rows,
    render_steward_review_html,
    summarize_sql_contract,
)


def _eval_report(outcomes: list[tuple[str, bool]]) -> EvalReport:
    results = [
        QuestionResult(
            id=qid,
            question=f"question {qid}",
            verdict="MATCH" if ok else "MISMATCH",
            execution_correct=ok,
            adjusted_correct=ok,
            judged=False,
            judge_verdict="",
            detail="",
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


def _write_csv(path: pathlib.Path, header: list[str], rows: list[tuple]) -> str:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return str(path)


def _band(page: str, n: int) -> str:
    names = {
        1: "band 1: executive summary",
        2: "band 2: steward view",
        3: "band 3: engineer forensics",
    }
    return page.split(f"<!-- {names[n]} -->", 1)[1].split(f"<!-- /band {n} -->", 1)[0]


def test_bundle_pluralization_scoped_band2_holdout_breakdown_and_attestation_badge(
    tmp_path: pathlib.Path,
    capsys,
):
    db_path = tmp_path / "shop.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amount REAL)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [(1, "Complete", 100.0), (2, "Void", 40.0)],
    )
    con.commit()
    con.close()

    rules_file = tmp_path / "00-finance.md"
    rules_file.write_text('- "Completed Revenue" -> orders.status\n', encoding="utf-8")
    base_csv = _write_csv(
        tmp_path / "base.csv",
        ["id", "question", "gold_sql", "pred_sql"],
        [
            (f"q{i}", f"Revenue plus {i}", f"SELECT SUM(amount) + {i} FROM orders WHERE status = 'Complete'",
             "SELECT SUM(amount) FROM orders")
            for i in range(1, 8)
        ],
    )
    cand_csv = _write_csv(
        tmp_path / "cand.csv",
        ["id", "question", "gold_sql", "pred_sql"],
        [
            (f"q{i}", f"Revenue plus {i}", f"SELECT SUM(amount) + {i} FROM orders WHERE status = 'Complete'",
             f"SELECT SUM(amount) + {i} FROM orders WHERE orders.status = 'Complete'")
            for i in range(1, 8)
        ],
    )

    ws = tmp_path / "ws"
    W = ["--workspace", str(ws)]
    assert main(W + ["import", "--predictions", base_csv]) == 0
    assert main(W + ["score", "--db", str(db_path), "--timeout", "60", "--predictions", base_csv]) == 0
    assert main(W + ["import", "--predictions", cand_csv, "--context", str(rules_file)]) == 0
    assert main(W + ["score", "--db", str(db_path), "--timeout", "60", "--predictions", cand_csv]) == 0
    capsys.readouterr()

    # Write a real signed attestation.json into the workspace
    att_file = ws / "attestation.json"
    att_doc = build_attestation(
        verdict="REAL GAIN",
        safety="SAFE",
        control_arm_id="ctrl",
        treatment_arm_id="treat",
        holdout_n=12,
        working_n=7,
        lift_points=85.7,
        spec_path=rules_file,
        policy={"min_lift": 10.0, "max_regressions": 0},
        sign_key="test-secret-key",
    )
    write_attestation(att_doc, att_file)

    # Fail closed when signing key is omitted for a signed attestation.
    verdict_no_key = collect(ws)
    assert verdict_no_key["attestation"]["present"] is True
    assert verdict_no_key["attestation"]["ok"] is False

    verdict = collect(ws, sign_key="test-secret-key")
    assert verdict["attestation"]["present"] is True
    assert verdict["attestation"]["ok"] is True
    assert verdict["attestation"]["signed"] is True

    # Force luck_text == "1" to verify singular grammar ("1 time in 100", never "1 times in 100")
    verdict["p_text"]["luck_text"] = "1"
    verdict["p_text"]["luck_pct"] = 1
    verdict["n_holdout"] = 12
    verdict["holdout_looks"] = 1
    verdict["holdout_readings"] = [{
        "run_id": "20261203-010203-ablate",
        "command": "ablate",
        "word": "NOT PROVEN",
        "p_text": "0.289",
        "without_text": "41.7%",
        "with_text": "58.3%",
        "lift_text": "+16.7 pts",
        "lift_interval_text": "[-10.2, +43.5]",
        "fixed": 4,
        "broke": 2,
        "n_questions": 12,
        "n_reps": 1,
        "n_needed": 36,
        "broke_ids": ["q03", "q09"],
        "broke_shapes": {"extra-column mismatch": 1, "value mismatch": 1},
        "sentences": [],
    }]
    verdict["ablation"]["pareto"] = {
        "latency_delta_ms": -120.0,
        "turns_delta": -0.5,
        "cost_delta_usd": -0.0042,
    }

    page = render(verdict)
    assert "1 time in 100" in page
    assert "1 times in 100" not in page

    band1 = _band(page, 1)
    assert "Reserved regressions (2)" in band1
    assert "1 extra-column mismatch, 1 value mismatch" in band1
    assert "q03, q09" in band1
    assert "answers remain sealed" in band1
    assert "36 reserved questions" in band1
    assert "Attestation" in band1
    assert "CERTIFIED" in band1
    assert "signed" in band1
    assert "latency -120 ms" in band1
    assert "McNemar" not in band1
    assert not re.search(r"\barms?\b", re.sub(r"<[^>]+>", " ", band1), re.I)

    band2 = _band(page, 2)
    assert "Working set (7 questions): what the context fixed and broke" in band2
    assert "Reserved regressions (2)" in band2


def test_steward_non_inverted_exclusions_date_join_basis_and_currency_decimals(
    tmp_path: pathlib.Path,
):
    sql = """
    SELECT
        cal.fiscal_qtr,
        SUM(inv.inv_amt_local * fx.usd_rate) AS net_rev_usd,
        COUNT(DISTINCT inv.inv_id) AS invoice_count
    FROM erp_ar_inv inv
    JOIN fx_rates_daily fx
        ON fx.ccy = inv.ccy
        AND fx.rate_dt = inv.posting_dt
    JOIN dim_calendar cal
        ON cal.cal_dt = inv.inv_dt
    WHERE inv.is_void = 0
      AND inv.deleted_at IS NULL
      AND inv.is_internal = 0
    GROUP BY cal.fiscal_qtr
    """
    contract = summarize_sql_contract(sql, question="Net revenue in USD by fiscal quarter?")

    # Exclusions must read naturally without inverted `(is_void is 0)` / `(deleted_at is empty)` phrasing
    exc_blob = " | ".join(contract.exclusions)
    assert "excludes void rows (keeps only rows where is_void = 0)" in exc_blob
    assert "excludes deleted rows (keeps only rows with no deleted_at)" in exc_blob
    assert "excludes internal rows (keeps only rows where is_internal = 0)" in exc_blob
    assert "(is_void is 0)" not in exc_blob
    assert "(deleted_at is empty)" not in exc_blob

    # Explicit FX and fiscal date-join basis must surface in Join & As-Of Rules (never ccy)
    jr_blob = " | ".join(contract.join_rules)
    assert "FX date matched on posting_dt (via rate_dt)" in jr_blob
    assert "fiscal / calendar date matched on inv_dt (via cal_dt)" in jr_blob
    assert "ccy" not in jr_blob

    # Currency preview columns format consistently to 2 decimals; counts stay clean integers
    masked = mask_preview_rows([
        {
            "fiscal_qtr": "FY26-Q1",
            "net_rev_usd": 849417.3,
            "gross_amt_usd": 5509104.0,
            "open_ap_usd": 0.0,
            "arr_usd": 1200000,
            "invoice_count": 491,
        }
    ])
    r0 = masked[0]
    assert r0["net_rev_usd"] == "849,417.30"
    assert r0["gross_amt_usd"] == "5,509,104.00"
    assert r0["open_ap_usd"] == "0.00"
    assert r0["arr_usd"] == "1,200,000.00"
    assert r0["invoice_count"] == "491"

    out = render_steward_review_html(
        [{"id": "q1", "question": "Net revenue in USD by fiscal quarter?", "gold_sql": sql}],
        tmp_path / "steward.html",
        previews={"q1": [{"fiscal_qtr": "FY26-Q1", "net_rev_usd": 849417.3, "invoice_count": 491}]},
    )
    html_text = out.read_text(encoding="utf-8")
    assert "FX date matched on posting_dt (via rate_dt)" in html_text
    assert "849,417.30" in html_text
    assert "491" in html_text


def test_weighted_ast_blame_prefers_metric_rule_over_ubiquitous_filter_columns():
    context = """\
<!-- 00-finance.md -->
- "Soft Delete Filter" -> Exclude rows where erp_ar_inv.deleted_at IS NOT NULL and erp_ar_inv.company_code = '00999'
- "FX Multiplier" -> Multiply local amounts by fx_rates.fx_mult
- "Recognized Net Revenue" -> SUM(erp_ar_inv.net_amt_local * fx_rates.fx_mult) WHERE erp_ar_inv.rev_status = 'RECOGNIZED' AND erp_ar_inv.deleted_at IS NULL
"""
    rules = parse_rules(context)
    ab = ablate(_eval_report([("q1", True)]), _eval_report([("q1", False)]))
    report = attribute(
        ab,
        sql_without={
            "q1": "SELECT SUM(i.net_amt_local) FROM erp_ar_inv i",
        },
        sql_with={
            "q1": (
                "SELECT SUM(i.net_amt_local * fx.fx_mult) "
                "FROM erp_ar_inv i JOIN fx_rates fx ON i.ccy = fx.ccy "
                "WHERE i.rev_status = 'RECOGNIZED' AND i.deleted_at IS NULL "
                "AND i.company_code != '00999'"
            ),
        },
        rules=rules,
    )
    blamed = [imp.rule.phrase for imp in report.impacts if imp.broke]
    assert blamed == ["recognized net revenue"]


def test_pr_summary_mixed_action_warning_categories_clean_arrows_and_pareto(
    tmp_path: pathlib.Path,
):
    lint_json = tmp_path / "lint.json"
    lint_json.write_text(
        json.dumps({
            "passed": True,
            "findings": [
                {
                    "check": "cross-domain divergence",
                    "severity": "WARN",
                    "where": "Active ARR (org vs finance)",
                    "detail": "org='status = active' vs finance='status = active and mrr > 0'",
                },
                {
                    "check": "cross-domain divergence",
                    "severity": "WARN",
                    "where": "Net Revenue (org vs finance)",
                    "detail": "org='gross' vs finance='net'",
                },
                {
                    "check": "untiered rule file",
                    "severity": "WARN",
                    "where": "rules/misc.md",
                    "detail": "missing tier metadata",
                },
            ],
        }),
        encoding="utf-8",
    )
    report_json = tmp_path / "ablate.json"
    report_json.write_text(
        json.dumps({
            "ruling": "REAL GAIN",
            "without_rate": 0.40,
            "with_rate": 0.75,
            "lift": 0.35,
            "n_questions": 20,
            "fixed_ids": ["q1", "q2", "q3", "q4", "q5", "q6", "q7", "q8"],
            "broke_ids": ["q9"],
            "pareto": {
                "latency_delta_ms": -85.0,
                "turns_delta": -0.4,
                "cost_delta_usd": -0.0025,
            },
        }),
        encoding="utf-8",
    )
    attr_json = tmp_path / "attr.json"
    attr_json.write_text(
        json.dumps({
            "impacts": [
                {
                    "file": "00-finance.md:4",
                    "rule": {
                        "id": "R001",
                        "line_no": 4,
                        "source_file": "00-finance.md",
                        "source_line": 4,
                        "text": '- "Active ARR" -> subscriptions.mrr_usd',
                        "identifiers": ["subscriptions.mrr_usd"],
                    },
                    "fixed": [["q1", 1], ["q2", 1], ["q3", 1]],
                    "broke": [["q9", 1]],
                    "introduced": ["SUBSCRIPTIONS.MRR_USD"],
                    "signals": ["introduced_identifier"],
                },
                {
                    "file": "00-finance.md:8",
                    "rule": {
                        "id": "R002",
                        "line_no": 8,
                        "source_file": "00-finance.md",
                        "source_line": 8,
                        "text": '- "Bad Filter" -> orders.status != \'VOID\'',
                        "identifiers": ["orders.status"],
                    },
                    "fixed": [],
                    "broke": [["q9", 1]],
                    "introduced": ["ORDERS.STATUS"],
                    "signals": ["introduced_identifier"],
                },
            ]
        }),
        encoding="utf-8",
    )

    summary = load_pr_summary_inputs(
        report_path=report_json,
        lint_path=lint_json,
        attribution_path=attr_json,
    )
    md = format_pr_summary(summary, fmt="markdown")

    # Mixed action distinguishes fixed+broke from pure regression
    assert "| mixed (fixed 3, broke 1) |" in md
    assert "| regressed |" in md

    # Lint warning categories summarized on Context lint line
    assert "3 warning(s): 2 cross-domain divergence, 1 untiered rule file" in md

    # Clean arrow rendering (no raw `-&gt;` in rule column)
    assert "-&gt;" not in md
    assert '"Active ARR" \u2192 subscriptions.mrr_usd' in md

    # Pareto deltas surfaced
    assert "latency delta: -85 ms" in md
    assert "turns delta: -0.40" in md
    assert "cost delta: -0.0025 USD" in md


def test_v030_marketplace_discovery_docs_links_and_writing_style(tmp_path):
    import importlib.util
    import yaml

    repo = pathlib.Path(__file__).resolve().parent.parent

    # Verify YAML/JSON discovery files parse cleanly
    for yml_rel in (".pre-commit-hooks.yaml", "action.yml", ".github/workflows/pages.yml"):
        parsed = yaml.safe_load((repo / yml_rel).read_text(encoding="utf-8"))
        assert parsed, f"{yml_rel} is empty"
    server = json.loads((repo / "server.json").read_text(encoding="utf-8"))
    assert server["name"] == "io.github.moutasemalakkad/contextlift"
    assert "tools" not in server
    assert len(server["description"]) <= 100
    assert "cryptographic" not in server["description"].lower()

    # Verify all relative Markdown links, <a href>, <img src>, and <source srcset> in README.md exist
    readme = (repo / "README.md").read_text(encoding="utf-8")
    assert "<!-- mcp-name: io.github.moutasemalakkad/contextlift -->" in readme
    rel_links = re.findall(r"\]\((?!https?://|#|mailto:)([^)#]+)", readme)
    rel_hrefs = re.findall(r'href="(?!https?://|#|mailto:)([^"#]+)"', readme)
    rel_imgs = re.findall(r'(?:src|srcset)="(?!https?://)([^"]+)"', readme)
    for rel in sorted(set(rel_links + rel_hrefs + rel_imgs)):
        target = repo / rel
        assert target.exists(), f"README.md broken relative path: {rel}"

    # Verify all 9 lean user-facing docs exist and every relative link inside them resolves
    new_docs = (
        "docs/quickstart.md",
        "docs/how-it-works.md",
        "docs/guides/ci.md",
        "docs/guides/connect.md",
        "docs/guides/questions.md",
        "docs/guides/extending.md",
        "docs/reference/cli.md",
        "docs/reference/formats.md",
        "docs/security.md",
    )
    for doc_rel in new_docs:
        doc_path = repo / doc_rel
        assert doc_path.is_file(), f"missing user doc: {doc_rel}"
        doc_txt = doc_path.read_text(encoding="utf-8")
        for target_rel in re.findall(r"\]\((?!https?://|#|mailto:)([^)#]+)", doc_txt):
            resolved = (doc_path.parent / target_rel).resolve()
            assert resolved.exists(), f"{doc_rel} broken relative link: {target_rel}"

    # Verify every verb documented in docs/reference/cli.md exists in _build_parser()
    from context_lift.cli import _build_parser
    known_verbs = set(_build_parser(show_all=True)._subparsers._group_actions[0].choices)
    cli_doc = (repo / "docs" / "reference" / "cli.md").read_text(encoding="utf-8")
    doc_verbs = set(re.findall(r"^\|\s*`([a-z][a-z0-9-]*)`\s*\|", cli_doc, re.M))
    assert doc_verbs, "docs/reference/cli.md has no documented verbs in tables"
    unknown_doc_verbs = sorted(doc_verbs - known_verbs)
    assert not unknown_doc_verbs, f"docs/reference/cli.md names nonexistent verbs: {unknown_doc_verbs}"
    missing_doc_verbs = sorted(known_verbs - doc_verbs)
    assert not missing_doc_verbs, f"docs/reference/cli.md omitted CLI verbs: {missing_doc_verbs}"

    # Verify committed showcase files, brand SVGs, and llms.txt exist (and dead files stay gone)
    for rel in (
        "llms.txt",
        "docs/site/verdict.html",
        "docs/site/steward_review.html",
        "docs/assets/wordmark-dark.svg",
        "docs/assets/wordmark-light.svg",
        "docs/assets/verdicts-dark.svg",
        "docs/assets/verdicts-light.svg",
        "docs/assets/pr-summary.png",
        "docs/assets/verdict-bundle.png",
        "docs/assets/steward-review.png",
        "docs/assets/social-card.png",
        "docs/assets/demo.gif",
    ):
        assert (repo / rel).is_file(), f"missing asset: {rel}"

    # Generated HTML/XML site pages are built by CI (`build_site.py --out ...`), not committed
    assert not (repo / "docs" / "site" / "index.html").exists()
    assert not (repo / "llms-full.txt").exists()

    site_spec = importlib.util.spec_from_file_location("build_site", repo / "scripts" / "build_site.py")
    build_site_mod = importlib.util.module_from_spec(site_spec)
    site_spec.loader.exec_module(build_site_mod)
    out_site = tmp_path / "_site"
    assert build_site_mod.main(["--out", str(out_site)]) == 0
    for built_rel in (
        "index.html",
        "robots.txt",
        "sitemap.xml",
        "llms.txt",
        "verdict.html",
        "steward_review.html",
        "quickstart.html",
        "how-it-works.html",
        "guides/ci.html",
        "guides/connect.html",
        "guides/questions.html",
        "guides/extending.html",
        "reference/cli.html",
        "reference/formats.html",
        "security.html",
    ):
        assert (out_site / built_rel).is_file(), f"build_site.py did not emit {built_rel}"

    # Enforce human writing style (zero emojis, zero em-dashes, zero en-dashes) on docs & built index
    for rel in (
        "README.md",
        *new_docs,
        "llms.txt",
        "action.yml",
        ".pre-commit-hooks.yaml",
        "server.json",
        "docs/assets/wordmark-dark.svg",
        "docs/assets/wordmark-light.svg",
        "docs/assets/verdicts-dark.svg",
        "docs/assets/verdicts-light.svg",
    ):
        txt = (repo / rel).read_text(encoding="utf-8")
        assert "\u2014" not in txt, f"em-dash found in {rel}"
        assert "\u2013" not in txt, f"en-dash found in {rel}"
        for ch in txt:
            assert ord(ch) < 0x1F300, f"emoji {ch!r} found in {rel}"
    built_index = (out_site / "index.html").read_text(encoding="utf-8")
    assert "\u2014" not in built_index and "\u2013" not in built_index

    # Poster README visible line count (outside collapsed <details>) stays crisp (<= 130 lines)
    visible_readme = re.sub(r"<details>.*?</details>", "", readme, flags=re.S)
    assert len(visible_readme.splitlines()) <= 130, (
        f"README visible line count drifted to {len(visible_readme.splitlines())} (> 130)"
    )


def test_http_runner_ssrf_blocks_metadata_link_local_and_private_ips_while_allowing_loopback():
    import pytest
    from context_lift.runners.openai_compat import OpenAICompatRunner, _validate_base_url

    # Blocked by default: AWS/GCP/Azure metadata, IPv6 link-local, 0.0.0.0, RFC1918 private hosts
    blocked_urls = [
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1",
        "http://[fe80::1]/v1",
        "http://0.0.0.0:8000/v1",
        "http://10.0.0.12:8080/v1",
        "http://192.168.1.50:11434/v1",
        "http://[::ffff:169.254.169.254]/v1",
    ]
    for bad in blocked_urls:
        with pytest.raises(ValueError, match="blocked by default|allow-private-endpoint"):
            _validate_base_url(bad)
        with pytest.raises(ValueError):
            OpenAICompatRunner(model="llama3", base_url=bad)
        # Explicitly allowed only when opting in
        assert _validate_base_url(bad, allow_private_endpoint=True) == bad.rstrip("/")
        runner = OpenAICompatRunner(model="llama3", base_url=bad, allow_private_endpoint=True)
        assert runner.base_url == bad.rstrip("/")

    # Local loopback servers (Ollama / vLLM) remain allowed out of the box
    for ok_local in (
        "http://localhost:11434/v1",
        "http://127.0.0.1:8000/v1",
        "http://[::1]:8000/v1",
        "https://api.openai.com/v1",
    ):
        assert _validate_base_url(ok_local) == ok_local


def test_attestation_records_ci_signer_and_run_url_in_hmac_seal(monkeypatch, tmp_path):
    from context_lift.attest import verify_attestation

    monkeypatch.setenv("GITHUB_ACTOR", "ci-bot")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/finance-context")
    monkeypatch.setenv("GITHUB_RUN_ID", "987654321")

    att = build_attestation(
        verdict="REAL GAIN",
        safety="SAFE",
        control_arm_id="ctrl",
        treatment_arm_id="treat",
        holdout_n=15,
        lift_points=20.0,
        sign_key="ci-hmac-secret",
    )
    assert att["seal_metadata"] == {
        "kind": "hmac-sha256-integrity-seal",
        "signer": "ci-bot",
        "ci_run_url": "https://github.com/acme/finance-context/actions/runs/987654321",
    }
    ok, errs = verify_attestation(att, sign_key="ci-hmac-secret", require_signature=True)
    assert ok and errs == []

    # Tampering with signer breaks the HMAC-SHA256 integrity seal
    tampered = json.loads(json.dumps(att))
    tampered["seal_metadata"]["signer"] = "mallory"
    ok_bad, _ = verify_attestation(tampered, sign_key="ci-hmac-secret", require_signature=True)
    assert ok_bad is False


def test_steward_html_initializes_progress_counter_from_prepopulated_human_decisions(tmp_path):
    candidates = [
        {
            "id": "q1",
            "question": "Approved revenue?",
            "gold_sql": "SELECT 1",
            "keep": "yes",
            "reason": "matches",
            "source": "reviewed",
            "human_verified_by": "jane@corp.example",
        },
        {
            "id": "q2",
            "question": "Pending ARR?",
            "gold_sql": "SELECT 2",
            "keep": "",
            "source": "mined",
        },
    ]
    out = render_steward_review_html(candidates, tmp_path / "steward.html")
    html_text = out.read_text(encoding="utf-8")
    assert '<div id="progress-count" class="progress">1 of 2 decided</div>' in html_text
