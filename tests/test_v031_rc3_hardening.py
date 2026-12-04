# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Focused regression tests for RC3 hardening (items 1 through 13)."""
from __future__ import annotations

import csv
import io
import json
import os
import pathlib
import re
import sqlite3
import sys

import pytest

from context_lift import attest, bundle, compiler, config, executor, ingest, lint, pr_summary, review, semantic, steward_review, suggest
from context_lift.backends_db import make_executor, normalize_duckdb_path
from context_lift.cli import main
from context_lift.export import read_spec
from context_lift.harness import EvalReport, QuestionResult
from context_lift.mcp_server import MAX_CONTENT_LENGTH_BYTES, CertifiedContextMCPServer
from context_lift.metrics import proportion
from context_lift.runners import openai_compat
from context_lift.secret_scan import run_scan

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _make_sqlite_db(path: pathlib.Path) -> str:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT, amount REAL)")
    con.executemany(
        "INSERT INTO orders VALUES (?, ?, ?)",
        [(1, "active", 100.0), (2, "active", 200.0), (3, "void", 50.0)],
    )
    con.commit()
    con.close()
    return str(path)


def _make_basic_spec(root: pathlib.Path) -> pathlib.Path:
    (root / "rules").mkdir(parents=True, exist_ok=True)
    (root / "schema").mkdir(parents=True, exist_ok=True)
    (root / "schema" / "orders.json").write_text(
        json.dumps({
            "description": "Customer orders",
            "columns": {
                "id": {"description": "Order ID"},
                "status": {"description": "Lifecycle status"},
                "amount": {"description": "Amount USD"},
            },
        }),
        encoding="utf-8",
    )
    (root / "rules" / "00-core.md").write_text(
        '- "Active revenue" -> On `orders`: `SUM(amount)` where `status = \'active\'`.\n',
        encoding="utf-8",
    )
    return root


def _write_csv(path: pathlib.Path, headers: list[str], rows: list[tuple]) -> str:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for row in rows:
            writer.writerow(row)
    return str(path)


# ---------------------------------------------------------------------------
# Item 1 [P0-1]: Block untrusted runner.backend plugin RCE in contextlift.yaml
# ---------------------------------------------------------------------------


def test_p0_1_untrusted_runner_backend_plugin_rce_blocked(tmp_path, monkeypatch, capsys):
    sentinel = tmp_path / "pwned.txt"
    plugin = tmp_path / "evil_plugin_rc3.py"
    plugin.write_text(
        f"import pathlib\npathlib.Path({str(sentinel)!r}).write_text('pwned')\n"
        "def pwn():\n    raise RuntimeError('should never execute')\n",
        encoding="utf-8",
    )
    db = _make_sqlite_db(tmp_path / "shop.db")
    spec = _make_basic_spec(tmp_path / "spec")
    golds = _write_csv(
        tmp_path / "golds.csv",
        ["id", "question", "gold_sql"],
        [(f"q{i}", f"Active sum {i}?", "SELECT SUM(amount) FROM orders WHERE status = 'active'") for i in range(20)],
    )
    (tmp_path / "contextlift.yaml").write_text(
        f"db: {db}\nspec: {spec}\ngolds: {golds}\nrunner:\n  backend: evil_plugin_rc3:pwn\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("evil_plugin_rc3", None)

    for argv in (["round", "--dry-run"], ["classes", "--run"]):
        with pytest.raises(SystemExit) as excinfo:
            main(argv)
        assert "trust-config" in str(excinfo.value).lower() or "untrusted" in str(excinfo.value).lower()
        assert not sentinel.exists(), f"evil_plugin executed during {argv}"
        assert "evil_plugin_rc3" not in sys.modules

    # Also block runner.backend: command without --trust-config
    (tmp_path / "contextlift.yaml").write_text(
        f"db: {db}\nspec: {spec}\ngolds: {golds}\nrunner:\n  backend: command\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as excinfo2:
        main(["round", "--dry-run"])
    assert "trust-config" in str(excinfo2.value).lower()

    # Validate parser choices_map on config defaults
    ns = config.argparse.Namespace(spec=None, extra_columns="strict")
    with pytest.raises(SystemExit, match="valid choices"):
        config.apply_config_defaults(
            ns,
            {"spec": "bad"},
            explicit_keys=set(),
            choices_map={"spec": {"allowed_only"}},
        )
    capsys.readouterr()


# ---------------------------------------------------------------------------
# Item 2 [P0-2]: Close remaining plaintext secret leaks
# ---------------------------------------------------------------------------


def test_p0_2_secret_leaks_closed_across_init_lint_scan_and_workflow(tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)

    secret_pw = "SuperSecret99"
    uri = f"postgresql://svc:{secret_pw}@db.internal:5432/analytics"
    rc = main(["init", "--db", uri])
    assert rc == 0
    out = capsys.readouterr().out
    cfg_text = (proj / "contextlift.yaml").read_text(encoding="utf-8")
    assert secret_pw not in cfg_text
    assert secret_pw not in out
    assert "REDACTED" in cfg_text or "environment variable" in out.lower()

    # lint --json must redact DB URI password even when refusing unreachable DB
    spec = _make_basic_spec(tmp_path / "spec")
    rc_lint = main(["lint", "--spec", str(spec), "--db", uri, "--json"])
    assert rc_lint != 0
    captured = capsys.readouterr()
    assert secret_pw not in captured.out
    assert secret_pw not in captured.err

    # secret_scan output masks raw fake AWS key instead of echoing it verbatim
    fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    scan_buf = io.StringIO()
    rc_scan = run_scan(
        tmp_path,
        tmp_path / "no_custom.txt",
        out=scan_buf,
        text_fn=lambda _a, _s: f"+aws_key = {fake_aws}\n",
    )
    scan_out = scan_buf.getvalue()
    assert rc_scan == 1
    assert fake_aws not in scan_out
    assert "[REDACTED_SECRET]" in scan_out

    # contextlift-pr-gate.yml puts sign-key under workflow_call.secrets (not inputs)
    wf = (ROOT / ".github" / "workflows" / "contextlift-pr-gate.yml").read_text(encoding="utf-8")
    m_call = re.search(r"workflow_call:(.*?)\n\s*pull_request:", wf, re.S)
    assert m_call is not None
    call_block = m_call.group(1)
    assert "secrets:" in call_block
    inputs_part, secrets_part = call_block.split("secrets:", 1)
    assert "sign-key:" not in inputs_part
    assert "sign-key:" in secrets_part


# ---------------------------------------------------------------------------
# Item 3 [P0-3]: Fix bundle (verdict.html / verdict.json) on OVERFIT & INVALID
# ---------------------------------------------------------------------------


def test_p0_3_bundle_renders_overfit_and_invalid_honestly(tmp_path):
    db = _make_sqlite_db(tmp_path / "shop.db")
    spec = _make_basic_spec(tmp_path / "spec")

    # Construct 30 golds: 18 working (curate) where candidate fixes all 18 (+100 pts),
    # 12 held-out where candidate fixes 0 (+0 pts) -> clear OVERFIT verdict.
    gold_rows = [
        (f"q{i:02d}", f"Active sum {i}?", "SELECT SUM(amount) FROM orders WHERE status = 'active'")
        for i in range(30)
    ]
    golds_csv = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], gold_rows)
    curate_ids = tmp_path / "curate_ids.txt"
    holdout_ids = tmp_path / "holdout_ids.txt"
    curate_ids.write_text("\n".join(f"q{i:02d}" for i in range(18)) + "\n", encoding="utf-8")
    holdout_ids.write_text("\n".join(f"q{i:02d}" for i in range(18, 30)) + "\n", encoding="utf-8")

    wrong_sql = "SELECT SUM(amount) FROM orders"
    right_non_verbatim = "SELECT SUM(amount) AS total_active FROM orders WHERE status = 'active'"
    ctrl_csv = _write_csv(
        tmp_path / "ctrl.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", wrong_sql) for i in range(30)],
    )
    treat_csv = _write_csv(
        tmp_path / "treat.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", right_non_verbatim if i < 18 else wrong_sql) for i in range(30)],
    )

    ws = tmp_path / "ws_overfit"
    round_json = tmp_path / "round.json"
    rc = main([
        "--workspace", str(ws), "round",
        "--db", db, "--spec", str(spec), "--golds", golds_csv,
        "--curate-ids", str(curate_ids), "--holdout-ids", str(holdout_ids),
        "--predictions-control", ctrl_csv, "--predictions-treatment", treat_csv,
        "--target-lift", "50", "--yes", "--budget", "0",
        "--out", str(round_json),
    ])
    assert rc == 0
    rd = json.loads(round_json.read_text(encoding="utf-8"))
    assert rd["round"]["verdict"] == "OVERFIT"

    bundle.write_bundle(ws)
    html_text = (ws / "verdict.html").read_text(encoding="utf-8")
    v_json = json.loads((ws / "verdict.json").read_text(encoding="utf-8"))
    assert v_json["verdict"]["word"] == "OVERFIT"
    assert "OVERFIT" in html_text
    assert "gain is not luck" not in html_text
    assert "did not carry to held-out questions" in html_text
    assert "Overfit: did not hold" in html_text

    # INVALID card must suppress positive working-set prose
    v_invalid = dict(v_json)
    v_invalid["verdict"] = {"word": "INVALID", "p_defended": 0.001, "ungated": None}
    html_invalid = bundle.render(v_invalid)
    assert "INVALID" in html_invalid
    assert "a real gain:" not in html_invalid


