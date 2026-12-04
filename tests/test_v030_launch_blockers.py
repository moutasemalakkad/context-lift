# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Regression tests for the 6 v0.3.0 pre-sign-off launch blockers."""
from __future__ import annotations

import csv
import importlib.util
import json
import pathlib
import re
import sqlite3
import subprocess
import sys

import pytest

from context_lift.attest import build_attestation, certification_status, write_attestation
from context_lift.cli import _build_parser, main
from context_lift.compiler import compile_spec
from context_lift.export import build_arms, read_spec
from context_lift.mcp_server import CertifiedContextMCPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _make_sqlite_warehouse(path: pathlib.Path) -> pathlib.Path:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT, amount REAL)")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, country TEXT)")
    conn.executemany(
        "INSERT INTO orders (id, status, amount) VALUES (?, ?, ?)",
        [(1, "active", 100.0), (2, "active", 250.0), (3, "cancelled", 50.0)],
    )
    conn.executemany(
        "INSERT INTO users (id, country) VALUES (?, ?)",
        [(1, "US"), (2, "CA")],
    )
    conn.commit()
    conn.close()
    return path


def _make_spec_dir(root: pathlib.Path) -> pathlib.Path:
    spec_dir = root / "spec"
    (spec_dir / "rules").mkdir(parents=True, exist_ok=True)
    (spec_dir / "schema").mkdir(parents=True, exist_ok=True)
    (spec_dir / "rules" / "00-definitions.md").write_text(
        '- "Active revenue" -> On `orders` (`status = \'active\'`): `SUM(amount)`.\n',
        encoding="utf-8",
    )
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps(
            {
                "description": "Customer orders",
                "columns": {
                    "id": {"description": "Order ID"},
                    "status": {"description": "Order status"},
                    "amount": {"description": "Order amount"},
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return spec_dir


def _write_csv(path: pathlib.Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)


def test_serve_mcp_works_with_active_workspace_from_init(tmp_path):
    """Blocker 1.1: `serve-mcp` must not crash when contextlift.yaml activates workspace."""
    db_path = _make_sqlite_warehouse(tmp_path / "warehouse.sqlite")
    rc = main(["init", "--dir", str(tmp_path), "--db", str(db_path)])
    assert rc == 0
    assert "workspace: .contextlift" in (tmp_path / "contextlift.yaml").read_text(encoding="utf-8")

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_attestation_status", "arguments": {}},
        },
    ]
    payload = "".join(json.dumps(r) + "\n" for r in reqs).encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "context_lift", "serve-mcp", "--spec", "spec/"],
        cwd=str(tmp_path),
        input=payload,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    lines = [
        json.loads(line)
        for line in proc.stdout.decode("utf-8").splitlines()
        if line.strip()
    ]
    assert [m["id"] for m in lines] == [1, 2, 3]
    assert lines[0]["result"]["serverInfo"]["name"] == "contextlift-mcp"
    assert len(lines[1]["result"]["tools"]) == 6
    status = lines[2]["result"]["structuredContent"]
    assert status["has_attestation"] is False
    assert status["certified"] is False
    assert status["certification_reason"] == "no attestation provided"


