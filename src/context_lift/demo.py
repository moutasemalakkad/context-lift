# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""One command that shows what this tool does, with nothing installed.

    uvx contextlift demo

No clone, no key, no cloud, no network, under a minute. It builds a small
SQLite warehouse in a temporary directory, asks six questions twice - once
with a written business rule and once without - and prints the verdict.

**The model answers are canned, and the demo says so on screen.** A demo that
needed an API key would not run for the person deciding whether to try this,
and a scripted model proves nothing about a model. What it does prove is the
part that is hard to see from a README: what a round looks like, what a
verdict word means, and what the tool refuses to claim. The gates, the SQL
execution, the paired test and the verdict are the real code on the real
path, not a mock-up.

The rule the demo turns on is the smallest honest example of the whole thesis:

    revenue excludes lines that were Cancelled or Returned

Nothing in the schema says that. A column called `sale_price` does not know
which sales count. The question "what was revenue by month" is answerable two
ways and only one of them is what the business means. That is the gap this
tool measures.
"""
from __future__ import annotations

import csv
import io
import json
import os
import pathlib
import shlex
import sys
import sqlite3
import tempfile

from .io_atomic import atomic_write_text

# Two months, a handful of lines each, and enough cancelled and returned rows
# that including them changes the answer by more than rounding. Small numbers
# on purpose: a reader can check the arithmetic by hand and see that the
# treatment arm is right and the control arm is wrong.
ROWS = [
    # (month, sale_price, status)
    ("2024-01", 100.0, "Complete"),
    ("2024-01", 50.0, "Complete"),
    ("2024-01", 40.0, "Cancelled"),
    ("2024-01", 10.0, "Returned"),
    ("2024-02", 200.0, "Complete"),
    ("2024-02", 25.0, "Complete"),
    ("2024-02", 75.0, "Cancelled"),
]

RULE = "Revenue is the sale price of order items that are neither Cancelled nor Returned."

QUESTIONS = [
    ("q1", "revenue by month",
     "SELECT month, ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') GROUP BY month ORDER BY month"),
    ("q2", "total revenue",
     "SELECT ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned')"),
    ("q3", "revenue in 2024-01",
     "SELECT ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND month = '2024-01'"),
    ("q4", "how many order lines are there in all",
     "SELECT COUNT(*) AS n FROM order_items"),
    ("q5", "how many lines were cancelled",
     "SELECT COUNT(*) AS n FROM order_items WHERE status = 'Cancelled'"),
    ("q6", "the highest single line sale price",
     "SELECT MAX(sale_price) AS top FROM order_items"),
]

# What a model writes without the rule, and with it. Canned, and named as
# canned wherever it is printed. The shape is the real failure this tool was
# built for: the answer looks right, runs without error, and is wrong by the
# amount of the excluded rows.
WITHOUT_RULE = {
    "q1": "SELECT month, ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
          "GROUP BY month ORDER BY month",
    "q2": "SELECT ROUND(SUM(sale_price), 2) AS revenue FROM order_items",
    "q3": "SELECT ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
          "WHERE month = '2024-01'",
}


# Expanded 30-question gold set written to disk by `prepare_demo_bundle` so
# Follow-up #2 (`contextlift round`) has a powered 9-question reserved half
# (at --target-lift 50) and exercises every real gate without INVALID.
# The first six rows stay identical to QUESTIONS above.
ROUND_QUESTIONS: list[tuple[str, str, str]] = list(QUESTIONS) + [
    ("q7", "revenue in 2024-02",
     "SELECT ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND month = '2024-02'"),
    ("q8", "average revenue per qualifying order line",
     "SELECT ROUND(AVG(sale_price), 2) AS avg_revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned')"),
    ("q9", "average revenue per qualifying order line by month",
     "SELECT month, ROUND(AVG(sale_price), 2) AS avg_revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') GROUP BY month ORDER BY month"),
    ("q10", "how many order lines count toward revenue",
     "SELECT COUNT(*) AS n FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned')"),
    ("q11", "how many order lines count toward revenue in each month",
     "SELECT month, COUNT(*) AS n FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') GROUP BY month ORDER BY month"),
    ("q12", "lowest sale price among revenue order lines",
     "SELECT MIN(sale_price) AS min_rev_price FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned')"),
    ("q13", "lowest sale price among revenue order lines in 2024-01",
     "SELECT MIN(sale_price) AS min_rev_price FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND month = '2024-01'"),
    ("q14", "revenue from lines priced at least 50",
     "SELECT ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND sale_price >= 50"),
    ("q15", "revenue from lines priced under 100",
     "SELECT ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND sale_price < 100"),
    ("q16", "count of revenue lines priced under 100",
     "SELECT COUNT(*) AS n FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND sale_price < 100"),
    ("q17", "count of revenue lines priced at least 50",
     "SELECT COUNT(*) AS n FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND sale_price >= 50"),
    ("q18", "average revenue per qualifying line in 2024-01",
     "SELECT ROUND(AVG(sale_price), 2) AS avg_revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND month = '2024-01'"),
    ("q19", "average revenue per qualifying line in 2024-02",
     "SELECT ROUND(AVG(sale_price), 2) AS avg_revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND month = '2024-02'"),
    ("q20", "revenue gain from 2024-01 to 2024-02",
     "SELECT ROUND(SUM(CASE WHEN month = '2024-02' THEN sale_price ELSE 0 END) "
     "- SUM(CASE WHEN month = '2024-01' THEN sale_price ELSE 0 END), 2) AS delta "
     "FROM order_items WHERE status NOT IN ('Cancelled','Returned')"),
    ("q21", "revenue from lines priced above 30",
     "SELECT ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND sale_price > 30"),
    ("q22", "how many distinct months appear in order_items",
     "SELECT COUNT(DISTINCT month) AS n FROM order_items"),
    ("q23", "revenue by month for lines priced at least 50",
     "SELECT month, ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND sale_price >= 50 "
     "GROUP BY month ORDER BY month"),
    ("q24", "how many lines were returned",
     "SELECT COUNT(*) AS n FROM order_items WHERE status = 'Returned'"),
    ("q25", "total sale price of cancelled order lines",
     "SELECT ROUND(SUM(sale_price), 2) AS cancelled_total FROM order_items "
     "WHERE status = 'Cancelled'"),
    ("q26", "revenue from lines priced between 25 and 100 inclusive",
     "SELECT ROUND(SUM(sale_price), 2) AS revenue FROM order_items "
     "WHERE status NOT IN ('Cancelled','Returned') AND sale_price BETWEEN 25 AND 100"),
    ("q27", "order line count by status",
     "SELECT status, COUNT(*) AS n FROM order_items GROUP BY status ORDER BY status"),
    ("q28", "lowest single line sale price across all order lines",
     "SELECT MIN(sale_price) AS low FROM order_items"),
    ("q29", "order line count by month",
     "SELECT month, COUNT(*) AS n FROM order_items GROUP BY month ORDER BY month"),
    ("q30", "highest single line sale price by month",
     "SELECT month, MAX(sale_price) AS top FROM order_items GROUP BY month ORDER BY month"),
]

# Revenue-dependent questions where a model without the rule omits the
# Cancelled/Returned exclusion filter.
_ROUND_WITHOUT_RULE: dict[str, str] = {
    **WITHOUT_RULE,
    "q7": "SELECT ROUND(SUM(sale_price), 2) AS rev FROM order_items WHERE month = '2024-02'",
    "q8": "SELECT ROUND(AVG(sale_price), 2) AS avg_rev FROM order_items",
    "q9": "SELECT month, ROUND(AVG(sale_price), 2) AS avg_rev FROM order_items GROUP BY month ORDER BY month",
    "q10": "SELECT COUNT(1) AS cnt FROM order_items",
    "q11": "SELECT month, COUNT(1) AS cnt FROM order_items GROUP BY month ORDER BY month",
    "q12": "SELECT MIN(sale_price) AS low_price FROM order_items",
    "q13": "SELECT MIN(sale_price) AS low_price FROM order_items WHERE month = '2024-01'",
    "q14": "SELECT ROUND(SUM(sale_price), 2) AS rev FROM order_items WHERE sale_price >= 50",
    "q15": "SELECT ROUND(SUM(sale_price), 2) AS rev FROM order_items WHERE sale_price < 100",
    "q16": "SELECT COUNT(1) AS cnt FROM order_items WHERE sale_price < 100",
    "q17": "SELECT COUNT(1) AS cnt FROM order_items WHERE sale_price >= 50",
    "q18": "SELECT ROUND(AVG(sale_price), 2) AS avg_rev FROM order_items WHERE month = '2024-01'",
    "q19": "SELECT ROUND(AVG(sale_price), 2) AS avg_rev FROM order_items WHERE month = '2024-02'",
    "q20": (
        "SELECT ROUND(SUM(CASE WHEN month = '2024-02' THEN sale_price ELSE 0 END) "
        "- SUM(CASE WHEN month = '2024-01' THEN sale_price ELSE 0 END), 2) AS diff "
        "FROM order_items"
    ),
    "q21": "SELECT ROUND(SUM(sale_price), 2) AS rev FROM order_items WHERE sale_price > 30",
    "q23": (
        "SELECT month, ROUND(SUM(sale_price), 2) AS rev FROM order_items "
        "WHERE sale_price >= 50 GROUP BY month ORDER BY month"
    ),
    "q26": (
        "SELECT ROUND(SUM(sale_price), 2) AS rev FROM order_items "
        "WHERE sale_price BETWEEN 25 AND 100"
    ),
}


def _model_style_sql(gold_sql: str) -> str:
    """Rewrite canned SQL into an equivalent form that is not a verbatim copy of gold_sql."""
    rewritten = gold_sql.replace(
        "status NOT IN ('Cancelled','Returned')",
        "status <> 'Cancelled' AND status <> 'Returned'",
    )
    if rewritten != gold_sql:
        return rewritten
    return (
        gold_sql
        .replace("COUNT(*)", "COUNT(1)")
        .replace("AS top", "AS max_price")
        .replace("AS low", "AS min_price")
        .replace("AS cancelled_total", "AS cancelled_sum")
        .replace("COUNT(DISTINCT month) AS n", "COUNT(DISTINCT month) AS month_cnt")
    )


def round_answers(with_rule: bool) -> dict[str, str]:
    """The canned SQL for one arm over `ROUND_QUESTIONS`, keyed by question id."""
    if with_rule:
        return {qid: _model_style_sql(gold) for qid, _q, gold in ROUND_QUESTIONS}
    return {
        qid: _ROUND_WITHOUT_RULE.get(qid, _model_style_sql(gold))
        for qid, _q, gold in ROUND_QUESTIONS
    }


def build_warehouse(directory: pathlib.Path) -> pathlib.Path:
    """A three-column table with a business rule that is not in the schema."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "demo.db"
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=".demo.", suffix=".db.tmp")
    os.close(fd)
    try:
        connection = sqlite3.connect(tmp_name)
        try:
            connection.execute(
                "CREATE TABLE order_items (month TEXT, sale_price REAL, status TEXT)")
            connection.executemany(
                "INSERT INTO order_items VALUES (?, ?, ?)", ROWS)
            connection.commit()
        finally:
            connection.close()
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _csv_text(header: list[str], rows: list[tuple[str, ...]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def prepare_demo_bundle(directory: pathlib.Path) -> dict[str, pathlib.Path]:
    """Materialize a self-contained runnable demo workspace on disk.

    Writes `demo.db`, `golds.csv`, `control.csv`, `treatment.csv`, a minimal
    `spec/` tree, and a `workspace/` directory atomically so every follow-up
    command printed by `contextlift demo` executes verbatim with exit code 0.
    """
    directory.mkdir(parents=True, exist_ok=True)
    db_path = build_warehouse(directory)
    golds_path = directory / "golds.csv"
    control_path = directory / "control.csv"
    treatment_path = directory / "treatment.csv"
    spec_dir = directory / "spec"
    workspace_dir = directory / "workspace"
    workspace_dir.mkdir(parents=True, exist_ok=True)

    atomic_write_text(
        golds_path,
        _csv_text(["id", "question", "gold_sql"], list(ROUND_QUESTIONS)),
    )
    ctrl_answers = round_answers(with_rule=False)
    treat_answers = round_answers(with_rule=True)
    atomic_write_text(
        control_path,
        _csv_text(
            ["id", "question", "gold_sql", "pred_sql"],
            [(qid, q, g, ctrl_answers[qid]) for qid, q, g in ROUND_QUESTIONS],
        ),
    )
    atomic_write_text(
        treatment_path,
        _csv_text(
            ["id", "question", "gold_sql", "pred_sql"],
            [(qid, q, g, treat_answers[qid]) for qid, q, g in ROUND_QUESTIONS],
        ),
    )
    atomic_write_text(
        spec_dir / "rules" / "00-revenue.md",
        f"# Business Rules\n\n- {RULE}\n",
    )
    # Remove any stale YAML schema file from earlier demo runs so a pure-stdlib
    # wheel without pyyaml reads only the JSON schema file.
    (spec_dir / "schema" / "demo.main.order_items.yaml").unlink(missing_ok=True)
    atomic_write_text(
        spec_dir / "schema" / "demo.main.order_items.json",
        json.dumps(
            {
                "description": "Order item line records for the contextlift demo warehouse.",
                "columns": {
                    "month": {"description": ""},
                    "sale_price": {"description": ""},
                    "status": {"description": ""},
                },
            },
            indent=2,
        )
        + "\n",
    )
    return {
        "dir": directory,
        "db": db_path,
        "golds": golds_path,
        "control": control_path,
        "treatment": treatment_path,
        "spec": spec_dir,
        "workspace": workspace_dir,
    }


def answers(with_rule: bool) -> dict[str, str]:
    """The canned SQL for one arm, keyed by question id."""
    return {qid: (gold if with_rule else WITHOUT_RULE.get(qid, gold))
            for qid, _question, gold in QUESTIONS}


def _painter(out):
    """Return a colour function, but only when a person is watching it happen.

    Colour exists in `demo` for one reason: the recorded terminal demo in the
    README. Anything that reads this output as data gets exactly the plain
    text it got before: a pipe or a file (`sys.stdout.isatty()` is false), a
    test that passes its own `out`, and a terminal whose owner set `NO_COLOR`
    (the https://no-color.org convention).
    """
    live = (out is print and sys.stdout.isatty()
            and not os.environ.get("NO_COLOR"))
    if not live:
        return lambda text, code: text
    return lambda text, code: f"\033[{code}m{text}\033[0m"


def _format_cli_arg(value: str) -> str:
    """Format a copy-pasteable CLI path or URI across POSIX and Windows shells."""
    if os.name == "nt":
        if not value or any(ch in value for ch in ' \t\n\r"&|<>^()%!'):
            return '"' + value.replace('"', '\\"') + '"'
        return value
    return shlex.quote(value)


def run(out=print, workdir: str | pathlib.Path | None = None) -> int:
    """Build, score both arms, print the verdict. Returns an exit code."""
    from .ablate import ablate, safety
    from .backends_db import make_executor
    from .harness import evaluate

    paint = _painter(out)
    out(paint("contextlift demo", "1") + " - no key, no cloud, no network\n")
    out("  The model answers below are CANNED so this runs with nothing")
    out("  installed. The warehouse, the SQL execution, the paired test and")
    out("  the verdict are the real code.\n")

    demo_dir = (
        pathlib.Path(workdir).resolve()
        if workdir is not None
        else pathlib.Path(tempfile.gettempdir()) / "contextlift-demo"
    )
    bundle = prepare_demo_bundle(demo_dir)
    path = bundle["db"]
    executor = make_executor(str(path))
    out(f"  {len(ROWS)} order lines, {len(QUESTIONS)} questions")
    out("  the rule: " + paint(RULE, "33"))
    out("  nothing in the schema says it: a column called sale_price does")
    out("  not know which sales count.\n")

    reports = {}
    for label, with_rule in (("without the rule", False), ("with the rule", True)):
        written = answers(with_rule)
        rows = [(qid, question, gold, written[qid])
                for qid, question, gold in QUESTIONS]
        reports[label] = evaluate(executor, rows)
        report = reports[label]
        out(f"  {label:16s} "
            + paint(f"{report.execution.k} of {report.execution.n}", "1")
            + " right")

    comparison = ablate(reports["without the rule"], reports["with the rule"])
    low, high = comparison.lift_interval()
    out("")
    sure = safety(comparison)
    out("  lift "
        + paint(f"{comparison.lift * 100:+.1f} points", "1;32")
        + f" [{low * 100:+.1f}, {high * 100:+.1f}]")
    out("  safety "
        + paint(sure.word, "1;32" if sure.word == "SAFE" else "1;33")
        + f": {sure.fixed} fixed, {sure.broke} broke, of {sure.n}")
    out("")
    out("  Three questions moved. The other three never needed the rule,")
    out("  which is the point: a rule that helps everything is usually a")
    out("  rule that was already in the schema.")
    out("")
    out("  Two numbers, not one, and they answer different questions.")
    out("  The lift is a guess about questions nobody has asked yet, so")
    out("  on six questions no interval is narrow enough to prove much,")
    out("  and the real tool says so in a word instead of printing the")
    out("  number alone. The safety count is not a guess: nothing that")
    out("  was right without the rule became wrong with it. That stays")
    out("  true at any size.")
    out("")

    db_uri = _format_cli_arg(f"sqlite:///{path.resolve().as_posix()}")
    golds_arg = _format_cli_arg(bundle["golds"].resolve().as_posix() if os.name == "nt" else str(bundle["golds"]))
    spec_arg = _format_cli_arg(bundle["spec"].resolve().as_posix() if os.name == "nt" else str(bundle["spec"]))
    ctrl_arg = _format_cli_arg(bundle["control"].resolve().as_posix() if os.name == "nt" else str(bundle["control"]))
    treat_arg = _format_cli_arg(bundle["treatment"].resolve().as_posix() if os.name == "nt" else str(bundle["treatment"]))
    ws_arg = _format_cli_arg(bundle["workspace"].resolve().as_posix() if os.name == "nt" else str(bundle["workspace"]))

    is_tty = out is print and sys.stdout.isatty()
    out(f"  demo files written to {demo_dir}")
    out("  next, try these verbatim (no API key needed):")
    out("    " + paint("contextlift gate", "36")
        + f" --db {db_uri} --golds {golds_arg}")
    if is_tty:
        out("    " + paint("contextlift round", "36")
            + f" --db {db_uri} --golds {golds_arg} \\")
        out(f"      --spec {spec_arg} --predictions-control {ctrl_arg} \\")
        out(f"      --predictions-treatment {treat_arg} --target-lift 50 --yes --budget 1")
    else:
        out("    " + paint("contextlift round", "36")
            + f" --db {db_uri} --golds {golds_arg} --spec {spec_arg}"
            + f" --predictions-control {ctrl_arg} --predictions-treatment {treat_arg}"
            + " --target-lift 50 --yes --budget 1")
    out("    " + paint("contextlift", "36")
        + f" --workspace {ws_arg} next")
    return 0