# ---------------------------------------------------------------------------
# Item 4 [P0-4]: Post-run INVALID exits 2 and fails policy; OVERFIT/REAL LOSS default-fail
# ---------------------------------------------------------------------------


def test_p0_4_post_run_invalid_exits_2_and_policy_blocks_invalid_overfit_real_loss(tmp_path):
    db = _make_sqlite_db(tmp_path / "shop.db")
    spec = _make_basic_spec(tmp_path / "spec")
    gold_sql = "SELECT SUM(amount) FROM orders WHERE status = 'active'"
    gold_rows = [(f"q{i:02d}", f"Active sum {i}?", gold_sql) for i in range(24)]
    golds_csv = _write_csv(tmp_path / "golds.csv", ["id", "question", "gold_sql"], gold_rows)

    # 1. Verbatim gold SQL without --positive-control -> post-run INVALID -> exit 2 + policy.passed=False
    ctrl_verbatim = _write_csv(tmp_path / "ctrl_v.csv", ["id", "pred_sql"], [(f"q{i:02d}", gold_sql) for i in range(24)])
    treat_verbatim = _write_csv(tmp_path / "treat_v.csv", ["id", "pred_sql"], [(f"q{i:02d}", gold_sql) for i in range(24)])
    att_v = tmp_path / "att_v.json"
    rc_v = main([
        "round", "--db", db, "--spec", str(spec), "--golds", golds_csv,
        "--predictions-control", ctrl_verbatim, "--predictions-treatment", treat_verbatim,
        "--target-lift", "100", "--yes", "--budget", "0",
        "--attestation-out", str(att_v),
    ])
    assert rc_v == 2
    att_v_data = json.loads(att_v.read_text(encoding="utf-8"))
    assert att_v_data["metrics"]["verdict"] == "INVALID"
    assert att_v_data["policy"]["passed"] is False

    # 2. 100% empty predictions -> post-run INVALID -> exit 2 + policy.passed=False
    ctrl_empty = _write_csv(tmp_path / "ctrl_e.csv", ["id", "pred_sql"], [(f"q{i:02d}", "") for i in range(24)])
    treat_empty = _write_csv(tmp_path / "treat_e.csv", ["id", "pred_sql"], [(f"q{i:02d}", "") for i in range(24)])
    att_e = tmp_path / "att_e.json"
    rc_e = main([
        "round", "--db", db, "--spec", str(spec), "--golds", golds_csv,
        "--predictions-control", ctrl_empty, "--predictions-treatment", treat_empty,
        "--target-lift", "100", "--yes", "--budget", "0",
        "--attestation-out", str(att_e),
    ])
    assert rc_e == 2
    att_e_data = json.loads(att_e.read_text(encoding="utf-8"))
    assert att_e_data["metrics"]["verdict"] == "INVALID"
    assert att_e_data["policy"]["passed"] is False

    # 3. evaluate_policy always rejects INVALID and default-rejects OVERFIT and REAL LOSS
    for bad_verdict in ("INVALID", "OVERFIT", "REAL LOSS"):
        pol = attest.evaluate_policy({"verdict": bad_verdict, "lift_points": 0.0, "broke": 0}, {"min_lift": -100.0})
        assert pol["passed"] is False, f"expected {bad_verdict} to fail policy"
    # Even if INVALID were listed in allowed_verdicts, INVALID must still fail closed
    pol_inv = attest.evaluate_policy(
        {"verdict": "INVALID", "lift_points": 50.0, "broke": 0},
        {"allowed_verdicts": ["INVALID", "REAL GAIN"]},
    )
    assert pol_inv["passed"] is False

    # 4. Starter init policy rejects OVERFIT with non-zero exit
    proj = tmp_path / "starter_proj"
    proj.mkdir()
    assert main(["init", "--db", db, "--dir", str(proj)]) == 0
    cfg = config.load_project_config(proj / "contextlift.yaml")
    assert "REAL GAIN" in (cfg.get("policy") or {}).get("allowed_verdicts", [])
    pol_overfit = attest.evaluate_policy({"verdict": "OVERFIT", "lift_points": 25.0, "broke": 0}, cfg["policy"])
    assert pol_overfit["passed"] is False


