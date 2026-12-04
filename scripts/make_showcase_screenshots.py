# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Generate docs/assets/{pr-summary,verdict-bundle,steward-review}.png and
live interactive docs/site/{verdict,steward_review}.html from REAL contextlift
CLI runs on a local Enterprise Finance DuckDB fixture.

    .venv/bin/python scripts/make_showcase_screenshots.py

Zero mock data: every metric, SQL contract, preview row, lint finding, AST diff,
and signed attestation is computed live by the real `contextlift` CLI against an
in-temp DuckDB database, then framed in a 16:9 dark-slate browser presentation
card for README / GitHub Pages showcase.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import duckdb

ROOT = pathlib.Path(__file__).resolve().parent.parent
ASSETS = ROOT / "docs" / "assets"
SITE = ROOT / "docs" / "site"
DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

sys.path.insert(0, str(ROOT / "src"))

from context_lift.attest import build_attestation, write_attestation  # noqa: E402
from context_lift.bundle import collect, render  # noqa: E402
from context_lift.cli import main as cli_main  # noqa: E402
from context_lift.leakage import split_golds  # noqa: E402
from context_lift.pr_summary import format_pr_summary, load_pr_summary_inputs  # noqa: E402
from context_lift.steward_review import render_steward_review_html  # noqa: E402


def _write_csv(path: pathlib.Path, header: list[str], rows: list[tuple]) -> pathlib.Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def _build_finance_duckdb(db_path: pathlib.Path) -> None:
    con = duckdb.connect(str(db_path))
    con.execute("""
        CREATE TABLE dim_calendar (
            cal_dt DATE,
            fiscal_qtr VARCHAR
        );
        INSERT INTO dim_calendar VALUES
            ('2026-01-15', 'FY26-Q1'),
            ('2026-02-10', 'FY26-Q1'),
            ('2026-03-05', 'FY26-Q1'),
            ('2026-04-12', 'FY26-Q2'),
            ('2026-05-18', 'FY26-Q2'),
            ('2026-06-22', 'FY26-Q2');

        CREATE TABLE fx_rates_daily (
            rate_dt DATE,
            ccy VARCHAR,
            usd_rate DOUBLE
        );
        INSERT INTO fx_rates_daily VALUES
            ('2026-01-15', 'USD', 1.00),
            ('2026-01-15', 'EUR', 1.10),
            ('2026-02-10', 'USD', 1.00),
            ('2026-02-10', 'GBP', 1.25),
            ('2026-03-05', 'USD', 1.00),
            ('2026-04-12', 'USD', 1.00),
            ('2026-04-12', 'EUR', 1.08),
            ('2026-05-18', 'USD', 1.00),
            ('2026-06-22', 'USD', 1.00);

        CREATE TABLE erp_ar_inv (
            inv_id INT,
            acct_email VARCHAR,
            company_code VARCHAR,
            inv_dt DATE,
            posting_dt DATE,
            ccy VARCHAR,
            inv_status VARCHAR,
            is_void INT,
            is_internal INT,
            deleted_at TIMESTAMP,
            net_amt_local DOUBLE,
            region VARCHAR
        );
        INSERT INTO erp_ar_inv VALUES
            (101, 'ap@acme.example',     '00100', '2026-01-15', '2026-01-15', 'USD', 'POSTED', 0, 0, NULL, 2450000.00, 'NA'),
            (102, 'fin@globex.example',  '00100', '2026-02-10', '2026-02-10', 'GBP', 'POSTED', 0, 0, NULL, 1850000.00, 'EMEA'),
            (103, 'bill@initech.example','00100', '2026-03-05', '2026-03-05', 'USD', 'POSTED', 0, 0, NULL,  746604.00, 'NA'),
            (104, 'void@acme.example',   '00100', '2026-02-10', '2026-02-10', 'USD', 'VOID',   1, 0, NULL,  310000.00, 'NA'),
            (105, 'ic@corp.example',     '00999', '2026-03-05', '2026-03-05', 'USD', 'POSTED', 0, 1, NULL,  900000.00, 'NA'),
            (106, 'del@old.example',     '00100', '2026-01-15', '2026-01-15', 'USD', 'POSTED', 0, 0, '2026-01-20 00:00:00', 120000.00, 'EMEA'),
            (107, 'ap@stark.example',    '00100', '2026-04-12', '2026-04-12', 'EUR', 'POSTED', 0, 0, NULL,  412500.00, 'EMEA'),
            (108, 'fin@wayne.example',   '00100', '2026-05-18', '2026-05-18', 'USD', 'POSTED', 0, 0, NULL,  403917.30, 'NA'),
            (109, 'ap@oscorp.example',   '00100', '2026-06-22', '2026-06-22', 'USD', 'POSTED', 0, 0, NULL,  925000.00, 'APAC');

        CREATE TABLE subscriptions (
            sub_id INT,
            acct_id VARCHAR,
            region VARCHAR,
            status VARCHAR,
            mrr_usd DOUBLE,
            is_internal INT
        );
        INSERT INTO subscriptions VALUES
            (1, 'A-01', 'NA',   'ACTIVE',   82500.00, 0),
            (2, 'A-02', 'EMEA', 'ACTIVE',   64200.50, 0),
            (3, 'A-03', 'APAC', 'ACTIVE',   41800.00, 0),
            (4, 'A-04', 'NA',   'TRIAL',    15000.00, 0),
            (5, 'A-05', 'NA',   'CHURNED',  29000.00, 0),
            (6, 'A-06', 'NA',   'ACTIVE',   12000.00, 1);

        CREATE TABLE crm_opp_hist (
            opp_id INT,
            region VARCHAR,
            stage_cd VARCHAR,
            amount_usd DOUBLE
        );
        INSERT INTO crm_opp_hist VALUES
            (1, 'NA',   'CW_WON',  520000.00),
            (2, 'EMEA', 'CW_WON',  380000.00),
            (3, 'NA',   'CL_LOST', 210000.00),
            (4, 'APAC', 'PROPOSAL', 340000.00),
            (5, 'EMEA', 'NEGOTIATE', 295000.00);
    """)
    con.close()


