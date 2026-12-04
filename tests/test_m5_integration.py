# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Milestone 5 wiring, end to end through the CLI.

- `round` lints its spec first and fails closed on a hard refusal, and
  `--allow-lint-refusals` runs anyway with the waiver recorded in the run
  manifest and the --out file.
- `lint --db` refuses a poisoned enum literal; `lint --domain` scopes one
  domain and the Conflict Radar still names peer domains that disagree.
- `review --html` writes the steward pack, a steward's decisions.json comes
  back through `review --import-decisions` as person-reviewed rows, and
  `--harvest` reads the steward's comment. `--agreement` reports 0
  human-reviewed rows on an untouched model draft instead of 100%.
  "Net MRR" and "Gross MRR" are different questions. REVIEW.md documents
  the `comment` column.
- `curate-examples` accepts a sealed id,question target file.
- `pr-summary` renders markdown and JSON.
- The AI-copilot guides name the three human-only Red Zones and the uniform
  `--json`, and the package is 0.2.0.
"""
from __future__ import annotations

import csv
import json
import pathlib
import re
import sqlite3

import pytest

from context_lift import __version__
from context_lift.cli import main

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _csv(path: pathlib.Path, header: list[str], rows: list[tuple]) -> str:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return str(path)


def _orders_db(tmp_path: pathlib.Path) -> str:
    path = tmp_path / "shop.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orders(id INT, status TEXT, amount INT)")
    con.executemany("INSERT INTO orders VALUES (?, ?, ?)",
                    [(1, "Complete", 100), (2, "Cancelled", 50), (3, "Complete", 70)])
    con.commit()
    con.close()
    return str(path)


def _spec(tmp_path: pathlib.Path, rules: str) -> str:
    spec = tmp_path / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "rules" / "00-core.md").write_text(rules, encoding="utf-8")
    (spec / "schema" / "orders.json").write_text(json.dumps({
        "description": "Customer orders",
        "columns": {"id": {"description": "Order identifier"},
                    "status": {"description": "Order status"},
                    "amount": {"description": "Order amount"}}}), encoding="utf-8")
    return str(spec)


CONFLICTING = ("# rules\n"
               '- "Active Customer" -> accounts with a paid invoice in the last 90 days.\n'
               '- "Active Customer" -> accounts with any login in the last 30 days.\n')


def _round_files(tmp_path: pathlib.Path):
    rows = [(f"q{i:02d}", f"total plus {i}", f"SELECT SUM(amount) + {i} AS total FROM orders")
            for i in range(20)]
    golds = _csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], rows)
    ctrl = _csv(tmp_path / "ctrl.csv", ["id", "pred_sql"],
                [(qid, "SELECT 0 AS total") for qid, _, _ in rows])
    treat = _csv(tmp_path / "treat.csv", ["id", "pred_sql"],
                 [(qid, f"SELECT SUM(amount) + {i} total FROM orders")
                  for i, (qid, _, _) in enumerate(rows)])
    return golds, ctrl, treat


# --- lint in round, fail closed -------------------------------------------------

def test_round_refuses_a_spec_lint_refuses_and_records_a_waiver(tmp_path, capsys):
    db = _orders_db(tmp_path)
    spec = _spec(tmp_path, CONFLICTING)
    golds, ctrl, treat = _round_files(tmp_path)
    ws = tmp_path / "ws"
    base = ["--workspace", str(ws), "round", "--db", db, "--spec", spec, "--golds", golds,
            "--predictions-control", ctrl, "--predictions-treatment", treat,
            "--target-lift", "100", "--yes", "--budget", "1"]

    assert main(base) == 2
    out = capsys.readouterr().out
    assert "[FAIL] lint:" in out
    assert "conflicting rule" in out
    assert "--allow-lint-refusals" in out
    assert not (ws / "arms").exists() or not list((ws / "arms").glob("round_*.csv")), \
        "a refused round must not have scored anything"

    out_file = tmp_path / "round.json"
    assert main(base + ["--allow-lint-refusals", "--out", str(out_file)]) == 0
    out = capsys.readouterr().out
    assert "waived by --allow-lint-refusals" in out
    recorded = json.loads(out_file.read_text())["round"]["lint"]
    assert recorded["allow_lint_refusals"] is True
    assert recorded["refusals"] and recorded["refusals"][0]["check"] == "conflicting rule"
    manifests = [json.loads(p.read_text()) for p in (ws / "runs").glob("*/manifest.json")]
    rounds = [m for m in manifests if m["command"] == "round" and m.get("exit_code") == 0]
    assert rounds, "the waived round must be recorded"
    assert rounds[-1]["options"].get("allow_lint_refusals") is True
    assert rounds[-1]["telemetry"]["lint_refusals"][0]["check"] == "conflicting rule"


def test_a_clean_spec_lints_quietly_and_rounds_as_before(tmp_path, capsys):
    db = _orders_db(tmp_path)
    spec = _spec(tmp_path, "# rules\n- \"revenue\" -> SUM(orders.amount)\n")
    golds, ctrl, treat = _round_files(tmp_path)
    assert main(["round", "--db", db, "--spec", spec, "--golds", golds,
                 "--predictions-control", ctrl, "--predictions-treatment", treat,
                 "--target-lift", "100", "--yes", "--budget", "1"]) == 0
    out = capsys.readouterr().out
    assert "[ok  ] lint:" in out and "no refusals" in out


# --- lint --db and lint --domain ----------------------------------------------------

def _customers_db(tmp_path: pathlib.Path) -> str:
    path = tmp_path / "crm.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE customers(customer_id INT, tier TEXT)")
    con.executemany("INSERT INTO customers VALUES (?, ?)",
                    [(1, "enterprise"), (2, "pro"), (3, "starter")])
    con.commit()
    con.close()
    return str(path)


def _customers_spec(tmp_path: pathlib.Path, rule: str) -> str:
    spec = tmp_path / "crm_spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "rules" / "00-core.md").write_text(f"# rules\n{rule}\n", encoding="utf-8")
    (spec / "schema" / "customers.json").write_text(json.dumps({
        "columns": {"customer_id": {"description": "id"},
                    "tier": {"description": "plan tier"}}}), encoding="utf-8")
    return str(spec)


def test_lint_db_refuses_a_poisoned_enum_literal_and_plain_lint_stays_offline(tmp_path, capsys):
    db = _customers_db(tmp_path)
    poisoned = _customers_spec(tmp_path, "- Enterprise customers have customers.tier = 'ENTERPRISE'.")
    assert main(["lint", "--spec", poisoned, "--db", db, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    hits = [f for f in report["findings"] if f["check"] == "invalid enum literal"]
    assert hits and hits[0]["severity"] == "REFUSE"
    assert "'ENTERPRISE'" in hits[0]["detail"] and "enterprise" in hits[0]["detail"]

    assert main(["lint", "--spec", poisoned, "--json"]) == 0, \
        "without --db the live check does not run, so lint stays free"
    offline = json.loads(capsys.readouterr().out)
    assert not [f for f in offline["findings"] if f["check"] == "invalid enum literal"]


def test_lint_domain_scopes_one_domain_and_the_radar_names_peers(tmp_path, capsys):
    spec = tmp_path / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "rules" / "00-org.md").write_text(
        '- "Revenue" -> sum of order_items.sale_price excluding cancelled orders.\n',
        encoding="utf-8")
    (spec / "schema").mkdir()
    (spec / "schema" / "proj.sales.order_items.json").write_text(
        json.dumps({"columns": {"item_id": "", "sale_price": ""}}), encoding="utf-8")
    for domain, meaning in (("finance", "accounts with a paid invoice in the last 90 days"),
                            ("sales", "accounts with an open opportunity in the last 30 days")):
        (spec / "domains" / domain / "rules").mkdir(parents=True)
        (spec / "domains" / domain / "rules" / f"20-{domain}.md").write_text(
            f'- "Active Customer" -> {meaning}.\n', encoding="utf-8")

    assert main(["lint", "--spec", str(spec), "--domain", "finance", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["passed"] is True
    radar = [f for f in report["findings"] if f["severity"] == "WARN"
             and "sales" in (f["detail"] + f["where"]).lower()]
    assert radar, "the Conflict Radar should name the sales domain's different definition"

    with pytest.raises(SystemExit) as unknown:
        main(["lint", "--spec", str(spec), "--domain", "nonexistent"])
    assert "available domains" in str(unknown.value)


# --- review: steward pack, decisions, agreement, harvest ---------------------------------

def _candidates(tmp_path: pathlib.Path) -> str:
    return _csv(tmp_path / "candidates.csv",
                ["id", "question", "gold_sql", "times_seen", "gate_status", "gate_detail", "table"],
                [("c1", "What is net MRR this month?",
                  "SELECT SUM(net_mrr) FROM subscriptions", 9, "ok", "", "main.subscriptions"),
                 ("c2", "What is gross MRR this month?",
                  "SELECT SUM(gross_mrr) FROM subscriptions", 7, "ok", "", "main.subscriptions"),
                 ("c3", "Show me the settings table", "SELECT * FROM settings", 3,
                  "ok", "", "main.settings")])


def test_review_html_decisions_import_and_harvest_end_to_end(tmp_path, capsys):
    review_dir = tmp_path / "review"
    assert main(["review", "--candidates", _candidates(tmp_path), "--out", str(review_dir),
                 "--html"]) == 0
    out = capsys.readouterr().out
    sheet = review_dir / "review.csv"
    page = review_dir / "steward_review.html"
    assert page.is_file() and "steward review pack" in out
    html = page.read_text(encoding="utf-8")
    assert "<script src" not in html and "http://" not in html
    assert "https://" not in html.replace("https://github.com/moutasemalakkad/context-lift", "")
    assert "View SQL" in html

    # REVIEW.md tells the reviewer what the comment column is for
    doc = (review_dir / "REVIEW.md").read_text(encoding="utf-8")
    assert "`comment`" in doc and "--harvest" in doc

    from context_lift.steward_review import compute_sql_sha256
    decisions = tmp_path / "decisions.json"
    decisions.write_text(json.dumps({"decisions": [
        {"id": "c1", "decision": "approve", "human_verified_by": "dana@acme.example",
         "sql_sha256": compute_sql_sha256("SELECT SUM(net_mrr) FROM subscriptions")},
        {"id": "c2", "decision": "wrong_definition", "human_verified_by": "dana@acme.example",
         "business_note": "Gross MRR includes refunds; finance quotes net.",
         "sql_sha256": compute_sql_sha256("SELECT SUM(gross_mrr) FROM subscriptions")},
        {"id": "c3", "decision": "not_a_question", "human_verified_by": "dana@acme.example",
         "sql_sha256": compute_sql_sha256("SELECT * FROM settings")},
    ]}), encoding="utf-8")
    assert main(["review", "--sheet", str(sheet), "--import-decisions", str(decisions)]) == 0
    out = capsys.readouterr().out
    assert "3 row(s) updated" in out and "1 approved" in out
    rows = {r["id"]: r for r in csv.DictReader(sheet.open(newline=""))}
    assert {r["source"] for r in rows.values()} == {"reviewed"}
    assert rows["c1"]["keep"] == "yes" and rows["c2"]["keep"] == "no"
    assert "refunds" in rows["c2"]["comment"]

    reply = '- "Gross MRR" -> subscriptions.gross_mrr, refunds included; finance quotes net.'
    assert main(["review", "--harvest", "--sheet", str(sheet), "--backend", "echo",
                 "--echo-response", reply]) == 0
    assert "gross_mrr" in capsys.readouterr().out.lower()

    golds = tmp_path / "golds.csv"
    assert main(["review", "--sheet", str(sheet), "--out", str(golds)]) == 0
    capsys.readouterr()
    kept = list(csv.DictReader(golds.open(newline="")))
    assert [r["id"] for r in kept] == ["c1"]


def test_agreement_on_an_untouched_model_draft_is_zero_human_rows_not_100(tmp_path, capsys):
    sheet = _csv(tmp_path / "review.csv",
                 ["id", "question", "gold_sql", "keep", "reason", "source",
                  "model_keep", "model_reason"],
                 [("c1", "q1", "SELECT 1", "yes", "matches", "model-reviewed:gemini-2.5-flash",
                   "yes", "matches"),
                  ("c2", "q2", "SELECT 2", "no", "ambiguous_question",
                   "model-reviewed:gemini-2.5-flash", "no", "ambiguous_question")])
    assert main(["review", "--agreement", "--sheet", sheet]) == 0
    out = capsys.readouterr().out
    assert "0 human-reviewed rows" in out
    assert "100%" not in out


def test_net_and_gross_mrr_are_not_read_as_one_question():
    from context_lift.review import _reads_the_same, _same_question_groups
    assert not _reads_the_same("what is net mrr this month", "what is gross mrr this month")
    assert _reads_the_same("total sales by order state", "total sales by order state")
    groups = _same_question_groups([("c1", "What is net MRR this month?"),
                                    ("c2", "What is gross MRR this month?")])
    assert groups == []


# --- curate-examples with a sealed target file ------------------------------------------------

def test_curate_examples_accepts_id_question_targets_without_gold_sql(tmp_path, capsys):
    pool = _csv(tmp_path / "pool.csv", ["id", "question", "gold_sql"],
                [("p1", "Total revenue by month", "SELECT month, SUM(amount) FROM orders GROUP BY month"),
                 ("p2", "Orders per customer", "SELECT customer_id, COUNT(*) FROM orders GROUP BY customer_id"),
                 ("p3", "Average order value", "SELECT AVG(amount) FROM orders")])
    sealed = _csv(tmp_path / "holdout_questions.csv", ["id", "question"],
                  [("h1", "Revenue in each month this year"),
                   ("h2", "How many orders did each customer place?")])
    out = tmp_path / "bank.json"
    assert main(["curate-examples", "--pool", pool, "--targets", sealed, "--out", str(out)]) == 0
    bank = json.loads(out.read_text())
    assert set(bank) <= {"h1", "h2"}
    capsys.readouterr()


# --- pr-summary ---------------------------------------------------------------------------------

def test_pr_summary_renders_markdown_and_json(tmp_path, capsys):
    report = tmp_path / "ablate.json"
    report.write_text(json.dumps({"word": "REAL GAIN", "lift_pp": 12.5,
                                  "without_rate": 0.42, "with_rate": 0.545}), encoding="utf-8")
    lint_out = tmp_path / "lint.json"
    lint_out.write_text(json.dumps({"passed": True, "findings": []}), encoding="utf-8")

    assert main(["pr-summary", "--report", str(report), "--lint", str(lint_out),
                 "--format", "markdown"]) == 0
    markdown = capsys.readouterr().out
    assert "contextlift-pr-summary" in markdown

    assert main(["pr-summary", "--report", str(report), "--lint", str(lint_out), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict) and payload

    with pytest.raises(SystemExit):
        main(["pr-summary", "--format", "yaml"])


def test_pr_summary_refuses_a_missing_input_file(tmp_path, capsys):
    assert main(["pr-summary", "--report", str(tmp_path / "missing.json")]) == 2


# --- guides and version -------------------------------------------------------------------------

@pytest.mark.parametrize("guide", ["AGENTS.md", "CLAUDE.md", ".claude/skills/contextlift/SKILL.md",
                                   ".gemini/extensions/contextlift/GEMINI.md"])
def test_every_guide_names_the_three_human_only_red_zones(guide):
    text = (ROOT / guide).read_text(encoding="utf-8")
    assert "Red Zones" in text
    for zone in ("Gold truth", "Business definitions", "Holdout unseal"):
        assert zone in text, f"{guide} does not name {zone}"
    for bad in ("\u2014", "\u2013"):
        assert bad not in text, f"{guide} carries a long dash"
    assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", text), f"{guide} carries an emoji"


@pytest.mark.parametrize("guide", ["AGENTS.md", ".claude/skills/contextlift/SKILL.md"])
def test_the_guides_describe_the_v020_command_surface(guide):
    text = " ".join((ROOT / guide).read_text(encoding="utf-8").split())
    for phrase in ("Every command", "--json", "contextlift.yaml", "--allow-lint-refusals",
                   "--import-decisions", "pr-summary", "duckdb"):
        assert phrase in text, f"{guide} does not mention {phrase}"
    assert "Ten commands take the flag" not in text


def test_the_package_is_0_3_x_with_no_dependencies():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version = "(0\.3\.\d+)"$', pyproject, re.MULTILINE)
    assert m is not None
    assert re.search(r"^dependencies = \[\]$", pyproject, re.MULTILINE)
    assert __version__ == m.group(1) == "0.3.2"