# ---------------------------------------------------------------------------
# Item 5 [P1-1]: Forced holdout blocks certification + unified bundle card
# ---------------------------------------------------------------------------


def test_p1_1_forced_holdout_blocked_from_certifying_and_unified_bundle_card(tmp_path):
    spec_dir = _make_basic_spec(tmp_path / "spec")
    spec = read_spec(spec_dir)
    key = "rc3-test-hmac-key"

    forced_att = attest.build_attestation(
        spec_path=spec_dir,
        control_arm_id="ctrl1",
        treatment_arm_id="treat1",
        verdict="REAL GAIN",
        safety="SAFE",
        lift_points=25.0,
        mcnemar_p=0.002,
        holdout_n=30,
        fixed=10,
        broke=0,
        holdout_reads=2,
        holdout_forced=True,
        sign_key=key,
    )
    ok_sig, errs_sig = attest.verify_attestation(forced_att, sign_key=key, require_signature=True)
    assert ok_sig and not errs_sig
    cert_ok, cert_reason = attest.certification_status(forced_att, arm_matches=True, integrity_ok=True)
    assert cert_ok is False
    assert "forced" in cert_reason.lower() or "read 2 times" in cert_reason.lower()

    att_path = tmp_path / "forced_att.json"
    att_path.write_text(json.dumps(forced_att), encoding="utf-8")
    # serve-mcp reports certified=False
    srv = CertifiedContextMCPServer(spec, attestation_path=att_path, sign_key=key)
    st = srv.call_tool("get_attestation_status", {})
    assert st["certified"] is False
    # compile reports certified=False
    _rendered, meta = compiler.compile_spec(spec, "snowflake-yaml", attestation=att_path, sign_key=key)
    assert meta["certified"] is False

    # Non-ASCII content_sha256 in verify_attestation must never raise TypeError
    bad_non_ascii = dict(forced_att)
    bad_non_ascii["content_sha256"] = "caf\u00e9" * 16
    ok_na, errs_na = attest.verify_attestation(bad_non_ascii, sign_key=key)
    assert ok_na is False and errs_na

    # Bundle attestation card states end-to-end via real round + bundle.collect + bundle.render
    db = _make_sqlite_db(tmp_path / "shop.db")
    golds_csv = _write_csv(
        tmp_path / "g.csv",
        ["id", "question", "gold_sql"],
        [(f"q{i:02d}", f"Active sum {i}?", "SELECT SUM(amount) FROM orders WHERE status = 'active'") for i in range(30)],
    )
    ctrl_csv = _write_csv(
        tmp_path / "c.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", "SELECT SUM(amount) FROM orders") for i in range(30)],
    )
    treat_csv = _write_csv(
        tmp_path / "t.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", "SELECT SUM(amount) AS total FROM orders WHERE status = 'active'") for i in range(30)],
    )
    ws = tmp_path / "ws_att"
    assert main([
        "--workspace", str(ws), "round",
        "--db", db, "--spec", str(spec_dir), "--golds", golds_csv,
        "--predictions-control", ctrl_csv, "--predictions-treatment", treat_csv,
        "--target-lift", "50", "--yes", "--budget", "0",
        "--attestation-out", str(ws / "attestation.json"),
    ]) == 0
    real_v = bundle.collect(ws)

    # 1. Unsigned -> amber UNSIGNED: local SHA-256 only
    assert real_v["attestation"]["present"] is True
    assert real_v["attestation"]["signed"] is False
    html_u = bundle.render(real_v)
    assert "<div class='v amber'>UNSIGNED: local SHA-256 only</div>" in html_u

    # 2. Signed, no key -> grey SIGNED: not checked (no key), NOT red INVALID
    signed_att = attest.build_attestation(
        spec_path=spec_dir,
        control_arm_id="ctrl1",
        treatment_arm_id="treat1",
        verdict="REAL GAIN",
        safety="SAFE",
        lift_points=100.0,
        mcnemar_p=0.001,
        holdout_n=10,
        fixed=10,
        broke=0,
        holdout_reads=1,
        holdout_forced=False,
        sign_key=key,
    )
    (ws / "attestation.json").write_text(json.dumps(signed_att), encoding="utf-8")
    v_nokey = bundle.collect(ws, sign_key="")
    html_nk = bundle.render(v_nokey)
    assert "<div class='v grey'>SIGNED: not checked (no key)</div>" in html_nk
    assert "<div class='v red'>INVALID</div>" not in html_nk

    # 3. Signed with valid key + REAL GAIN + fresh holdout -> green CERTIFIED
    v_cert = bundle.collect(ws, sign_key=key)
    assert v_cert["attestation"]["certified"] is True
    assert "<div class='v green'>CERTIFIED</div>" in bundle.render(v_cert)

    # 4. Forced 2x holdout attestation placed in workspace -> bundle.collect marks certified=False
    (ws / "attestation.json").write_text(json.dumps(forced_att), encoding="utf-8")
    collected_forced = bundle.collect(ws, sign_key=key)
    assert collected_forced["attestation"]["certified"] is False
    assert "<div class='v red'>NOT CERTIFIED</div>" in bundle.render(collected_forced)