def test_round_attestation_arm_binding_and_one_char_tamper(tmp_path):
    """Blocker 1.2: round -> serve-mcp matches arm & spec hash; 1-char edit flips to False."""
    db_path = _make_sqlite_warehouse(tmp_path / "warehouse.sqlite")
    spec_dir = _make_spec_dir(tmp_path)

    golds_rows = []
    ctrl_rows = []
    treat_rows = []
    # 30 questions -> ~9 holdout questions; 0% -> 100% gives REAL GAIN (p < 0.01)
    for i in range(1, 31):
        qid = f"q{i:02d}"
        gold_sql = f"SELECT SUM(amount) + {i - 1} AS rev FROM orders WHERE status = 'active'"
        treat_sql = f"SELECT SUM(o.amount) + {i - 1} AS active_rev FROM orders AS o WHERE o.status = 'active'"
        wrong_sql = f"SELECT SUM(amount) + {i - 1} AS rev FROM orders"
        golds_rows.append({"id": qid, "question": f"Active revenue variant {i}?", "gold_sql": gold_sql})
        ctrl_rows.append({"id": qid, "question": f"Active revenue variant {i}?", "gold_sql": gold_sql, "pred_sql": wrong_sql})
        treat_rows.append({"id": qid, "question": f"Active revenue variant {i}?", "gold_sql": gold_sql, "pred_sql": treat_sql})

    golds_csv = tmp_path / "golds.csv"
    ctrl_csv = tmp_path / "ctrl.csv"
    treat_csv = tmp_path / "treat.csv"
    _write_csv(golds_csv, ["id", "question", "gold_sql"], golds_rows)
    _write_csv(ctrl_csv, ["id", "question", "gold_sql", "pred_sql"], ctrl_rows)
    _write_csv(treat_csv, ["id", "question", "gold_sql", "pred_sql"], treat_rows)

    att_path = tmp_path / "att.json"
    out_path = tmp_path / "round.json"
    ws_dir = tmp_path / ".contextlift"
    rc = main([
        "--workspace", str(ws_dir),
        "round",
        "--db", str(db_path),
        "--spec", str(spec_dir),
        "--golds", str(golds_csv),
        "--predictions-control", str(ctrl_csv),
        "--predictions-treatment", str(treat_csv),
        "--target-lift", "50",
        "--yes",
        "--out", str(out_path),
        "--attestation-out", str(att_path),
    ])
    assert rc == 0
    assert att_path.is_file()

    spec = read_spec(spec_dir)
    # Unsigned attestation proves local SHA-256 integrity only, NOT signed certification.
    srv_unsigned = CertifiedContextMCPServer(spec, attestation_path=att_path)
    st_unsigned = srv_unsigned.call_tool("get_attestation_status")
    assert st_unsigned["local_integrity_ok"] is True
    assert st_unsigned["signed"] is False
    assert st_unsigned["certified"] is False
    assert "unsigned" in st_unsigned["certification_reason"]

    # Now produce a HMAC-SHA256 signed attestation and verify full certification.
    signed_att = tmp_path / "att_signed.json"
    ws_signed = tmp_path / ".contextlift_signed"
    rc_signed = main([
        "--workspace", str(ws_signed),
        "round",
        "--db", str(db_path),
        "--spec", str(spec_dir),
        "--golds", str(golds_csv),
        "--predictions-control", str(ctrl_csv),
        "--predictions-treatment", str(treat_csv),
        "--target-lift", "50",
        "--yes",
        "--out", str(tmp_path / "round_signed.json"),
        "--attestation-out", str(signed_att),
        "--sign-key", "test-ci-key",
    ])
    assert rc_signed == 0
    srv = CertifiedContextMCPServer(spec, attestation_path=signed_att, sign_key="test-ci-key")
    status = srv.call_tool("get_attestation_status")
    assert status["attestation_verified"] is True
    assert status["signed"] is True
    assert status["attestation_arm_matches"] is True
    assert status["spec_sha256"] == status["attested_spec_sha256"]
    assert status["verdict"] == "REAL GAIN"
    assert status["certified"] is True
    assert status["certification_reason"] == "certified"

    # Compile with signed matching REAL GAIN attestation -> certified
    rendered_ok, meta_ok = compile_spec(
        spec, "snowflake-yaml", attestation=signed_att, sign_key="test-ci-key",
    )
    assert meta_ok["certified"] is True
    assert meta_ok["signed"] is True
    assert meta_ok["attestation_arm_matches"] is True
    assert "Certified contextlift arm " in rendered_ok
    assert "certified=YES" in rendered_ok

    # Edit ONE character in spec/rules/00-definitions.md -> arm_matches MUST flip False
    rule_file = spec_dir / "rules" / "00-definitions.md"
    rule_file.write_text(rule_file.read_text(encoding="utf-8") + " ", encoding="utf-8")
    spec_mutated = read_spec(spec_dir)
    srv_mut = CertifiedContextMCPServer(spec_mutated, attestation_path=signed_att, sign_key="test-ci-key")
    status_mut = srv_mut.call_tool("get_attestation_status")
    assert status_mut["attestation_verified"] is True
    assert status_mut["attestation_arm_matches"] is False
    assert status_mut["spec_sha256"] != status_mut["attested_spec_sha256"]
    assert status_mut["certified"] is False
    assert "modified" in status_mut["certification_reason"]

    rendered_mut, meta_mut = compile_spec(
        spec_mutated, "snowflake-yaml", attestation=signed_att, sign_key="test-ci-key",
    )
    assert meta_mut["certified"] is False
    assert "Certified contextlift arm " not in rendered_mut
    assert "UNVERIFIED contextlift arm " in rendered_mut