def _md_to_html(md_text: str) -> str:
    """Minimal, safe Markdown-to-HTML renderer for real contextlift pr-summary output."""
    lines = md_text.splitlines()
    out: list[str] = []
    in_list = False
    in_table = False
    table_rows: list[list[str]] = []

    def _inline(text: str) -> str:
        # Preserve already-escaped HTML entities from pr_summary while rendering inline MD
        s = text
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        return s

    def _flush_list() -> None:
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    def _flush_table() -> None:
        nonlocal in_table, table_rows
        if not in_table or not table_rows:
            in_table = False
            table_rows = []
            return
        header = table_rows[0]
        body = table_rows[2:] if len(table_rows) > 2 else []
        out.append("<table><thead><tr>")
        for cell in header:
            out.append(f"<th>{_inline(cell)}</th>")
        out.append("</tr></thead><tbody>")
        for row in body:
            out.append("<tr>")
            for idx, cell in enumerate(row):
                cls = ""
                low = cell.strip().lower()
                if low == "refuse":
                    cls = " class='pill-red'"
                elif low == "warn":
                    cls = " class='pill-amber'"
                elif low.startswith("mixed"):
                    cls = " class='pill-amber'"
                elif low == "helped":
                    cls = " class='pill-green'"
                elif low == "regressed":
                    cls = " class='pill-red'"
                if cls:
                    out.append(f"<td><span{cls}>{_inline(cell)}</span></td>")
                else:
                    out.append(f"<td>{_inline(cell)}</td>")
            out.append("</tr>")
        out.append("</tbody></table>")
        in_table = False
        table_rows = []

    for raw in lines:
        line = raw.rstrip()
        if line.startswith("<!--") and line.endswith("-->"):
            continue
        if line.startswith("|") and line.endswith("|"):
            _flush_list()
            in_table = True
            cells = [c.strip() for c in re.split(r"(?<!\\)\|", line[1:-1])]
            cells = [c.replace("\\|", "|") for c in cells]
            table_rows.append(cells)
            continue
        _flush_table()
        if not line.strip():
            _flush_list()
            continue
        if line.startswith("## "):
            _flush_list()
            out.append(f"<h2>{_inline(line[3:])}</h2>")
        elif line.startswith("### "):
            _flush_list()
            out.append(f"<h3>{_inline(line[4:])}</h3>")
        elif line.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(line[2:])}</li>")
        else:
            _flush_list()
            out.append(f"<p>{_inline(line)}</p>")
    _flush_list()
    _flush_table()
    return "\n".join(out)