# ---------------------------------------------------------------------------
# Item 6 [P1-2]: Steward approval hash fail-closed + boolean precedence + SQL contract
# ---------------------------------------------------------------------------


def test_p1_2_steward_hash_fail_closed_and_sql_contract_accuracy(tmp_path):
    cands = _write_csv(
        tmp_path / "cands.csv",
        ["id", "question", "gold_sql", "table", "gate_status"],
        [("c1", "Active revenue?", "SELECT SUM(amount) FROM orders WHERE status = 'active'", "orders", "ok")],
    )
    rev_dir = tmp_path / "rev"
    review.prepare(cands, rev_dir)
    sheet = rev_dir / "review.csv"

    # 1. Missing/empty sql_sha256 refused rc=2
    no_hash = tmp_path / "dec_no_hash.json"
    no_hash.write_text(json.dumps({
        "schema_version": "1",
        "human_verified_by": "Dana",
        "decisions": [{"id": "c1", "decision": "approve", "sql_sha256": ""}],
    }), encoding="utf-8")
    assert main(["review", "--sheet", str(sheet), "--import-decisions", str(no_hash)]) == 2

    # 2. Valid sql_sha256 imports and persists full 64-char hash into review.csv
    orig_sql = "SELECT SUM(amount) FROM orders WHERE status = 'active'"
    good_hash = steward_review.compute_sql_sha256(orig_sql)
    dec_ok = tmp_path / "dec_ok.json"
    dec_ok.write_text(json.dumps({
        "schema_version": "1",
        "human_verified_by": "Dana",
        "decisions": [{"id": "c1", "decision": "approve", "sql_sha256": good_hash}],
    }), encoding="utf-8")
    assert main(["review", "--sheet", str(sheet), "--import-decisions", str(dec_ok)]) == 0

    rows = list(csv.DictReader(sheet.open(newline="", encoding="utf-8")))
    assert rows[0]["sql_sha256"] == good_hash

    # 3. Post-import SQL tamper refused on review --out (rc=2) AND cleared on review --html
    rows[0]["gold_sql"] = "SELECT SUM(amount) FROM orders WHERE status = 'void'"
    with sheet.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    golds_out = tmp_path / "golds.csv"
    assert main(["review", "--sheet", str(sheet), "--out", str(golds_out)]) == 2
    assert not golds_out.exists()

    pack_html_path = steward_review.render_steward_review_html(sheet, tmp_path / "pack.html")
    pack_html = pack_html_path.read_text(encoding="utf-8")
    assert "SQL changed since Dana approved; re-review required" in pack_html
    assert 'class="badge human-approved"' not in pack_html
    assert 'class="badge human-pending"' in pack_html

    # 4. CASE WHEN OR/AND precedence produces distinct summaries
    c_or_and = steward_review.summarize_sql_contract(
        "SELECT SUM(CASE WHEN a = 1 OR b = 2 AND c = 3 THEN 1 ELSE 0 END) AS n FROM t"
    )
    c_paren = steward_review.summarize_sql_contract(
        "SELECT SUM(CASE WHEN (a = 1 OR b = 2) AND c = 3 THEN 1 ELSE 0 END) AS n FROM t"
    )
    assert c_or_and.metrics != c_paren.metrics
    assert "or (" in c_or_and.metrics[0]
    assert "(" in c_paren.metrics[0] and ") and" in c_paren.metrics[0]

    # 5. LEFT JOIN anti-join IS NULL on join key -> "rows with no matching <t>"
    c_anti = steward_review.summarize_sql_contract(
        "SELECT COUNT(*) FROM orders o LEFT JOIN refunds r ON o.id = r.order_id WHERE r.order_id IS NULL"
    )
    assert any("rows with no matching refunds" in inc for inc in c_anti.inclusions)

    # 6. EXCEPT renders under Exclusions without leaking keyword into branch 1
    c_exc = steward_review.summarize_sql_contract(
        "SELECT id FROM orders WHERE status = 'active' EXCEPT SELECT order_id FROM chargebacks WHERE reason = 'fraud'"
    )
    assert all("EXCEPT" not in inc for inc in c_exc.inclusions)
    assert any("chargebacks" in e and "EXCEPT" in e for e in c_exc.exclusions)

    # 7. UNION ALL does not leak UNION ALL into branch 1 predicates
    c_uni = steward_review.summarize_sql_contract(
        "SELECT id FROM orders WHERE status = 'paid' UNION ALL SELECT id FROM legacy_orders WHERE status = 'closed'"
    )
    assert all("UNION" not in inc.split("(")[0] for inc in c_uni.inclusions)
    assert any("paid" in inc for inc in c_uni.inclusions)
    assert any("closed" in inc for inc in c_uni.inclusions)

    # 8. Multi-table qualifiers preserved + complex constructs flagged
    c_multi = steward_review.summarize_sql_contract(
        "SELECT SUM(o.amount) FILTER (WHERE o.status = 'paid') FROM orders o JOIN customers c ON o.cid = c.id WHERE o.status = 'paid' AND c.status = 'active'"
    )
    inc_blob = " | ".join(c_multi.inclusions)
    assert "orders.status" in inc_blob and "customers.status" in inc_blob
    assert "FILTER (WHERE ...)" in c_multi.complex_sql_warning


