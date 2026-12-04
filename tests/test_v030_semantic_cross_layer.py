# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Offline tests for Phase 1.3: native dbt reader, Snowflake Semantic View reader,
and zero-LLM multi-source Cross-Layer Conflict Radar."""
from __future__ import annotations

import json
import sqlite3

from context_lift.cli import main
from context_lift.lint import REFUSE, lint_cross_layer
from context_lift.ossie import read_ossie
from context_lift.semantic import read_dbt, read_lookml, read_snowflake_semantic


def _make_dbt_project(root):
    models_dir = root / "models"
    tests_dir = root / "tests"
    models_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    (models_dir / "schema.yml").write_text(
        """\
version: 2
models:
  - name: fin_orders
    description: Core enterprise sales orders.
    columns:
      - name: order_id
        description: Primary key.
      - name: status
        description: Order lifecycle status.
        data_tests:
          - accepted_values:
              values: ['COMPLETE', 'RETURNED', 'CANCELLED']
      - name: region
        description: Sales region.
semantic_models:
  - name: orders_sm
    model: ref('fin_orders')
    entities:
      - name: customer
        type: foreign
        expr: customer_id
    dimensions:
      - name: region
        type: categorical
    measures:
      - name: net_rev_measure
        agg: sum
        expr: gross_amt - discount_amt
  - name: customers_sm
    model: ref('fin_customers')
    entities:
      - name: customer
        type: primary
        expr: customer_id
metrics:
  - name: net_revenue
    description: External completed net sales after discounts.
    type: simple
    type_params:
      measure: net_rev_measure
    filter: "status NOT IN ('CANCELLED', 'RETURNED')"
""",
        encoding="utf-8",
    )
    (tests_dir / "assert_positive_revenue.sql").write_text(
        "SELECT order_id FROM fin_orders WHERE gross_amt - discount_amt < 0\n",
        encoding="utf-8",
    )
    return root


def _make_snowflake_view(path):
    path.write_text(
        """\
name: finance_sv
description: Finance semantic view.
custom_instructions: Always exclude internal QA accounts.
tables:
  - name: orders
    base_table:
      database: PROD
      schema: FINANCE
      table: FIN_ORDERS
    primary_key:
      columns: [order_id]
    dimensions:
      - name: status
        expr: status
        description: Order status
        sample_values: ['COMPLETE', 'RETURNED', 'VOID']
    metrics:
      - name: net_revenue
        description: Gross revenue before returns.
        expr: SUM(gross_amt)
        filter: "status IN ('COMPLETE', 'RETURNED')"
  - name: customers
    base_table: PROD.FINANCE.FIN_CUSTOMERS
    dimensions:
      - name: segment
        expr: segment
        description: Account segment
relationships:
  - name: orders_to_customers
    left_table: orders
    right_table: customers
    relationship_type: many_to_one
    relationship_columns:
      - left_column: customer_id
        right_column: customer_id
verified_queries:
  - question: What is total net revenue?
    sql: "SELECT SUM(gross_amt) FROM PROD.FINANCE.FIN_ORDERS WHERE status IN ('COMPLETE', 'RETURNED')"
""",
        encoding="utf-8",
    )
    return path


def _make_ossie_file(path):
    path.write_text(
        json.dumps({
            "version": "0.1.1",
            "semantic_model": [{
                "name": "finance_ossie",
                "datasets": [{
                    "name": "fin_orders",
                    "source": "fin_orders",
                    "fields": [{"name": "status", "datatype": "STRING", "description": "Order status"}],
                }],
                "metrics": [{
                    "name": "net_revenue",
                    "description": "Ossie net revenue.",
                    "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(gross_amt - discount_amt)"}]},
                }],
            }],
        }),
        encoding="utf-8",
    )
    return path


def _make_lookml_dir(root):
    root.mkdir(parents=True)
    (root / "orders.view.lkml").write_text(
        """\