def test_lint_accepts_db_role_and_action_yml_flags_are_all_valid(tmp_path, capsys):
    """Blocker 1.3: `lint --db-role` works and every flag in action.yml exists."""
    db_path = _make_sqlite_warehouse(tmp_path / "warehouse.sqlite")
    spec_dir = _make_spec_dir(tmp_path)

    rc = main([
        "lint",
        "--spec", str(spec_dir),
        "--db", str(db_path),
        "--db-role", "readonly_role",
        "--json",
    ])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["passed"] is True

    # Also verify `init` -> `lint` works cleanly before golds.csv exists on disk
    init_dir = tmp_path / "fresh_init"
    init_dir.mkdir()
    assert main(["init", "--dir", str(init_dir), "--db", str(db_path)]) == 0
    capsys.readouterr()
    lint_proc = subprocess.run(
        [sys.executable, "-m", "context_lift", "lint", "--spec", "spec/", "--db", str(db_path), "--db-role", "readonly_role", "--json"],
        cwd=str(init_dir),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert lint_proc.returncode == 0, lint_proc.stdout + lint_proc.stderr
    assert json.loads(lint_proc.stdout)["passed"] is True

    # Audit every CLI flag passed by action.yml against the live parser
    action_text = (ROOT / "action.yml").read_text(encoding="utf-8")
    parser = _build_parser()
    subparsers = parser._subparsers._group_actions[0].choices
    checked = {
        "lint": ("--json", "--spec", "--domain", "--dbt", "--snowflake-semantic", "--ossie", "--lookml", "--db", "--db-role", "--golds"),
        "gate": ("--db", "--golds", "--timeout", "--json", "--db-role"),
        "round": ("--db", "--spec", "--golds", "--predictions-control", "--predictions-treatment", "--yes", "--budget", "--out", "--db-role", "--attestation-out", "--otel-out"),
        "pr-summary": ("--lint", "--format", "--domain", "--report", "--tolerate-report", "--attribution", "--safety"),
    }
    for verb, flags in checked.items():
        sub = subparsers[verb]
        known_opts = set(sub._option_string_actions.keys())
        for flag in flags:
            assert flag in action_text, f"expected {flag} in action.yml"
            assert flag in known_opts, f"action.yml passes unknown flag {flag} to `{verb}`"


@pytest.mark.parametrize("verdict", ["UNDERPOWERED", "NOT PROVEN", "REAL LOSS"])
def test_honest_certification_refuses_non_real_gain_in_compile_and_mcp(tmp_path, verdict):
    """Blocker 1.4: UNDERPOWERED/NOT PROVEN/REAL LOSS must NEVER claim Certified."""
    spec_dir = _make_spec_dir(tmp_path)
    spec = read_spec(spec_dir)
    _, treat = build_arms(spec)

    att = build_attestation(
        verdict=verdict,
        safety="SAFE",
        control_arm_id="ctrl1234",
        treatment_arm_id=treat.arm_id,
        holdout_n=6,
        lift_points=10.0,
        fixed=1,
        broke=0,
        spec_path=spec_dir,
        sign_key="ci-secret",
    )
    att_path = tmp_path / f"att_{verdict.lower().replace(' ', '_')}.json"
    write_attestation(att, att_path)

    # Shared helper check
    ok_cert, reason = certification_status(att, arm_matches=True, integrity_ok=True)
    assert ok_cert is False
    assert verdict in reason

    # compile_spec (YAML and JSON)
    for target in ("snowflake-yaml", "ossie", "dbt-yaml"):
        rendered, meta = compile_spec(spec, target, attestation=att_path, sign_key="ci-secret")
        assert meta["attestation_verified"] is True
        assert meta["attestation_arm_matches"] is True
        assert meta["certified"] is False
        assert "Certified contextlift arm" not in rendered
        assert "integrity=VERIFIED" in rendered
        assert f"certified=NO (verdict is {verdict} (requires REAL GAIN))" in rendered
        if target in ("snowflake-yaml", "ossie"):
            assert "UNVERIFIED contextlift arm" in rendered

    json_out = tmp_path / "compiled.json"
    rendered_json, meta_json = compile_spec(spec, "ossie", out_path=json_out, attestation=att_path, sign_key="ci-secret")
    assert meta_json["certified"] is False
    assert "Certified contextlift arm" not in rendered_json
    assert "UNVERIFIED contextlift arm" in rendered_json

    # serve-mcp get_attestation_status
    srv = CertifiedContextMCPServer(spec, attestation_path=att_path, sign_key="ci-secret")
    status = srv.call_tool("get_attestation_status")
    assert status["attestation_verified"] is True
    assert status["attestation_arm_matches"] is True
    assert status["certified"] is False
    assert status["certification_reason"] == f"verdict is {verdict} (requires REAL GAIN)"


def test_init_accepts_dbt_flag_and_introspects_local_sqlite_schema(tmp_path, capsys):
    """Blocker 1.5: `init --dbt PATH` works and introspects starter spec/schema/*.json."""
    db_path = _make_sqlite_warehouse(tmp_path / "warehouse.sqlite")
    dbt_dir = tmp_path / "analytics_dbt"
    (dbt_dir / "models").mkdir(parents=True)
    (dbt_dir / "dbt_project.yml").write_text("name: analytics\n", encoding="utf-8")
    (dbt_dir / "models" / "schema.yml").write_text(
        "version: 2\n"
        "models:\n"
        "  - name: orders\n"
        "    description: Orders table\n"
        "metrics:\n"
        "  - name: active_revenue\n"
        "    description: Revenue from active orders\n"
        "    type: simple\n"
        "    type_params:\n"
        "      measure: amount\n",
        encoding="utf-8",
    )

    rc = main(["init", "--dir", str(tmp_path), "--db", str(db_path), "--dbt", str(dbt_dir), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["detected_dbt"] is True
    assert out["schemas_written"] == 2
    orders_schema = tmp_path / "spec" / "schema" / "orders.json"
    users_schema = tmp_path / "spec" / "schema" / "users.json"
    assert orders_schema.is_file()
    assert users_schema.is_file()

    # Starter schema files must parse cleanly with read_spec (pure JSON, no pyyaml needed)
    spec = read_spec(tmp_path / "spec")
    assert "orders" in spec.schemas
    assert "amount" in spec.schemas["orders"].columns
    assert "users" in spec.schemas

    # Re-running init must not overwrite user-authored schema descriptions
    orders_schema.write_text(json.dumps({"description": "Keep me", "columns": {"id": {"description": ""}}}), encoding="utf-8")
    rc2 = main(["init", "--dir", str(tmp_path), "--db", str(db_path), "--dbt", str(dbt_dir), "--json"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0
    assert out2["schemas_written"] == 0
    assert json.loads(orders_schema.read_text(encoding="utf-8"))["description"] == "Keep me"


@pytest.mark.skipif(importlib.util.find_spec("duckdb") is None, reason="duckdb extra not installed")
def test_init_introspects_local_duckdb_schema(tmp_path, capsys):
    """Blocker 1.5 (DuckDB): `init --db warehouse.duckdb` introspects starter schemas."""
    import duckdb

    db_file = tmp_path / "warehouse.duckdb"
    con = duckdb.connect(str(db_file))
    con.execute("CREATE TABLE subscriptions (id INTEGER, status VARCHAR, mrr_usd DOUBLE)")
    con.close()

    rc = main(["init", "--dir", str(tmp_path), "--db", f"duckdb://{db_file}", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["schemas_written"] == 1
    sub_schema = tmp_path / "spec" / "schema" / "subscriptions.json"
    assert sub_schema.is_file()
    data = json.loads(sub_schema.read_text(encoding="utf-8"))
    assert set(data["columns"].keys()) == {"id", "status", "mrr_usd"}


def test_hatch_pypi_readme_hook_rewrites_relative_paths():
    """Blocker 1.6: PyPI README rewriter converts relative docs/assets and docs/ links."""
    spec = importlib.util.spec_from_file_location(
        "hatch_pypi_readme", ROOT / "scripts" / "hatch_pypi_readme.py"
    )
    assert spec is not None and spec.loader is not None
    # Import only the pure-stdlib helper if hatchling is not in the test venv
    src = (ROOT / "scripts" / "hatch_pypi_readme.py").read_text(encoding="utf-8")
    ns: dict[str, object] = {}
    exec(
        re.sub(
            r"from hatchling\.metadata\.plugin\.interface import MetadataHookInterface",
            "class MetadataHookInterface:\n    pass",
            src,
        ),
        ns,
    )
    rewrite = ns["rewrite_readme_for_pypi"]
    sample = (
        '<source srcset="docs/assets/wordmark-dark.svg">\n'
        '<img src="docs/assets/pr-summary.png">\n'
        '![chart](docs/assets/verdicts-light.svg)\n'
        '<a href="docs/quickstart.md">Quickstart</a>\n'
        '[Contributing](CONTRIBUTING.md)\n'
        '[External](https://example.com/keep)\n'
    )
    out = rewrite(sample, "0.2.1")
    assert 'srcset="https://raw.githubusercontent.com/moutasemalakkad/context-lift/v0.2.1/docs/assets/wordmark-dark.svg"' in out
    assert 'src="https://raw.githubusercontent.com/moutasemalakkad/context-lift/v0.2.1/docs/assets/pr-summary.png"' in out
    assert "![chart](https://raw.githubusercontent.com/moutasemalakkad/context-lift/v0.2.1/docs/assets/verdicts-light.svg)" in out
    assert 'href="https://github.com/moutasemalakkad/context-lift/blob/v0.2.1/docs/quickstart.md"' in out
    assert "[Contributing](https://github.com/moutasemalakkad/context-lift/blob/v0.2.1/CONTRIBUTING.md)" in out
    assert "[External](https://example.com/keep)" in out