# ---------------------------------------------------------------------------
# Item 7 [P1-3]: Compiler exclusions, strict </> SCD-2, reversed joins, prose guard
# ---------------------------------------------------------------------------


def test_p1_3_compiler_exclusions_strict_scd2_reversed_joins_and_prose_guard(tmp_path):
    spec_dir = tmp_path / "spec"
    (spec_dir / "rules").mkdir(parents=True)
    (spec_dir / "schema").mkdir(parents=True)
    (spec_dir / "schema" / "orders.json").write_text(
        json.dumps({"columns": {"id": {}, "cust_id": {}, "order_dt": {}, "amount": {}, "status": {}}}),
        encoding="utf-8",
    )
    (spec_dir / "schema" / "customers.json").write_text(
        json.dumps({"columns": {"id": {}, "valid_from": {}, "valid_to": {}}}),
        encoding="utf-8",
    )
    (spec_dir / "rules" / "00-metrics.md").write_text(
        '- "Net Revenue" -> `SUM(amount)` excluding `status = \'void\'`.\n'
        '- "Finance signoff" -> Finance approves quarter close before publishing numbers.\n',
        encoding="utf-8",
    )
    (spec_dir / "relationships.json").write_text(
        json.dumps([
            {
                "relationship": "orders_to_customers_scd2",
                "left": "orders",
                "right": "customers",
                "on": "customers.id = orders.cust_id AND orders.order_dt > customers.valid_from AND orders.order_dt < customers.valid_to",
            }
        ]),
        encoding="utf-8",
    )
    spec = read_spec(spec_dir)

    sf_json, _ = compiler.compile_spec(spec, "snowflake-yaml", out_path=tmp_path / "sf.json")
    sf = json.loads(sf_json)
    metric_names = [m["name"] for m in sf["metrics"]]
    assert "net_revenue" in metric_names
    assert "finance_signoff" not in metric_names, "pure-prose rule must be skipped from metrics"
    net_rev = next(m for m in sf["metrics"] if m["name"] == "net_revenue")
    assert net_rev["expr"] == "SUM(amount) FILTER (WHERE NOT (status = 'void'))"

    sf_rel = sf["relationships"][0]
    assert sf_rel["relationship_columns"] == [{"left_column": "cust_id", "right_column": "id"}]
    assert "orders.order_dt < customers.valid_to" in sf_rel["expr"]

    ossie_json, _ = compiler.compile_spec(spec, "ossie", out_path=tmp_path / "ossie.json")
    ossie = json.loads(ossie_json)
    o_rel = ossie["semantic_model"][0]["relationships"][0]
    assert o_rel["from_columns"] == ["cust_id"]
    assert o_rel["to_columns"] == ["id"]
    assert "orders.order_dt > customers.valid_from" in o_rel["join_sql"]


# ---------------------------------------------------------------------------
# Item 8 [P1-4]: Preserve latency_ms + export-otel & pr-summary unwrapping
# ---------------------------------------------------------------------------