view: fin_orders {
  sql_table_name: fin_orders ;;
  measure: net_revenue {
    type: sum
    description: "LookML net revenue."
    sql: ${gross_amt} ;;
  }
}
""",
        encoding="utf-8",
    )
    return root


def test_read_dbt_yaml_and_manifest_json(tmp_path):
    dbt_dir = _make_dbt_project(tmp_path / "dbt_proj")
    m = read_dbt(dbt_dir)
    assert any(met.name == "net_revenue" and "gross_amt - discount_amt" in met.sql for met in m.metrics)
    assert m.accepted_values["fin_orders.status"] == ["COMPLETE", "RETURNED", "CANCELLED"]
    assert any(j.left == "fin_orders" and j.right == "fin_customers" for j in m.joins)
    assert len(m.verified_queries) == 1

    # Pure stdlib manifest.json path (zero PyYAML needed)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({
            "nodes": {
                "model.proj.fin_orders": {
                    "resource_type": "model",
                    "name": "fin_orders",
                    "schema": "finance",
                    "description": "Orders fact table",
                    "columns": {"status": {"description": "Order status", "data_type": "varchar"}},
                },
                "test.proj.av_status": {
                    "resource_type": "test",
                    "column_name": "status",
                    "depends_on": {"nodes": ["model.proj.fin_orders"]},
                    "test_metadata": {"name": "accepted_values", "kwargs": {"values": ["COMPLETE", "CANCELLED"]}},
                },
            },
            "semantic_models": {},
            "metrics": {
                "metric.proj.net_revenue": {
                    "name": "net_revenue",
                    "type": "derived",
                    "description": "Net revenue",
                    "type_params": {"expr": "SUM(gross_amt - discount_amt)"},
                }
            },
        }),
        encoding="utf-8",
    )
    mm = read_dbt(manifest)
    assert mm.accepted_values["finance.fin_orders.status"] == ["COMPLETE", "CANCELLED"]
    assert any(met.name == "net_revenue" for met in mm.metrics)


def test_read_snowflake_semantic_view(tmp_path):
    sf_path = _make_snowflake_view(tmp_path / "finance_sv.yaml")
    sv = read_snowflake_semantic(sf_path)
    assert sv.source == "Snowflake Semantic View: finance_sv"
    assert len(sv.metrics) == 1
    assert sv.metrics[0].name == "net_revenue"
    assert len(sv.joins) == 1
    assert "PROD.FINANCE.FIN_ORDERS.customer_id = PROD.FINANCE.FIN_CUSTOMERS.customer_id" in sv.joins[0].on
    assert len(sv.verified_queries) == 1
    assert sv.accepted_values["PROD.FINANCE.FIN_ORDERS.status"] == ["COMPLETE", "RETURNED", "VOID"]


def test_cross_layer_conflict_radar_catches_metric_and_enum_drift_zero_llm(tmp_path, capsys):
    dbt_dir = _make_dbt_project(tmp_path / "dbt_proj")
    sf_path = _make_snowflake_view(tmp_path / "sf.yaml")
    ossie_path = _make_ossie_file(tmp_path / "ossie.json")
    lookml_dir = _make_lookml_dir(tmp_path / "lookml_proj")

    rc = main([
        "lint",
        "--dbt", str(dbt_dir),
        "--snowflake-semantic", str(sf_path),
        "--ossie", str(ossie_path),
        "--lookml", str(lookml_dir),
        "--json",
    ])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["passed"] is False
    checks = {f["check"] for f in out["findings"]}
    assert "cross-layer metric conflict" in checks
    assert "cross-layer enum conflict" in checks
    metric_finding = next(f for f in out["findings"] if f["check"] == "cross-layer metric conflict")
    for layer in ("dbt", "lookml", "ossie", "snowflake-semantic"):
        assert layer in metric_finding["where"]


def test_dbt_accepted_values_verified_against_live_db(tmp_path):
    db = tmp_path / "live.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE fin_orders (order_id INT, status TEXT)")
    con.executemany("INSERT INTO fin_orders VALUES (?, ?)", [(1, "COMPLETE"), (2, "RETURNED")])
    con.commit()
    con.close()

    dbt_dir = _make_dbt_project(tmp_path / "dbt_proj")
    m = read_dbt(dbt_dir)
    report = lint_cross_layer([("dbt", m)], db=str(db))
    # 'CANCELLED' is declared in dbt accepted_values but absent from live SQLite rows!
    invalid_enums = [f for f in report.findings if f.check == "invalid enum literal"]
    assert any("CANCELLED" in f.detail for f in invalid_enums)
    assert not report.passed


def test_lint_cli_spec_plus_dbt_plus_db_detects_cross_layer_conflict(tmp_path: pathlib.Path, capsys):
    import sqlite3

    db_path = tmp_path / "fin.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE subscriptions (id INT, status TEXT, mrr_usd REAL)")
    con.executemany(
        "INSERT INTO subscriptions VALUES (?, ?, ?)",
        [(1, "ACTIVE", 100.0), (2, "TRIAL", 50.0)],
    )
    con.commit()
    con.close()

    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "rules" / "00-finance.md").write_text(
        '- "Active ARR" -> SUM(subscriptions.mrr_usd) * 12 WHERE subscriptions.status = \'ACTIVE\'\n',
        encoding="utf-8",
    )
    (spec_dir / "schema" / "subscriptions.json").write_text(
        json.dumps({"columns": {"id": "", "status": "", "mrr_usd": ""}}),
        encoding="utf-8",
    )

    dbt_target = tmp_path / "dbt_proj" / "target"
    dbt_target.mkdir(parents=True)
    (dbt_target / "manifest.json").write_text(
        json.dumps({
            "nodes": {},
            "metrics": {
                "metric.fin.active_arr": {
                    "name": "Active ARR",
                    "filter": "subscriptions.status IN ('ACTIVE', 'TRIAL')",
                    "type_params": {"expr": "SUM(subscriptions.mrr_usd) * 12"},
                }
            },
        }),
        encoding="utf-8",
    )

    rc = main([
        "lint",
        "--spec", str(spec_dir),
        "--dbt", str(tmp_path / "dbt_proj"),
        "--db", str(db_path),
        "--json",
    ])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
    assert any(f["check"] == "cross-layer metric conflict" for f in payload["findings"])