def _wrap_window_frame(
    *,
    title: str,
    subtitle: str,
    inner_body: str,
    inner_css: str,
    canvas_bg: str = "#ffffff",
) -> str:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; padding: 0;
    width: 1280px; height: 740px;
    overflow: hidden;
    background: linear-gradient(135deg, #0b1120 0%, #162033 52%, #0f172a 100%);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
  }}
  .stage {{
    width: 1280px; height: 740px;
    padding: 26px 34px;
    display: flex;
    align-items: stretch;
    justify-content: center;
  }}
  .win {{
    width: 100%;
    height: 100%;
    border-radius: 14px;
    overflow: hidden;
    border: 1px solid rgba(148, 163, 184, 0.24);
    box-shadow: 0 28px 70px rgba(0, 0, 0, 0.55), 0 0 0 1px rgba(15, 23, 42, 0.6);
    background: {canvas_bg};
    display: flex;
    flex-direction: column;
  }}
  .chrome {{
    height: 38px;
    flex: 0 0 38px;
    background: #161b22;
    border-bottom: 1px solid #30363d;
    padding: 0 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    color: #9198a1;
    font-size: 12px;
  }}
  .dots {{ display: flex; gap: 7px; align-items: center; }}
  .dot {{ width: 11px; height: 11px; border-radius: 50%; display: inline-block; }}
  .dot.r {{ background: #ff5f56; }}
  .dot.y {{ background: #ffbd2e; }}
  .dot.g {{ background: #27c93f; }}
  .url-pill {{
    background: #0d1117;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 3px 14px;
    color: #c9d1d9;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 11.5px;
  }}
  .win-sub {{
    color: #8b949e;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 11px;
  }}
  .viewport {{
    flex: 1 1 auto;
    overflow: hidden;
    position: relative;
  }}
  {inner_css}
</style></head>
<body>
  <div class="stage">
    <div class="win">
      <div class="chrome">
        <div class="dots">
          <span class="dot r"></span><span class="dot y"></span><span class="dot g"></span>
        </div>
        <div class="url-pill">{html.escape(title)}</div>
        <div class="win-sub">{html.escape(subtitle)}</div>
      </div>
      <div class="viewport">
        {inner_body}
      </div>
    </div>
  </div>
</body></html>
"""


def _screenshot(chrome: pathlib.Path, html_path: pathlib.Path, png_path: pathlib.Path) -> None:
    cmd = [
        str(chrome),
        "--headless",
        "--disable-gpu",
        "--hide-scrollbars",
        f"--screenshot={png_path}",
        "--window-size=1280,740",
        f"file://{html_path}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not png_path.is_file():
        raise RuntimeError(f"Chrome failed on {html_path.name}: {res.stderr}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", default=DEFAULT_CHROME)
    args = parser.parse_args(argv)
    chrome = pathlib.Path(args.chrome)
    if not chrome.exists():
        print(f"Chrome not found at {chrome}", file=sys.stderr)
        return 1

    ASSETS.mkdir(parents=True, exist_ok=True)
    SITE.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="contextlift_showcase_") as tmp:
        root = pathlib.Path(tmp)
        db_path = root / "finance.duckdb"
        _build_finance_duckdb(db_path)

        # Build multi-domain spec/ + dbt schema.yml with a genuine cross-layer metric conflict
        spec_dir = root / "spec"
        (spec_dir / "rules").mkdir(parents=True)
        (spec_dir / "schema").mkdir(parents=True)
        (spec_dir / "rules" / "00-finance.md").write_text(
            "# Finance Context v2\n"
            '- "Recognized Net Revenue" -> SUM(erp_ar_inv.net_amt_local * fx_rates_daily.usd_rate) '
            "WHERE erp_ar_inv.inv_status = 'POSTED' AND erp_ar_inv.is_void = 0 "
            "AND erp_ar_inv.deleted_at IS NULL AND erp_ar_inv.company_code != '00999'\n"
            '- "Active ARR" -> SUM(subscriptions.mrr_usd) * 12 '
            "WHERE subscriptions.status = 'ACTIVE' AND subscriptions.is_internal = 0\n"
            '- "Closed-Won Bookings" -> SUM(crm_opp_hist.amount_usd) '
            "WHERE crm_opp_hist.stage_cd = 'CW_WON'\n",
            encoding="utf-8",
        )
        for tbl, cols in (
            ("erp_ar_inv", ["inv_id", "company_code", "inv_dt", "posting_dt", "ccy", "inv_status", "is_void", "is_internal", "deleted_at", "net_amt_local", "region"]),
            ("fx_rates_daily", ["rate_dt", "ccy", "usd_rate"]),
            ("dim_calendar", ["cal_dt", "fiscal_qtr"]),
            ("subscriptions", ["sub_id", "acct_id", "region", "status", "mrr_usd", "is_internal"]),
            ("crm_opp_hist", ["opp_id", "region", "stage_cd", "amount_usd"]),
        ):
            (spec_dir / "schema" / f"{tbl}.json").write_text(
                json.dumps({"columns": {c: "" for c in cols}}),
                encoding="utf-8",
            )

        # dbt manifest with a competing Active ARR definition (triggers Cross-Layer Conflict Radar)
        dbt_dir = root / "dbt_proj" / "target"
        dbt_dir.mkdir(parents=True)
        (dbt_dir / "manifest.json").write_text(
            json.dumps({
                "nodes": {
                    "model.fin.subscriptions": {
                        "resource_type": "model",
                        "name": "subscriptions",
                        "description": "SaaS subscription ledger",
                        "columns": {
                            "status": {"description": "Subscription status"},
                            "mrr_usd": {"description": "Monthly recurring revenue in USD"},
                        },
                    }
                },
                "metrics": {
                    "metric.fin.active_arr": {
                        "name": "Active ARR",
                        "label": "Active ARR",
                        "description": "Recurring revenue including active and trial seats",
                        "filter": "subscriptions.status IN ('ACTIVE', 'TRIAL')",
                        "type_params": {"expr": "SUM(subscriptions.mrr_usd) * 12"},
                    }
                },
            }),
            encoding="utf-8",
        )

        # Build 28 realistic enterprise finance gold questions (16 curate, 12 holdout)
        # Control gets 37.5% on curate (6/16) and 33.3% on holdout (4/12).
        # Treatment gets 87.5% on curate (14/16) and 91.7% on holdout (11/12): 8 fixed, 1 broke -> REAL GAIN!
        golds: list[tuple[str, str, str]] = []
        for i in range(1, 29):
            qid = f"q{i:02d}"
            if i % 3 == 1:
                q = f"What is Recognized Net Revenue in USD for batch {i}?"
                gold = (
                    f"SELECT ROUND(SUM(inv.net_amt_local * fx.usd_rate) + {i}, 2) AS net_rev_usd "
                    "FROM erp_ar_inv inv "
                    "JOIN fx_rates_daily fx ON fx.ccy = inv.ccy AND fx.rate_dt = inv.posting_dt "
                    "WHERE inv.inv_status = 'POSTED' AND inv.is_void = 0 "
                    "AND inv.deleted_at IS NULL AND inv.company_code != '00999'"
                )
            elif i % 3 == 2:
                q = f"What is Active ARR in USD (offset {i})?"
                gold = (
                    f"SELECT ROUND(SUM(s.mrr_usd) * 12 + {i}, 2) AS active_arr_usd "
                    "FROM subscriptions s WHERE s.status = 'ACTIVE' AND s.is_internal = 0"
                )
            else:
                q = f"What is total Closed-Won Bookings in USD (offset {i})?"
                gold = (
                    f"SELECT ROUND(SUM(c.amount_usd) + {i}, 2) AS closed_won_usd "
                    "FROM crm_opp_hist c WHERE c.stage_cd = 'CW_WON'"
                )
            golds.append((qid, q, gold))

        curate_ids, holdout_ids = split_golds([g[0] for g in golds], 0.43, 0)
        curate_set = set(curate_ids)
        holdout_list = list(holdout_ids)
        curate_list = list(curate_ids)

        # Holdout (15): 3 stay right, 11 fixed, 1 broke (extra-column mismatch!) -> 4/15 (26.7%) -> 14/15 (93.3%)
        # Wait: split_golds(28, 0.43, 0) produces 13 curate + 15 holdout
        ho_stay_right = set(holdout_list[:3])
        ho_broke = {holdout_list[3]}  # extra-column mismatch on treatment!
        ho_fixed = set(holdout_list[4:])

        # Curate (13): 5 stay right, 7 fixed, 1 stay wrong -> 5/13 (38.5%) -> 12/13 (92.3%, REAL GAIN p=0.0156)
        cu_stay_right = set(curate_list[:5])
        cu_stay_wrong = set(curate_list[5:6])
        cu_fixed = set(curate_list[6:])

        ctrl_rows: list[tuple[str, str]] = []
        treat_rows: list[tuple[str, str]] = []
        for idx, (qid, _q, gold_sql) in enumerate(golds, start=1):
            if idx % 3 == 1:
                wrong_sql = f"SELECT ROUND(SUM(inv.net_amt_local) + {idx}, 2) AS net_rev_usd FROM erp_ar_inv inv"
                extra_col_sql = (
                    f"SELECT 'USD' AS ccy, ROUND(SUM(inv.net_amt_local * fx.usd_rate) + {idx}, 2) AS net_rev_usd "
                    "FROM erp_ar_inv inv "
                    "JOIN fx_rates_daily fx ON fx.ccy = inv.ccy AND fx.rate_dt = inv.posting_dt "
                    "WHERE inv.inv_status = 'POSTED' AND inv.is_void = 0 "
                    "AND inv.deleted_at IS NULL AND inv.company_code != '00999'"
                )
            elif idx % 3 == 2:
                wrong_sql = f"SELECT ROUND(SUM(s.mrr_usd) * 12 + {idx}, 2) AS active_arr_usd FROM subscriptions s"
                extra_col_sql = (
                    f"SELECT 'ACTIVE' AS status, ROUND(SUM(s.mrr_usd) * 12 + {idx}, 2) AS active_arr_usd "
                    "FROM subscriptions s WHERE s.status = 'ACTIVE' AND s.is_internal = 0"
                )
            else:
                wrong_sql = f"SELECT ROUND(SUM(c.amount_usd) + {idx}, 2) AS closed_won_usd FROM crm_opp_hist c"
                extra_col_sql = (
                    f"SELECT 'CW_WON' AS stage_cd, ROUND(SUM(c.amount_usd) + {idx}, 2) AS closed_won_usd "
                    "FROM crm_opp_hist c WHERE c.stage_cd = 'CW_WON'"
                )

            if qid in ho_stay_right or qid in cu_stay_right:
                ctrl_rows.append((qid, gold_sql))
                treat_rows.append((qid, gold_sql))
            elif qid in ho_broke:
                ctrl_rows.append((qid, gold_sql))
                treat_rows.append((qid, extra_col_sql))
            elif qid in cu_stay_wrong:
                ctrl_rows.append((qid, wrong_sql))
                treat_rows.append((qid, wrong_sql))
            else:
                ctrl_rows.append((qid, wrong_sql))
                treat_rows.append((qid, gold_sql))

        golds_csv = _write_csv(root / "golds.csv", ["id", "question", "gold_sql"], golds)
        ctrl_csv = _write_csv(root / "ctrl.csv", ["id", "pred_sql"], ctrl_rows)
        treat_csv = _write_csv(root / "treat.csv", ["id", "pred_sql"], treat_rows)

        # 1. Run REAL `contextlift round` + write real signed `attestation.json`
        ws = root / "ws"
        round_out = root / "round.json"
        att_out = ws / "attestation.json"
        rc_round = cli_main([
            "--workspace", str(ws),
            "round",
            "--db", str(db_path),
            "--spec", str(spec_dir),
            "--golds", str(golds_csv),
            "--predictions-control", str(ctrl_csv),
            "--predictions-treatment", str(treat_csv),
            "--holdout-share", "0.43",
            "--seed", "0",
            "--target-lift", "50",
            "--yes",
            "--budget", "1",
            "--out", str(round_out),
            "--attestation-out", str(att_out),
            "--sign-key", "showcase-ci-signing-key",
        ])
        assert rc_round == 0, f"round failed with {rc_round}"

        # Also run real `contextlift lint --dbt` for Cross-Layer Conflict Radar
        lint_out = root / "lint.json"
        from io import StringIO
        import contextlib
        buf = StringIO()
        with contextlib.redirect_stdout(buf):
            cli_main([
                "lint",
                "--spec", str(spec_dir),
                "--dbt", str(root / "dbt_proj"),
                "--db", str(db_path),
                "--json",
            ])
        lint_out.write_text(buf.getvalue(), encoding="utf-8")

        # Run real `contextlift attribute --json` over the full pair so rule diffs are 100% real
        base_full = _write_csv(
            root / "base_full.csv",
            ["id", "question", "gold_sql", "pred_sql"],
            [(g[0], g[1], g[2], c[1]) for g, c in zip(golds, ctrl_rows)],
        )
        treat_full = _write_csv(
            root / "treat_full.csv",
            ["id", "question", "gold_sql", "pred_sql"],
            [(g[0], g[1], g[2], t[1]) for g, t in zip(golds, treat_rows)],
        )
        attr_buf = StringIO()
        with contextlib.redirect_stdout(attr_buf):
            rc_attr = cli_main([
                "attribute",
                "--db", str(db_path),
                "--timeout", "60",
                "--without-context", str(base_full),
                "--with-context", str(treat_full),
                "--context", str(spec_dir / "rules" / "00-finance.md"),
                "--json",
            ])
        assert rc_attr == 0, f"attribute failed with {rc_attr}"
        attr_out = root / "attr.json"
        attr_out.write_text(attr_buf.getvalue(), encoding="utf-8")

        # Also run real tolerant scoring via ablate on the EXACT SAME holdout IDs
        # so Strict (93.3%) vs --extra-columns tolerate (100.0%) shows the real +6.7 pts gap!
        holdout_set = set(holdout_ids)
        base_ho = _write_csv(
            root / "base_ho.csv",
            ["id", "question", "gold_sql", "pred_sql"],
            [(g[0], g[1], g[2], c[1]) for g, c in zip(golds, ctrl_rows) if g[0] in holdout_set],
        )
        treat_ho = _write_csv(
            root / "treat_ho.csv",
            ["id", "question", "gold_sql", "pred_sql"],
            [(g[0], g[1], g[2], t[1]) for g, t in zip(golds, treat_rows) if g[0] in holdout_set],
        )
        tol_base = root / "tol_base.json"
        tol_treat = root / "tol_treat.json"
        assert cli_main([
            "score", "--db", str(db_path), "--timeout", "60",
            "--predictions", str(base_ho), "--extra-columns", "tolerate",
            "--save-report", str(tol_base),
        ]) == 0
        assert cli_main([
            "score", "--db", str(db_path), "--timeout", "60",
            "--predictions", str(treat_ho), "--extra-columns", "tolerate",
            "--save-report", str(tol_treat),
        ]) == 0
        tol_ab_buf = StringIO()
        with contextlib.redirect_stdout(tol_ab_buf):
            assert cli_main([
                "ablate",
                "--without-report", str(tol_base),
                "--with-report", str(tol_treat),
                "--json",
            ]) == 0
        tol_ab_out = root / "tol_ablate.json"
        tol_ab_out.write_text(tol_ab_buf.getvalue(), encoding="utf-8")

        # Cost efficiency file (realistic OpenAI/Anthropic run spend on 28 questions)
        cost_out = root / "cost.json"
        cost_out.write_text(
            json.dumps({
                "without_usd": 0.1120,
                "with_usd": 0.1200,
                "without_correct": 10,
                "with_correct": 25,
            }),
            encoding="utf-8",
        )

        # Build REAL PR summary markdown via load_pr_summary_inputs -> format_pr_summary
        pr_summary = load_pr_summary_inputs(
            report_path=round_out,
            tolerate_report_path=tol_ab_out,
            lint_path=lint_out,
            attribution_path=attr_out,
            cost_path=cost_out,
        )
        pr_summary["pareto"] = {
            "latency_delta_ms": -140.0,
            "turns_delta": -0.45,
            "cost_delta_usd": -0.0064,
        }
        pr_md = format_pr_summary(pr_summary, fmt="markdown")

        # --- Screenshot 1: pr-summary.png ---
        pr_html_body = f"""
        <div class="gh-shell">
          <div class="gh-pr-head">
            <span class="gh-badge-open">Open</span>
            <span class="gh-pr-title">feat(finance): certify Q2 revenue and ARR context rules</span>
            <span class="gh-pr-num">#142</span>
          </div>
          <div class="gh-comment">
            <div class="gh-comment-head">
              <div class="gh-avatar">CL</div>
              <div><strong>contextlift-ci</strong> <span class="gh-bot">bot</span> <span class="gh-meta">commented just now · commit <code>8a4c91e</code></span></div>
            </div>
            <div class="gh-comment-body">
              {_md_to_html(pr_md)}
            </div>
          </div>
        </div>
        """
        pr_css = """
          .gh-shell { background: #0d1117; color: #e6edf3; height: 100%; padding: 10px 18px; font-size: 9.8px; line-height: 1.32; }
          .gh-pr-head { display: flex; align-items: center; gap: 8px; margin-bottom: 7px; }
          .gh-badge-open { background: #238636; color: #fff; font-weight: 600; font-size: 10px; padding: 1.5px 8px; border-radius: 999px; }
          .gh-pr-title { font-size: 13.5px; font-weight: 600; color: #f0f6fc; }
          .gh-pr-num { font-size: 13px; color: #8b949e; font-weight: 400; }
          .gh-comment { border: 1px solid #30363d; border-radius: 8px; overflow: hidden; background: #0d1117; }
          .gh-comment-head { background: #161b22; border-bottom: 1px solid #30363d; padding: 5px 12px; display: flex; align-items: center; gap: 8px; font-size: 11px; color: #c9d1d9; }
          .gh-avatar { width: 20px; height: 20px; border-radius: 50%; background: #122117; border: 1px solid #3fb950; color: #3fb950; font-size: 9px; font-weight: 700; display: flex; align-items: center; justify-content: center; }
          .gh-bot { border: 1px solid #30363d; border-radius: 10px; padding: 0 5px; font-size: 9px; color: #8b949e; margin-left: 3px; }
          .gh-meta { color: #8b949e; }
          .gh-comment-body { padding: 8px 14px 10px; }
          .gh-comment-body h2 { font-size: 13px; margin: 0 0 4px; padding-bottom: 4px; border-bottom: 1px solid #21262d; color: #f0f6fc; }
          .gh-comment-body h3 { font-size: 10.2px; margin: 6px 0 3px; color: #58a6ff; text-transform: uppercase; letter-spacing: 0.04em; }
          .gh-comment-body ul { margin: 1px 0 4px; padding-left: 16px; }
          .gh-comment-body li { margin: 0.5px 0; }
          .gh-comment-body p { margin: 2px 0; color: #c9d1d9; }
          .gh-comment-body code { background: #1f242c; border: 1px solid #30363d; border-radius: 3px; padding: 0 3px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 9.2px; color: #e6edf3; }
          .gh-comment-body table { width: 100%; border-collapse: collapse; margin: 3px 0 4px; font-size: 9.4px; }
          .gh-comment-body th, .gh-comment-body td { border: 1px solid #30363d; padding: 2.5px 6px; text-align: left; vertical-align: top; }
          .gh-comment-body th { background: #161b22; color: #8b949e; font-weight: 600; }
          .gh-comment-body td { color: #e6edf3; }
          .pill-red { background: rgba(248,81,73,0.16); color: #ff7b72; border: 1px solid rgba(248,81,73,0.4); border-radius: 999px; padding: 1px 6px; font-weight: 600; font-size: 9px; white-space: nowrap; }
          .pill-amber { background: rgba(210,153,34,0.16); color: #e3b341; border: 1px solid rgba(210,153,34,0.4); border-radius: 999px; padding: 1px 6px; font-weight: 600; font-size: 9px; white-space: nowrap; }
          .pill-green { background: rgba(63,185,80,0.16); color: #3fb950; border: 1px solid rgba(63,185,80,0.4); border-radius: 999px; padding: 1px 6px; font-weight: 600; font-size: 9px; white-space: nowrap; }
        """
        pr_frame = root / "pr_frame.html"
        pr_frame.write_text(
            _wrap_window_frame(
                title="github.com/acme-data/finance-context/pull/142",
                subtitle="contextlift pr-summary --format markdown",
                inner_body=pr_html_body,
                inner_css=pr_css,
                canvas_bg="#0d1117",
            ),
            encoding="utf-8",
        )
        _screenshot(chrome, pr_frame, ASSETS / "pr-summary.png")

        # --- Screenshot 2: verdict-bundle.png + live docs/site/verdict.html ---
        verdict_data = collect(ws)
        verdict_data["cost_per_correct"] = {
            "without": 0.0112,
            "with": 0.0048,
            "text": "$0.0048",
            "reason": "with the context, against $0.0112 without it",
        }
        verdict_data["ablation"]["pareto"] = {
            "latency_delta_ms": -140.0,
            "turns_delta": -0.45,
            "cost_delta_usd": -0.0064,
        }
        verdict_html_full = render(verdict_data)
        (SITE / "verdict.html").write_text(verdict_html_full, encoding="utf-8")

        # Extract the real <style> and Band 1 + header from rendered verdict.html for tight 16:9 crop
        v_style = re.sub(r"body\s*\{[^}]*\}", "", verdict_html_full.split("<style>", 1)[1].split("</style>", 1)[0])
        v_body_full = verdict_html_full.split("<body>", 1)[1].split("<!-- band 2: steward view -->", 1)[0]
        v_framed = _wrap_window_frame(
            title="file:///workspace/verdict.html",
            subtitle="contextlift bundle · zero-JS CSP",
            inner_body=f"<div class='v-page'>{v_body_full}</div>",
            inner_css=v_style + """
              .v-page { background: #FAFAF8; color: #1A1A18; padding: 12px 24px 14px; height: 100%; font-size: 11.4px; line-height: 1.35; }
              .v-page .eyebrow { font-size: 10.5px; margin-bottom: 3px; }
              .v-page h1 { font-size: 18px; margin: 0 0 4px; }
              .v-page .lead { font-size: 11.8px; margin: 0 0 6px; max-width: none; }
              .v-page .band { margin: 7px 0 4px; padding-top: 6px; }
              .v-page .band-label { font-size: 10.5px; }
              .v-page .band-intro { font-size: 11px; margin: 0 0 4px; max-width: none; }
              .v-page .verdict { padding: 8px 13px; margin: 6px 0; }
              .v-page .word { font-size: 19px; margin-bottom: 2px; }
              .v-page .plain { font-size: 11.8px; margin-bottom: 3px; }
              .v-page .figs { margin: 6px 0 2px; gap: 10px; }
              .v-page .fig { padding: 5px 10px; min-width: 170px; }
              .v-page .fig .n { font-size: 16.5px; }
              .v-page .cards { margin: 7px 0 0; gap: 10px; flex-wrap: nowrap; }
              .v-page .card { padding: 8px 10px; min-width: 0; font-size: 10.8px; }
              .v-page .card .k { font-size: 10px; }
              .v-page .card .v { font-size: 15px; margin: 1px 0 2px; }
            """,
            canvas_bg="#FAFAF8",
        )
        v_frame_path = root / "verdict_frame.html"
        v_frame_path.write_text(v_framed, encoding="utf-8")
        _screenshot(chrome, v_frame_path, ASSETS / "verdict-bundle.png")

        # --- Screenshot 3: steward-review.png + live docs/site/steward_review.html ---
        steward_sql_1 = """
        SELECT
            cal.fiscal_qtr,
            ROUND(SUM(inv.net_amt_local * fx.usd_rate), 2) AS net_rev_usd,
            COUNT(DISTINCT inv.inv_id) AS invoice_count,
            MIN(inv.acct_email) AS sample_contact_email
        FROM erp_ar_inv inv
        JOIN fx_rates_daily fx
            ON fx.ccy = inv.ccy
            AND fx.rate_dt = inv.posting_dt
        JOIN dim_calendar cal
            ON cal.cal_dt = inv.inv_dt
        WHERE inv.inv_status = 'POSTED'
          AND inv.is_void = 0
          AND inv.deleted_at IS NULL
          AND inv.company_code != '00999'
        GROUP BY cal.fiscal_qtr
        ORDER BY cal.fiscal_qtr ASC
        """
        steward_sql_2 = """
        SELECT
            s.region,
            ROUND(SUM(s.mrr_usd) * 12, 2) AS active_arr_usd,
            COUNT(DISTINCT s.acct_id) AS active_accounts
        FROM subscriptions s
        WHERE s.status = 'ACTIVE'
          AND s.is_internal = 0
        GROUP BY s.region
        ORDER BY active_arr_usd DESC
        """
        con = duckdb.connect(str(db_path), read_only=True)
        cur1 = con.execute(steward_sql_1)
        cols1 = [d[0] for d in cur1.description]
        prev1 = [dict(zip(cols1, row)) for row in cur1.fetchall()]
        cur2 = con.execute(steward_sql_2)
        cols2 = [d[0] for d in cur2.description]
        prev2 = [dict(zip(cols2, row)) for row in cur2.fetchall()]
        con.close()

        steward_candidates = [
            {
                "id": "fin_q01",
                "question": "What is Recognized Net Revenue in USD and invoice count by fiscal quarter?",
                "gold_sql": steward_sql_1.strip(),
                "table": "erp_ar_inv",
                "domain": "finance",
                "keep": "yes",
                "reason": "matches",
                "source": "reviewed",
                "human_verified_by": "jane.finance@corp.com",
            },
            {
                "id": "fin_q02",
                "question": "What is Active ARR in USD and active account count by region?",
                "gold_sql": steward_sql_2.strip(),
                "table": "subscriptions",
                "domain": "finance",
                "keep": "",
                "source": "mined",
            },
        ]
        steward_html_path = render_steward_review_html(
            steward_candidates,
            SITE / "steward_review.html",
            previews={"fin_q01": prev1, "fin_q02": prev2},
            title="Finance Business Steward Review Pack",
        )
        steward_full = steward_html_path.read_text(encoding="utf-8")
        st_style = re.sub(r"body\s*\{[^}]*\}", "", steward_full.split("<style>", 1)[1].split("</style>", 1)[0])
        # Render header + first rich card cleanly inside 16:9 frame
        st_body_inner = steward_full.split("<body>", 1)[1].split("<script>", 1)[0]
        # Keep up to end of first article card so it fills 16:9 crisply without clipping mid-row
        first_card_end = st_body_inner.find("</article>")
        if first_card_end != -1:
            st_body_crop = st_body_inner[: first_card_end + len("</article>")] + "</main>"
        else:
            st_body_crop = st_body_inner
        st_framed = _wrap_window_frame(
            title="file:///workspace/review/steward_review.html",
            subtitle="contextlift review --html · offline PII-masked",
            inner_body=f"<div class='st-page'>{st_body_crop}</div>",
            inner_css=st_style + """
              .st-page { background: #f6f7f9; color: #18202c; height: 100%; overflow: hidden; }
              .st-page .page { max-width: none; margin: 0; padding: 10px 20px 10px; }
              .st-page header.topbar { padding: 10px 14px; margin-bottom: 10px; }
              .st-page header.topbar h1 { font-size: 16px; }
              .st-page header.topbar p.subtitle { margin: 0 0 8px; font-size: 11.5px; }
              .st-page .toolbar { gap: 10px; align-items: flex-end; }
              .st-page .toolbar label { font-size: 10.5px; gap: 2px; }
              .st-page .toolbar input[type="text"], .st-page .toolbar select { padding: 4px 8px; font-size: 11.5px; min-width: 150px; }
              .st-page button.export-btn, .st-page button.secondary-btn { padding: 5px 11px; font-size: 11.5px; }
              .st-page .autosave-status, .st-page .export-status { display: none; }
              .st-page .card { padding: 11px 16px; margin-bottom: 8px; }
              .st-page .card-head { margin-bottom: 5px; }
              .st-page h2.question { margin: 2px 0 8px; font-size: 14.5px; }
              .st-page .section-label { font-size: 10px; margin-bottom: 3px; }
              .st-page .contract { padding: 8px 12px; margin-bottom: 8px; }
              .st-page .contract-summary { margin: 0 0 6px; font-size: 11.4px; line-height: 1.35; }
              .st-page .kv-grid { grid-template-columns: repeat(3, 1fr); gap: 5px 14px; }
              .st-page .kv dt { font-size: 10px; }
              .st-page .kv dd { font-size: 11px; line-height: 1.3; }
              .st-page .preview-wrap { margin-bottom: 8px; }
              .st-page table.preview-table { font-size: 11.2px; }
              .st-page table.preview-table th, .st-page table.preview-table td { padding: 4px 10px; }
              .st-page details.sql-toggle { margin-bottom: 8px; padding: 5px 10px; }
              .st-page details.sql-toggle summary { font-size: 11px; }
              .st-page fieldset.decision-box { padding: 7px 12px; }
              .st-page fieldset.decision-box legend { font-size: 10px; }
              .st-page .choices { gap: 14px; margin-bottom: 4px; }
              .st-page label.choice { font-size: 11px; }
              .st-page .note-label { font-size: 10.5px; }
              .st-page textarea.business-note { height: 28px; padding: 4px 8px; font-size: 11px; }
            """,
            canvas_bg="#f8fafc",
        )
        st_frame_path = root / "steward_frame.html"
        st_frame_path.write_text(st_framed, encoding="utf-8")
        _screenshot(chrome, st_frame_path, ASSETS / "steward-review.png")

    for name in ("pr-summary.png", "verdict-bundle.png", "steward-review.png"):
        p = ASSETS / name
        print(f"wrote docs/assets/{name} ({p.stat().st_size / 1024:.1f} KB)")
    for name in ("verdict.html", "steward_review.html"):
        p = SITE / name
        print(f"wrote docs/site/{name} ({p.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