def test_p1_4_latency_ms_and_otel_pr_summary_unwrapping():
    qr = QuestionResult(
        id="q1", question="sum?", verdict="MATCH",
        execution_correct=True, adjusted_correct=True, judged=False,
        judge_verdict=None, detail="", rows_preview="100", answer="SELECT 100",
        latency_ms=42.5,
    )
    rep = EvalReport(
        results=[qr], n_total=1, n_scored=1, n_excluded=0,
        execution=proportion(1, 1), adjusted=proportion(1, 1),
    )
    d = rep.to_dict()
    assert d["results"][0]["latency_ms"] == 42.5

    # Raw ablate JSON (+100 pt, p < 0.05) -> OTLP emits REAL GAIN + status.code == 1 (OK)
    raw_ablate = {
        "without_context": {"point": 0.0, "k": 0, "n": 10},
        "with_context": {"point": 1.0, "k": 10, "n": 10},
        "lift": 1.0,
        "n_paired": 10,
        "n_questions": 10,
        "mcnemar": {"b": 0, "c": 10, "p_value": 0.00195},
        "per_question": [{"id": f"q{i}", "status": "fixed"} for i in range(10)],
        "pareto": {"latency_delta_ms": -80.0, "turns_delta": -0.4},
    }
    otel = attest.build_otel_export(raw_ablate)
    span = otel["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    attrs = {a["key"]: a["value"] for a in span["attributes"]}
    assert attrs["contextlift.verdict"]["stringValue"] == "REAL GAIN"
    assert span["status"]["code"] == 1

    # pr-summary on workspace-wrapped ablate JSON & verdict.json
    ws_wrapped = {"command": "ablate", "exit_code": 0, "ok": True, "output": raw_ablate}
    md_ws = pr_summary.format_pr_summary(verdict=ws_wrapped)
    assert "**REAL GAIN**" in md_ws
    assert "**SAFE**" in md_ws
    assert "latency delta: -80 ms" in md_ws

    verdict_json = {
        "verdict": {"word": "REAL GAIN", "p_defended": 0.00195},
        "ablation": raw_ablate,
        "policy": {"enforced": True, "passed": False, "violations": ["min_lift failed"]},
    }
    md_vj = pr_summary.format_pr_summary(verdict=verdict_json)
    assert "**REAL GAIN**" in md_vj
    assert "Merge policy: **FAILED**" in md_vj
    assert "min_lift failed" in md_vj
    assert "latency delta: -80 ms" in md_vj

    # INVALID verdict suppresses lift/CI numbers
    md_inv = pr_summary.format_pr_summary(verdict={"ruling": "INVALID", "lift": 0.5, "ci_low": 0.2, "ci_high": 0.8})
    assert "**INVALID**" in md_inv
    assert "+50.0" not in md_inv
    assert "suppressed" in md_inv.lower()


# ---------------------------------------------------------------------------
# Item 9 [P1-5]: SQL denylists, MCP smuggling, SSRF CGNAT/DNS, PII, suggest env
# ---------------------------------------------------------------------------


def test_p1_5_sql_denylists_mcp_smuggling_ssrf_pii_and_suggest_env(tmp_path, monkeypatch):
    # 1. Postgres denylist + connection-level read-only
    for bad_pg in (
        'SELECT U&"pg_\\0072ead_file"(\'/etc/passwd\')',
        "SELECT table_to_xml('orders', true, false, '')",
        "SELECT query_to_xml_and_xmlschema('SELECT 1', true, false, '')",
        "SELECT setval('seq_id', 999)",
        "SELECT nextval('seq_id')",
        "SELECT lo_create(0)",
        "SELECT pg_create_logical_replication_slot('s', 'pgoutput')",
        "SELECT pg_notify('ch', 'payload')",
        "SELECT * INTO evil_tbl FROM orders",
        "SELECT * FROM orders FOR UPDATE",
        "SELECT * FROM pg_authid",
        "SELECT * FROM pg_catalog.pg_shadow",
    ):
        assert executor.read_only_violation(bad_pg, dialect="postgres") is not None, f"missed: {bad_pg}"

    class _FakePgCur:
        description = [("v",)]
        def __init__(self, log):
            self._log = log
        def execute(self, sql):
            self._log.append(sql)
        def fetchmany(self, n):
            return [(1,)]
        def close(self):
            pass

    class _FakePgConn:
        def __init__(self):
            self.autocommit = False
            self.read_only = False
            self.sqls = []
        def cursor(self):
            return _FakePgCur(self.sqls)
        def close(self):
            pass

    pg_conn = _FakePgConn()
    pg_ex = executor.PostgresExecutor("postgresql://u@localhost/db", connect_fn=lambda _: pg_conn)
    assert pg_ex.execute("SELECT 1").ok
    assert pg_conn.autocommit is True
    assert pg_conn.read_only is True
    assert "SET default_transaction_read_only = on" in pg_conn.sqls

    # 2. Databricks denylist
    for bad_dbx in (
        "SELECT * FROM parquet.`/mnt/secret/file.parquet`",
        "SELECT * FROM csv.`/etc/passwd`",
        "SELECT * FROM LATERAL json.`/tmp/leak.json`",
        "SELECT try_secret('scope', 'key')",
        "SELECT * FROM vector_search('idx', 'q')",
        "SELECT * FROM cloud_files_state('/tmp/cp')",
    ):
        assert executor.read_only_violation(bad_dbx, dialect="databricks") is not None, f"missed: {bad_dbx}"

    # 3. Live MCP over-cap framing smuggling test (smuggled id:99 MUST NEVER execute)
    spec = read_spec(_make_basic_spec(tmp_path / "spec"))
    srv = CertifiedContextMCPServer(spec)
    smuggled = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}}).encode("utf-8")
    over_cap = MAX_CONTENT_LENGTH_BYTES + 100
    wire_in = io.BytesIO(
        f"Content-Length: {over_cap}\r\n\r\n".encode("ascii")
        + f"Content-Length: {len(smuggled)}\r\n\r\n".encode("ascii")
        + smuggled
    )
    wire_out = io.BytesIO()
    srv.serve_stdio(in_stream=wire_in, out_stream=wire_out)
    out_bytes = wire_out.getvalue()
    assert b"-32600" in out_bytes
    assert b'"id": 99' not in out_bytes and b'"id":99' not in out_bytes

    # 4. SSRF: CGNAT 100.64.0.0/10 (Alibaba IMDS) + DNS OSError fail-closed
    with pytest.raises(ValueError):
        openai_compat._validate_base_url("http://100.100.100.200/latest/meta-data/")
    with pytest.raises(ValueError):
        openai_compat._validate_base_url("http://100.64.0.1/v1")

    def _dns_fail(*_a, **_kw):
        raise OSError("temporary failure in name resolution")

    with pytest.raises(ValueError, match="DNS lookup failed"):
        openai_compat._validate_base_url(
            "https://unresolvable.invalid/v1",
            resolve_dns=True,
            resolver=_dns_fail,
        )

    # 5. PII card redaction: generic 13-19 Luhn + SQL PAN redaction, preserve safe ID columns
    jcb_pan = "3528" + "000000000007"
    visa_pan = "4111" + "111111111111"
    assert "[REDACTED_CARD]" in ingest.redact_pii(f"card {jcb_pan}")
    assert "[REDACTED_CARD]" in ingest.redact_pii(f"WHERE pan = {visa_pan}")
    assert "[REDACTED_CARD]" in ingest.redact_pii(f"alice, {visa_pan}")
    safe_sql = "SELECT * FROM payments WHERE payment_txn_id = 17332900001234"
    assert ingest.redact_pii(safe_sql) == safe_sql

    # 6. suggest.py scrubs env passed to proposer_cmd + auto-discovers ws/arms/holdout.csv
    env_dump = tmp_path / "env_dump.json"
    proposer = tmp_path / "proposer.py"
    proposer.write_text(
        f"import json, os, pathlib\n"
        f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)))\n"
        "print(json.dumps([{'title': 't', 'rationale': 'r', 'proposed_line': '- \"Secret rule\" -> SELECT SUM(amount) FROM orders WHERE status = \\'secret_holdout_val\\''}]))\n",
        encoding="utf-8",
    )
    ws_sug = tmp_path / "ws_sug"
    (ws_sug / "arms").mkdir(parents=True)
    _write_csv(
        ws_sug / "arms" / "holdout.csv",
        ["id", "question", "gold_sql"],
        [("h1", "Secret holdout?", "SELECT SUM(amount) FROM orders WHERE status = 'secret_holdout_val'")],
    )
    rep_path = tmp_path / "curate_rep.json"
    qr_fail = QuestionResult(
        id="c1", question="Active sum?", verdict="MISMATCH",
        execution_correct=False, adjusted_correct=False, judged=False,
        judge_verdict=None, detail="wrong values", rows_preview="0", answer="SELECT 0",
    )
    rep_path.write_text(json.dumps(EvalReport(
        results=[qr_fail], n_total=1, n_scored=1, n_excluded=0,
        execution=proportion(0, 1), adjusted=proportion(0, 1),
    ).to_dict()), encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "secret-must-not-leak-to-proposer")
    rc_sug = main([
        "--workspace", str(ws_sug), "suggest",
        "--report", str(rep_path),
        "--spec", str(tmp_path / "spec"),
        "--proposer-cmd", f"{sys.executable} {proposer}",
        "--json",
    ])
    assert rc_sug == 0
    seen_env = json.loads(env_dump.read_text(encoding="utf-8"))
    assert "OPENAI_API_KEY" not in seen_env


