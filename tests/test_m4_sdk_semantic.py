# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Tests for Milestone 4 Item 3: SDK extensibility, drift, LookML semantic,
doctor extras, and export/YAML safety (SA-08, SA-11, F-13, F-19).
"""
from __future__ import annotations

import json
import sqlite3
import sys

import pytest

from context_lift.doctor import EXTRAS, extras_for_module, missing_extra_message, preflight
from context_lift.drift import TYPE_CHANGED, build_manifest, compare as drift_compare, live_shapes, to_regate
from context_lift.executor import SQLiteExecutor
from context_lift.export import build_arms, read_spec, safe_load_yaml
from context_lift.runners import (
    REFUSED,
    Arm,
    CommandRunner,
    CostSheet,
    Prediction,
    Runner,
    Term,
    parse_agent_response,
)
from context_lift.runners.ca_api import CaApiRunner, parse_stream
from context_lift.runners.csv_files import CsvRunner


# ===========================================================================
# 1. Runners: @runtime_checkable, multi-turn/MCP JSON contract, refusal
# ===========================================================================

def test_runner_protocol_is_runtime_checkable():
    class CustomAgent:
        name = "custom"

        def cost_sheet(self, n_questions: int, n_arms: int, k: int) -> CostSheet:
            return CostSheet(calls=n_questions * n_arms * k, minutes_at_quota=0.0,
                             usd_estimate=None, basis="custom")

        def answer(self, question_id: str, question: str, arm: Arm) -> Prediction:
            return Prediction(question_id=question_id, arm_id=arm.arm_id, pred_sql="SELECT 1")

    class Incomplete:
        name = "broken"

    assert isinstance(CustomAgent(), Runner)
    assert isinstance(CaApiRunner(project="p"), Runner)
    assert isinstance(CsvRunner(), Runner)
    assert isinstance(CommandRunner([sys.executable, "-c", "pass"]), Runner)
    assert not isinstance(Incomplete(), Runner)


def test_parse_agent_response_multi_turn_mcp_and_legacy_contracts():
    # Extended multi-turn / MCP JSON contract
    mcp_raw = json.dumps({
        "sql": "```sql\nSELECT COUNT(*) FROM orders\n```",
        "table": "orders",
        "tables": ["orders", "users"],
        "turns": 4,
        "tool_calls": [
            {"name": "list_tables", "args": {}},
            {"name": "describe_table", "args": {"table": "orders"}},
            "run_preview",
        ],
        "clarification_asked": False,
        "cost_usd": 0.0175,
        "retries": 1,
        "citations": ["term:revenue"],
        "note": "checked schema before writing SQL",
    })
    pred = parse_agent_response(mcp_raw, "q1", "arm0")
    assert pred.pred_sql == "SELECT COUNT(*) FROM orders"
    assert pred.tables_resolved == ["orders", "users"]
    assert pred.turns == 4
    assert pred.tool_calls == [
        {"name": "list_tables", "args": {}},
        {"name": "describe_table", "args": {"table": "orders"}},
        {"name": "run_preview"},
    ]
    assert pred.clarification_asked is False
    assert pred.cost_usd == pytest.approx(0.0175)
    assert pred.retries == 1
    assert pred.citations == ["term:revenue"]
    assert pred.note == "checked schema before writing SQL"
    assert pred.error_class is None
    assert not pred.is_refusal

    # Backward-compatible legacy {sql, table} JSON
    legacy = parse_agent_response(json.dumps({"sql": "SELECT 1", "table": "orders"}), "q2", "arm0")
    assert legacy.pred_sql == "SELECT 1"
    assert legacy.tables_resolved == ["orders"]
    assert legacy.turns == 0
    assert legacy.tool_calls == []
    assert legacy.clarification_asked is False
    assert legacy.cost_usd is None
    assert legacy.error_class is None

    # Backward-compatible bare SQL stdout
    bare = parse_agent_response("SELECT 42", "q3", "arm0")
    assert bare.pred_sql == "SELECT 42"
    assert bare.error_class is None


@pytest.mark.parametrize("payload", [
    json.dumps({"sql": None, "refused": True, "note": "ambiguous metric"}),
    json.dumps({"sql": "", "abstained": True}),
    json.dumps({"sql": None, "clarification_asked": True, "turns": 2}),
    json.dumps({"sql": None, "error_class": "REFUSED"}),
    json.dumps({"sql": None, "error_class": "refused"}),
    json.dumps({"sql": None}),
    "",
])
def test_parse_agent_response_refusal_contract(payload):
    pred = parse_agent_response(payload, "q1", "arm0")
    assert pred.pred_sql is None
    assert pred.error_class == REFUSED
    assert pred.is_refusal is True


def test_parse_agent_response_lookup_is_not_refusal():
    pred = parse_agent_response(
        json.dumps({"sql": None, "matched_example": "monthly revenue"}), "q1", "arm0"
    )
    assert pred.is_lookup is True
    assert pred.is_refusal is False
    assert pred.error_class is None


def test_command_runner_executes_multi_turn_agent_without_shell(tmp_path):
    script = tmp_path / "agent.py"
    script.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        "assert 'gold_sql' not in req\n"
        "if 'ambiguous' in req['question']:\n"
        "    print(json.dumps({'sql': None, 'refused': True, 'turns': 2, "
        "'clarification_asked': True, 'cost_usd': 0.005, 'note': 'needs scope'}))\n"
        "else:\n"
        "    print(json.dumps({'sql': 'SELECT 1', 'table': req['tables'][0], "
        "'turns': 3, 'tool_calls': [{'name': 'inspect'}], 'cost_usd': 0.012}))\n",
        encoding="utf-8",
    )
    runner = CommandRunner([sys.executable, str(script)], timeout=10.0)
    arm = Arm(label="t", tables=["orders"], terms=[Term("revenue", "net sales")])

    ok = runner.answer("q1", "total revenue?", arm)
    assert ok.pred_sql == "SELECT 1"
    assert ok.tables_resolved == ["orders"]
    assert ok.turns == 3
    assert ok.tool_calls == [{"name": "inspect"}]
    assert ok.cost_usd == pytest.approx(0.012)
    assert ok.error_class is None

    refused = runner.answer("q2", "ambiguous question?", arm)
    assert refused.pred_sql is None
    assert refused.error_class == REFUSED
    assert refused.is_refusal is True
    assert refused.clarification_asked is True
    assert refused.turns == 2
    assert refused.note == "needs scope"

    assert runner.usage["calls"] == 2
    assert runner.usage["refusals"] == 1
    assert runner.usage["total_turns"] == 5
    assert runner.usage["total_tool_calls"] == 1
    assert runner.usage["total_cost_usd"] == pytest.approx(0.017)

    sheet = runner.cost_sheet(10, 2, 3)
    assert sheet.calls == 60
    assert sheet.usd_estimate is None


def test_command_runner_separates_failure_and_timeout_from_refusal():
    failing = CommandRunner([sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(2)"])
    arm = Arm(label="t", tables=["orders"])
    res_fail = failing.answer("q1", "?", arm)
    assert res_fail.pred_sql is None
    assert res_fail.error_class == "runner_error"
    assert not res_fail.is_refusal
    assert "boom" in res_fail.note
    assert failing.usage["failures"] == 1

    slow = CommandRunner([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.1)
    res_to = slow.answer("q2", "?", arm)
    assert res_to.pred_sql is None
    assert res_to.error_class == "timeout"
    assert not res_to.is_refusal
    assert slow.usage["timeouts"] == 1

    with pytest.raises(ValueError, match="empty"):
        CommandRunner("")


def test_ca_api_parse_stream_sets_clarification_asked_on_followup():
    messages = [
        {"system_message": {"text": {"parts": ["Which region?"], "text_type": 4}}},
    ]
    pred = parse_stream(messages, "q1", "arm0")
    assert pred.clarification_asked is True
    assert pred.error_class == "no_sql_in_answer"


# ===========================================================================
# 2. Export & YAML safety: 1-part / 2-part tables + unquoted `on:` safety
# ===========================================================================

def test_export_supports_one_and_two_part_table_names(tmp_path):
    pytest.importorskip("yaml")
    root = tmp_path / "spec"
    (root / "schema").mkdir(parents=True)
    (root / "authored").mkdir()
    (root / "rules").mkdir()

    (root / "schema" / "orders.yaml").write_text(
        "description: Orders table.\ncolumns:\n  no: Order sequence number.\n",
        encoding="utf-8",
    )
    (root / "schema" / "finance.users.yaml").write_text(
        "description: Users table.\ncolumns:\n  id: User ID.\n",
        encoding="utf-8",
    )
    (root / "authored" / "orders.yaml").write_text(
        "description: Authored orders description.\n",
        encoding="utf-8",
    )
    (root / "rules" / "00-core.md").write_text("Exclude test rows.\n", encoding="utf-8")
    (root / "relationships.yaml").write_text(
        "- left: orders\n"
        "  right: finance.users\n"
        "  on: orders.user_id = finance.users.id\n"
        "  relationship: many_to_one\n",
        encoding="utf-8",
    )

    spec = read_spec(root)
    assert spec.tables == ["finance.users", "orders"]
    # Column key `no:` must NOT coerce to Python False!
    assert "no" in spec.schemas["orders"].columns
    # Unquoted `on:` in relationships.yaml must stay string "on", never Python True!
    assert spec.relationships[0]["on"] == "orders.user_id = finance.users.id"
    assert True not in spec.relationships[0]

    control, treatment = build_arms(spec)
    assert control.tables == ["finance.users", "orders"]
    assert treatment.table_descriptions["orders"] == "Authored orders description."
    assert len(treatment.relationships) == 1
    assert treatment.relationships[0]["on"] == "orders.user_id = finance.users.id"
    # Arm.arm_id hashes cleanly without TypeError on sort_keys=True
    assert len(control.arm_id) == 12
    assert len(treatment.arm_id) == 12
    assert control.arm_id != treatment.arm_id


def test_yaml12_safe_loader_preserves_on_off_yes_no_and_norway():
    pytest.importorskip("yaml")
    doc = (
        "on: orders.user_id = users.id\n"
        "off: disabled_mode\n"
        "yes: affirmative\n"
        "no: Norway\n"
        "country: NO\n"
        "flag_true: true\n"
        "flag_false: false\n"
    )
    parsed = safe_load_yaml(doc)
    assert parsed["on"] == "orders.user_id = users.id"
    assert parsed["off"] == "disabled_mode"
    assert parsed["yes"] == "affirmative"
    assert parsed["no"] == "Norway"
    assert parsed["country"] == "NO"
    assert parsed["flag_true"] is True
    assert parsed["flag_false"] is False


def test_arm_id_survives_programmatic_boolean_key_in_relationships():
    arm = Arm(
        label="defensive",
        tables=["orders", "users"],
        relationships=[{"left": "orders", "right": "users", True: "orders.uid = users.id"}],
    )
    assert len(arm.arm_id) == 12


def test_ossie_yaml_uses_safe_yaml12_loader(tmp_path):
    pytest.importorskip("yaml")
    from context_lift.ossie import read_ossie

    doc = (
        'version: "0.2.0.dev0"\n'
        "semantic_model:\n"
        "  - name: nordic\n"
        "    datasets:\n"
        "      - name: orders\n"
        "        source: orders\n"
        "        fields:\n"
        "          - name: no\n"
        "            description: Order number\n"
        "            ai_context:\n"
        "              synonyms: [NO, on]\n"
    )
    path = tmp_path / "model.yaml"
    path.write_text(doc, encoding="utf-8")
    model = read_ossie(path)
    assert [d.name for d in model.dimensions] == ["no"]
    assert model.synonyms["no"] == ["NO", "on"]


# ===========================================================================
# 3. Drift: column.data_type fix so TYPE_CHANGED actually fires on live DBs
# ===========================================================================

def test_drift_live_shapes_detects_type_changed_on_real_database(tmp_path):
    class _Gold:
        def __init__(self, gid: str, sql: str):
            self.id = gid
            self.gold_sql = sql

    db = tmp_path / "warehouse.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (id INTEGER, amount REAL)")
    con.commit()
    con.close()

    executor = SQLiteExecutor(str(db))
    shapes_before = live_shapes(executor)
    assert dict(shapes_before("orders").columns) == {"id": "INTEGER", "amount": "REAL"}

    golds = [_Gold("g1", "SELECT SUM(amount) FROM orders")]
    manifest = build_manifest(golds, shapes_before)

    # Change `amount` column type from REAL to TEXT
    con = sqlite3.connect(db)
    con.executescript(
        "DROP TABLE orders;\n"
        "CREATE TABLE orders (id INTEGER, amount TEXT);\n"
    )
    con.commit()
    con.close()

    drifts, unchanged, _ = drift_compare(manifest, live_shapes(SQLiteExecutor(str(db))))
    assert [d.category for d in drifts] == [TYPE_CHANGED]
    assert "amount: REAL -> TEXT" in drifts[0].detail
    assert to_regate(drifts) == ["g1"]
    assert unchanged == []


def test_drift_live_shapes_dispatches_on_dialect_without_sqlite_sql_on_custom(monkeypatch):
    from context_lift import backends_db

    executed: list[str] = []

    class _CustomExecutor:
        kind = "postgres"

        def execute(self, sql: str):
            executed.append(sql)
            raise AssertionError("should not run sqlite_master on custom dialect")

    monkeypatch.setattr(
        backends_db,
        "describe_tables",
        lambda ex, tables=None, datasets=None: [
            backends_db.TableInfo(
                name="orders",
                qualified="public.orders",
                columns=(backends_db.ColumnInfo("amount", "NUMERIC"),),
            )
        ],
    )
    shapes = live_shapes(_CustomExecutor())
    assert executed == []
    assert dict(shapes("orders").columns) == {"amount": "NUMERIC"}
    assert any("VIEW_REDEFINED" in s for s in shapes.skipped)


# ===========================================================================
# 4. Semantic LookML: dimension_group, filters, hidden, Liquid, +view/extends, aliases
# ===========================================================================

def test_lookml_dimension_group_time_and_duration_and_hidden(tmp_path):
    pytest.importorskip("lkml")
    from context_lift.semantic import read_lookml

    (tmp_path / "orders.view.lkml").write_text(
        """
        view: orders {
          sql_table_name: shop.orders ;;

          dimension_group: created {
            type: time
            description: "Order creation timestamp"
            timeframes: [raw, date, week, month, quarter, year]
            sql: ${TABLE}.created_at ;;
          }

          dimension_group: updated {
            type: time
            sql: ${TABLE}.updated_at ;;
          }

          dimension_group: fulfillment {
            type: duration
            description: "Time to ship"
            intervals: [hour, day]
            sql_start: ${TABLE}.created_at ;;
            sql_end: ${TABLE}.shipped_at ;;
          }

          dimension_group: secret_ts {
            type: time
            hidden: yes
            timeframes: [date]
            sql: ${TABLE}.secret_at ;;
          }

          measure: hidden_rev {
            type: sum
            hidden: yes
            sql: ${TABLE}.internal_rev ;;
          }

          measure: visible_rev {
            type: sum
            description: "Visible revenue"
            sql: ${TABLE}.sale_price ;;
          }
        }
        """,
        encoding="utf-8",
    )
    model = read_lookml(tmp_path)
    dim_by_name = {d.name: d for d in model.dimensions}

    for tf in ("raw", "date", "week", "month", "quarter", "year"):
        key = f"created_{tf}"
        assert key in dim_by_name
        assert dim_by_name[key].sql == "created_at"
        assert dim_by_name[key].source_table == "shop.orders"
        assert "Order creation timestamp" in dim_by_name[key].description

    # Default timeframes when omitted
    assert "updated_date" in dim_by_name and "updated_year" in dim_by_name

    # Duration intervals
    assert "hours_fulfillment" in dim_by_name
    assert "days_fulfillment" in dim_by_name
    assert "created_at to shipped_at" == dim_by_name["days_fulfillment"].sql

    # Hidden dimension_group and hidden measure excluded
    assert "secret_ts_date" not in dim_by_name
    metric_names = [m.name for m in model.metrics]
    assert "hidden_rev" not in metric_names
    assert metric_names == ["visible_rev"]


def test_lookml_sql_always_where_always_filter_and_aliased_joins(tmp_path):
    pytest.importorskip("lkml")
    from context_lift.semantic import read_lookml

    (tmp_path / "views.lkml").write_text(
        """
        view: orders {
          sql_table_name: shop.orders ;;
          dimension: id { primary_key: yes type: number sql: ${TABLE}.id ;; }
        }
        view: users {
          sql_table_name: shop.users ;;
          dimension: id { primary_key: yes type: number sql: ${TABLE}.id ;; }
        }
        """,
        encoding="utf-8",
    )
    (tmp_path / "shop.model.lkml").write_text(
        """
        explore: recent_orders {
          from: orders
          sql_always_where: ${recent_orders.status} != 'Cancelled' ;;
          always_filter: {
            filters: [recent_orders.created_date: "30 days"]
          }
          join: billing_user {
            from: users
            relationship: many_to_one
            sql_on: ${recent_orders.user_id} = ${billing_user.id} ;;
          }
        }
        """,
        encoding="utf-8",
    )

    model = read_lookml(tmp_path)
    joined_rules = "\n".join(model.instructions)
    assert "recent_orders.status != 'Cancelled'" in joined_rules
    assert 'recent_orders.created_date is "30 days"' in joined_rules

    assert len(model.joins) == 1
    jp = model.joins[0]
    assert jp.left == "shop.orders"
    assert jp.left_alias == "recent_orders"
    assert jp.right == "shop.users"
    assert jp.right_alias == "billing_user"
    assert jp.on == "recent_orders.user_id = billing_user.id"

    ctx = model.to_context()
    assert "# Rules" in ctx
    assert "shop.orders (as recent_orders) to shop.users (as billing_user)" in ctx


def test_lookml_strips_raw_liquid_templates(tmp_path):
    pytest.importorskip("lkml")
    from context_lift.semantic import read_lookml

    (tmp_path / "v.view.lkml").write_text(
        """
        view: sales {
          sql_table_name: shop.sales ;;
          dimension: region_code {
            type: string
            description: "Code for {{ _view._name }}"
            sql: {% if _user_attributes['region'] == 'US' %} ${TABLE}.us_code {% else %} ${TABLE}.global_code {% endif %} ;;
          }
          measure: filtered_rev {
            type: sum
            description: "Revenue"
            sql: {% condition date_filter %} ${TABLE}.created_at {% endcondition %} ${TABLE}.amount ;;
          }
        }
        """,
        encoding="utf-8",
    )
    model = read_lookml(tmp_path)
    dim = next(d for d in model.dimensions if d.name == "region_code")
    met = next(m for m in model.metrics if m.name == "filtered_rev")

    for text in (dim.sql, dim.description, met.sql, model.to_context()):
        assert "{%" not in text
        assert "%}" not in text
        assert "{{" not in text
        assert "}}" not in text
    assert "us_code" in dim.sql and "global_code" in dim.sql
    assert "amount" in met.sql


def test_lookml_merges_view_refinements_and_extends_across_files(tmp_path):
    pytest.importorskip("lkml")
    from context_lift.semantic import read_lookml

    # Deliberately name child and refinement files alphabetically BEFORE base!
    (tmp_path / "00_child.view.lkml").write_text(
        """
        view: child_orders {
          extends: [base_orders]
          measure: child_metric {
            type: average
            description: "Average order value"
            sql: ${TABLE}.amount ;;
          }
          measure: base_rev {
            description: "Overridden child revenue description"
          }
        }
        """,
        encoding="utf-8",
    )
    (tmp_path / "01_refine.view.lkml").write_text(
        """
        view: +base_orders {
          dimension: refined_channel {
            type: string
            description: "Sales channel added by refinement"
            sql: ${TABLE}.channel ;;
          }
          dimension: deprecated_col {
            hidden: yes
          }
        }
        """,
        encoding="utf-8",
    )
    (tmp_path / "99_base.view.lkml").write_text(
        """
        view: base_orders {
          sql_table_name: shop.orders ;;
          dimension: id {
            primary_key: yes
            type: number
            sql: ${TABLE}.id ;;
          }
          dimension: deprecated_col {
            type: string
            sql: ${TABLE}.old_col ;;
          }
          measure: base_rev {
            type: sum
            description: "Base revenue"
            sql: ${TABLE}.amount ;;
          }
          measure: order_count {
            type: count
          }
        }
        """,
        encoding="utf-8",
    )

    model = read_lookml(tmp_path)
    # Both refinement and extends resolved cleanly -> zero unresolved warnings!
    assert model.unresolved == {}

    # Refined base view inherited sql_table_name, gained refined_channel, hid deprecated_col
    dims = [(d.source_table, d.name) for d in model.dimensions]
    assert ("shop.orders", "refined_channel") in dims
    assert all(name != "deprecated_col" for _, name in dims)

    # Child inherited base_orders' sql_table_name, primary key (for COUNT(id)),
    # refined_channel, base_rev (with type: sum + overridden description), and child_metric!
    child_metrics = [m for m in model.metrics if m.name == "child_metric"]
    assert len(child_metrics) == 1
    assert child_metrics[0].source_table == "shop.orders"
    assert child_metrics[0].sql == "AVG(amount)"

    base_rev_entries = [m for m in model.metrics if m.name == "base_rev"]
    assert len(base_rev_entries) == 2
    descs = {m.description for m in base_rev_entries}
    assert descs == {"Base revenue", "Overridden child revenue description"}
    # Child's override preserved inherited type: sum and sql: amount!
    assert all(m.sql == "SUM(amount)" for m in base_rev_entries)

    counts = [m for m in model.metrics if m.name == "order_count"]
    assert len(counts) == 2
    assert all(m.sql == "COUNT(id)" for m in counts)


# ===========================================================================
# 5. Doctor: EXTRAS includes duckdb and yaml
# ===========================================================================

def test_doctor_extras_include_duckdb_and_yaml_without_false_bug_message():
    assert "duckdb" in EXTRAS
    assert "yaml" in EXTRAS
    assert extras_for_module("duckdb") == [("duckdb", EXTRAS["duckdb"][1])]
    assert extras_for_module("yaml") == [("yaml", EXTRAS["yaml"][1])]

    for mod, extra in (("duckdb", "duckdb"), ("yaml", "yaml")):
        msg = missing_extra_message(ModuleNotFoundError(f"No module named {mod!r}", name=mod))
        assert f"[{extra}]" in msg
        assert "bug in contextlift" not in msg

    # Offline local extras do not demand Google Cloud ADC credentials in preflight
    results = preflight(
        needs=("duckdb", "yaml"),
        can_import=lambda m: True,
        have_credentials=lambda: None,
        environ={},
    )
    assert all(r.ok for r in results)
    assert not any(r.name == "credentials" for r in results)


def test_lookml_extension_required_and_cyclic_extends_and_explore_refinement(tmp_path):
    pytest.importorskip("lkml")
    from context_lift.semantic import read_lookml

    (tmp_path / "model.lkml").write_text(
        """
        view: abstract_base {
          extension: required
          dimension: tenant_id { type: string description: "Tenant" sql: ${TABLE}.tenant_id ;; }
        }
        view: concrete_child {
          extends: [abstract_base]
          sql_table_name: shop.concrete ;;
          measure: cnt { type: count }
        }
        view: cycle_a {
          extends: [cycle_b]
          measure: ma { type: count }
        }
        view: cycle_b {
          extends: [cycle_a]
          measure: mb { type: count }
        }
        explore: concrete_child {
          join: users { relationship: many_to_one sql_on: ${concrete_child.uid} = ${users.id} ;; }
        }
        explore: +concrete_child {
          sql_always_where: ${concrete_child.tenant_id} IS NOT NULL ;;
        }
        """,
        encoding="utf-8",
    )
    model = read_lookml(tmp_path)
    # abstract_base is not emitted standalone, only inherited by concrete_child
    tenant_dims = [d for d in model.dimensions if d.name == "tenant_id"]
    assert len(tenant_dims) == 1
    assert tenant_dims[0].source_table == "shop.concrete"
    # Cyclic extends terminates cleanly without RecursionError
    assert {m.name for m in model.metrics} >= {"cnt", "ma", "mb"}
    # Explore refinement merged sql_always_where onto concrete_child
    assert any("tenant_id IS NOT NULL" in rule for rule in model.instructions)


def test_export_rejects_empty_segment_table_names(tmp_path):
    pytest.importorskip("yaml")
    for bad in ("p..orders.yaml", ".orders.yaml", "orders..yaml"):
        root = tmp_path / bad.replace(".", "_")
        (root / "schema").mkdir(parents=True)
        (root / "schema" / bad).write_text("description: x\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            read_spec(root)


def test_command_runner_does_not_invoke_shell(tmp_path):
    marker = tmp_path / "pwned.txt"
    # With shell=False, shlex passes `; touch ...` as literal args to python -c,
    # never executing a second shell command.
    cmd = f"{sys.executable} -c 'print(1)' ; touch {marker}"
    runner = CommandRunner(cmd, timeout=5.0)
    pred = runner.answer("q1", "?", Arm(label="t", tables=["orders"]))
    assert not marker.exists()
    # python -c ran only `print(1)` with extra unused argv tokens (never invoked touch)
    assert pred.pred_sql == "1"