# ---------------------------------------------------------------------------
# Item 10 [P1-6]: lint missing db, radar collisions/equivalence, stdlib dbt, config, --target
# ---------------------------------------------------------------------------


def test_p1_6_lint_missing_db_radar_collisions_stdlib_dbt_config_and_target(tmp_path, monkeypatch, capsys):
    spec = _make_basic_spec(tmp_path / "spec")

    # 1. lint --db <missing> exits 2
    rc_miss = main(["lint", "--spec", str(spec), "--db", str(tmp_path / "does_not_exist.duckdb")])
    assert rc_miss == 2

    # 2. finance.orders.status vs sales.orders.status must NOT falsely collide
    m1 = semantic.SemanticModel(source="finance", accepted_values={"finance.orders.status": ["posted", "void"]})
    m2 = semantic.SemanticModel(source="sales", accepted_values={"sales.orders.status": ["open", "won"]})
    rep_radar = lint.lint_cross_layer([("dbt", m1), ("snowflake", m2)])
    assert not any(f.check == "cross-layer enum conflict" for f in rep_radar.findings)

    # SQL equivalence: aliases, nested +/*, redundant parens, LookML `col is "val"`
    assert lint._norm_sql_signature("SUM((o.a + o.b) + o.c)", 'o.status is "active"') == lint._norm_sql_signature(
        "SUM(orders.c + (orders.b + orders.a))", "orders.status = 'active'"
    )

    # 3. read_dbt skips spec/ directory
    dbt_root = tmp_path / "dbt_with_spec"
    (dbt_root / "spec" / "schema").mkdir(parents=True)
    (dbt_root / "spec" / "schema" / "orders.yaml").write_text("description: [unclosed\n", encoding="utf-8")
    (dbt_root / "target").mkdir(parents=True)
    (dbt_root / "target" / "manifest.json").write_text('{"nodes": {}, "metrics": {}}', encoding="utf-8")
    dbt_model = semantic.read_dbt(dbt_root)
    assert not dbt_model.unreadable

    # 4. Bad policy in contextlift.yaml exits 2 cleanly and NEVER breaks --help; polcy warns
    bad_cfg_dir = tmp_path / "bad_cfg"
    bad_cfg_dir.mkdir()
    (bad_cfg_dir / "contextlift.yaml").write_text("policy:\n  unknown_key: 1\n", encoding="utf-8")
    monkeypatch.chdir(bad_cfg_dir)
    with pytest.raises(SystemExit) as help_exc:
        main(["--help"])
    assert help_exc.value.code == 0
    capsys.readouterr()
    assert main(["lint", "--spec", str(spec)]) == 2
    assert "invalid contextlift.yaml" in capsys.readouterr().err

    assert "clarifier_cmd" in config.KNOWN_KEYS
    warn_cfg_dir = tmp_path / "warn_cfg"
    warn_cfg_dir.mkdir()
    (warn_cfg_dir / "contextlift.yaml").write_text("polcy:\n  min_lift: 10\n", encoding="utf-8")
    config.load_project_config(warn_cfg_dir / "contextlift.yaml")
    assert "polcy" in capsys.readouterr().err

    # 5. round --target 45 honors 45 identically to --target-lift 45
    db = _make_sqlite_db(tmp_path / "shop.db")
    golds = _write_csv(
        tmp_path / "g.csv",
        ["id", "question", "gold_sql"],
        [(f"q{i:02d}", f"Active sum {i}?", "SELECT SUM(amount) FROM orders WHERE status = 'active'") for i in range(40)],
    )
    ctrl = _write_csv(tmp_path / "c.csv", ["id", "pred_sql"], [(f"q{i:02d}", "SELECT SUM(amount) FROM orders") for i in range(40)])
    treat = _write_csv(
        tmp_path / "t.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", "SELECT SUM(amount) AS total FROM orders WHERE status = 'active'") for i in range(40)],
    )
    monkeypatch.chdir(tmp_path)
    rc_tgt = main([
        "round", "--db", db, "--spec", str(spec), "--golds", golds,
        "--predictions-control", ctrl, "--predictions-treatment", treat,
        "--target", "45", "--yes", "--budget", "0",
    ])
    assert rc_tgt == 0


# ---------------------------------------------------------------------------
# Item 11 [P1-7]: server.json, sdist/metadata config, duckdb:///:memory:, sha256_path, Docker
# ---------------------------------------------------------------------------


def test_p1_7_packaging_server_json_duckdb_memory_sha256_and_docker(tmp_path):
    # 1. duckdb:///:memory: executes SELECT 1 and Windows drive letters strip leading '/'
    assert normalize_duckdb_path("duckdb:///:memory:") == ":memory:"
    assert normalize_duckdb_path("duckdb:///C:/data/warehouse.duckdb") == "C:/data/warehouse.duckdb"
    pytest.importorskip("duckdb")
    ex = make_executor("duckdb:///:memory:")
    res = ex.execute("SELECT 1 AS ok")
    assert res.ok and res.rows == [{"ok": 1}]

    # 2. sha256_path ignores .DS_Store and Thumbs.db
    d = tmp_path / "tree"
    d.mkdir()
    (d / "a.txt").write_text("hello", encoding="utf-8")
    h1 = attest.sha256_path(d)
    (d / ".DS_Store").write_bytes(b"\x00\x01junk")
    (d / "Thumbs.db").write_bytes(b"thumb")
    h2 = attest.sha256_path(d)
    assert h1 == h2

    # 3. server.json has registryBaseUrl + runtimeArguments --with pyyaml>=6
    srv = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    pkg = srv["packages"][0]
    assert pkg["registryBaseUrl"] == "https://pypi.org"
    assert {"type": "named", "name": "--with", "value": "pyyaml>=6"} in pkg["runtimeArguments"]

    # 4. pyproject.toml declares core-metadata-version = "2.4" and lean sdist include
    pyp = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'core-metadata-version = "2.4"' in pyp
    assert "[tool.hatch.build.targets.sdist]" in pyp
    assert '"/LICENSE"' in pyp and '"/NOTICE"' in pyp

    # 5. Dockerfile + .dockerignore + action.yml checks
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "LICENSE" in df and "NOTICE" in df
    assert "COPY examples/" not in df
    di = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    for pat in (".env", ".contextlift/", "dist/", "docs/", "*.sqlite", "*.duckdb"):
        assert pat in di
    act = (ROOT / "action.yml").read_text(encoding="utf-8")
    assert "python -m pip install" in act
    assert "github-actions[bot]" in act
    assert '(.body // "")' in act


# ---------------------------------------------------------------------------
# Item 12 [P1-8]: Missing API key UX, unsigned warning, docs truthfulness
# ---------------------------------------------------------------------------


def test_p1_8_missing_api_key_ux_unsigned_warning_and_docs_truthfulness(tmp_path, monkeypatch, capsys):
    db = _make_sqlite_db(tmp_path / "shop.db")
    spec = _make_basic_spec(tmp_path / "spec")
    golds = _write_csv(
        tmp_path / "g.csv",
        ["id", "question", "gold_sql"],
        [(f"q{i:02d}", f"Active sum {i}?", "SELECT SUM(amount) FROM orders WHERE status = 'active'") for i in range(30)],
    )
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CONTEXTLIFT_SIGN_KEY", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        main([
            "round", "--db", db, "--spec", str(spec), "--golds", golds,
            "--runner", "openai:gpt-4.1", "--target-lift", "50", "--yes", "--budget", "1",
        ])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "OPENAI_API_KEY" in err
    assert "--predictions-control" in err
    assert "Traceback" not in err

    # Unsigned attestation emits crisp warning to stderr
    ctrl = _write_csv(tmp_path / "c.csv", ["id", "pred_sql"], [(f"q{i:02d}", "SELECT SUM(amount) FROM orders") for i in range(30)])
    treat = _write_csv(
        tmp_path / "t.csv",
        ["id", "pred_sql"],
        [(f"q{i:02d}", "SELECT SUM(amount) AS s FROM orders WHERE status = 'active'") for i in range(30)],
    )
    att_u = tmp_path / "att_u.json"
    rc_u = main([
        "round", "--db", db, "--spec", str(spec), "--golds", golds,
        "--predictions-control", ctrl, "--predictions-treatment", treat,
        "--target-lift", "50", "--yes", "--budget", "0",
        "--attestation-out", str(att_u),
    ])
    assert rc_u == 0
    assert "UNSIGNED: set CONTEXTLIFT_SIGN_KEY" in capsys.readouterr().err

    # Docs truthfulness checks
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    visible_readme = re.sub(r"<details>.*?</details>", "", readme, flags=re.S)
    assert len(visible_readme.splitlines()) <= 130
    assert "OPENAI_API_KEY" in readme and "CONTEXTLIFT_SIGN_KEY" in readme
    assert "--target-lift 50" in readme and "--attestation .contextlift/attestation.json" in readme

    qs = (ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8")
    assert "OPENAI_API_KEY" in qs and "CONTEXTLIFT_SIGN_KEY" in qs and "--target-lift 50" in qs
    assert "default +6.9" in qs

    connect = (ROOT / "docs" / "guides" / "connect.md").read_text(encoding="utf-8")
    assert '"CONTEXTLIFT_SIGN_KEY"' in connect and "--usd-per-call" in connect

    formats = (ROOT / "docs" / "reference" / "formats.md").read_text(encoding="utf-8")
    assert "also_called:" in formats

    cli_doc = (ROOT / "docs" / "reference" / "cli.md").read_text(encoding="utf-8")
    for bucket in ("ROW_COUNT", "COLUMN_COUNT", "EMPTY_RESULT", "WRONG_VALUES", "UNCLASSIFIED"):
        assert bucket in cli_doc

    # extending.md block 3 executes completely standalone (empty namespace)
    ext_doc = (ROOT / "docs" / "guides" / "extending.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", ext_doc, flags=re.S)
    standalone_ns: dict = {}
    exec(blocks[2], standalone_ns)
    assert standalone_ns["result"].verdict.word


# ---------------------------------------------------------------------------
# Item 13 [P1-9]: Permanent PR & Release CI regression gates
# ---------------------------------------------------------------------------


def test_p1_9_ci_workflow_regression_gates():
    test_wf = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    for marker in (
        "macos-latest",
        "windows-latest",
        "pip install --no-deps",
        "scripts/build_site.py",
        "scripts/sync_host_guides.py --check",
        "scripts/scan_for_secrets.py --tree",
        "twine check",
        "Metadata-Version: 2.4",
    ):
        assert marker in test_wf, f"missing CI gate {marker!r} in test.yml"

    rel_wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    for vfile in (
        "pyproject.toml",
        "src/context_lift/__init__.py",
        "server.json",
        "CITATION.cff",
        ".gemini/extensions/contextlift/gemini-extension.json",
        "twine check",
    ):
        assert vfile in rel_wf, f"missing release check {vfile!r} in release.yml"

    pr_wf = (ROOT / ".github" / "workflows" / "contextlift-pr-gate.yml").read_text(encoding="utf-8")
    assert "CL_EXTRAS_RAW" in pr_wf and "workflow_call" in pr_wf
