# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Real-CLI 3-beat terminal showcase driver used by docs/assets/demo.tape.

Executes genuine `contextlift lint --dbt`, `contextlift round` +
`contextlift verify-attestation`, and `contextlift serve-mcp` JSON-RPC handshake
against a local DuckDB finance fixture, printing compact high-contrast status
lines for the animated README terminal GIF (zero fake numbers, zero wrapped lines).
"""
from __future__ import annotations

import csv
import json
import pathlib
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
CLI = str(ROOT / ".venv" / "bin" / "contextlift")
WORK = pathlib.Path("/tmp/contextlift_beats")

# ANSI palette (Catppuccin Mocha friendly)
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[1;31m"
GREEN = "\033[1;32m"
YELLOW = "\033[1;33m"
CYAN = "\033[36m"
RESET = "\033[0m"


def _write_csv(path: pathlib.Path, header: list[str], rows: list[tuple]) -> None:
    with path.open("w", newline="", encoding="utf-8") as h:
        w = csv.writer(h)
        w.writerow(header)
        w.writerows(rows)


def setup() -> int:
    import duckdb
    sys.path.insert(0, str(ROOT / "src"))
    from context_lift.leakage import split_golds

    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)

    db_path = WORK / "finance.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute("""
        CREATE TABLE subscriptions (sub_id INT, region VARCHAR, status VARCHAR, mrr_usd DOUBLE, is_internal INT);
        INSERT INTO subscriptions VALUES
            (1, 'NA', 'ACTIVE', 82500.0, 0), (2, 'EMEA', 'ACTIVE', 64200.5, 0),
            (3, 'APAC', 'ACTIVE', 41800.0, 0), (4, 'NA', 'TRIAL', 15000.0, 0),
            (5, 'NA', 'ACTIVE', 12000.0, 1);
        CREATE TABLE crm_opp_hist (opp_id INT, stage_cd VARCHAR, amount_usd DOUBLE);
        INSERT INTO crm_opp_hist VALUES (1, 'CW_WON', 520000.0), (2, 'CL_LOST', 210000.0);
    """)
    con.close()

    spec = WORK / "spec"
    (spec / "rules").mkdir(parents=True)
    (spec / "schema").mkdir(parents=True)
    (spec / "rules" / "00-finance.md").write_text(
        '- "Active ARR" -> SUM(subscriptions.mrr_usd) * 12 '
        "WHERE subscriptions.status = 'ACTIVE' AND subscriptions.is_internal = 0\n"
        '- "Closed-Won Bookings" -> SUM(crm_opp_hist.amount_usd) '
        "WHERE crm_opp_hist.stage_cd = 'CW_WON'\n",
        encoding="utf-8",
    )
    (spec / "schema" / "subscriptions.json").write_text(
        json.dumps({"columns": {"sub_id": "", "region": "", "status": "", "mrr_usd": "", "is_internal": ""}}),
        encoding="utf-8",
    )
    (spec / "schema" / "crm_opp_hist.json").write_text(
        json.dumps({"columns": {"opp_id": "", "stage_cd": "", "amount_usd": ""}}),
        encoding="utf-8",
    )

    dbt_target = WORK / "target"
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

    golds = []
    for i in range(1, 29):
        qid = f"q{i:02d}"
        if i % 2 == 1:
            golds.append((
                qid, f"Active ARR offset {i}?",
                f"SELECT ROUND(SUM(mrr_usd) * 12 + {i}, 2) FROM subscriptions WHERE status = 'ACTIVE' AND is_internal = 0",
            ))
        else:
            golds.append((
                qid, f"Closed-Won bookings offset {i}?",
                f"SELECT ROUND(SUM(amount_usd) + {i}, 2) FROM crm_opp_hist WHERE stage_cd = 'CW_WON'",
            ))

    curate_ids, holdout_ids = split_golds([g[0] for g in golds], 0.43, 0)
    ho_list = list(holdout_ids)
    cu_list = list(curate_ids)
    ho_stay_right = set(ho_list[:3])
    ho_broke = {ho_list[3]}
    cu_stay_right = set(cu_list[:5])
    cu_stay_wrong = set(cu_list[5:6])

    ctrl_rows, treat_rows = [], []
    for idx, (qid, _q, gold) in enumerate(golds, start=1):
        wrong = (
            f"SELECT ROUND(SUM(mrr_usd) * 12 + {idx}, 2) FROM subscriptions"
            if idx % 2 == 1
            else f"SELECT ROUND(SUM(amount_usd) + {idx}, 2) FROM crm_opp_hist"
        )
        extra = (
            f"SELECT 'ACTIVE' AS status, ROUND(SUM(mrr_usd) * 12 + {idx}, 2) FROM subscriptions WHERE status = 'ACTIVE' AND is_internal = 0"
            if idx % 2 == 1
            else f"SELECT 'CW_WON' AS stage_cd, ROUND(SUM(amount_usd) + {idx}, 2) FROM crm_opp_hist WHERE stage_cd = 'CW_WON'"
        )
        if qid in ho_stay_right or qid in cu_stay_right:
            ctrl_rows.append((qid, gold))
            treat_rows.append((qid, gold))
        elif qid in ho_broke:
            ctrl_rows.append((qid, gold))
            treat_rows.append((qid, extra))
        elif qid in cu_stay_wrong:
            ctrl_rows.append((qid, wrong))
            treat_rows.append((qid, wrong))
        else:
            ctrl_rows.append((qid, wrong))
            treat_rows.append((qid, gold))

    _write_csv(WORK / "golds.csv", ["id", "question", "gold_sql"], golds)
    _write_csv(WORK / "ctrl.csv", ["id", "pred_sql"], ctrl_rows)
    _write_csv(WORK / "treat.csv", ["id", "pred_sql"], treat_rows)
    return 0


def beat1() -> int:
    t0 = time.perf_counter()
    res = subprocess.run(
        [CLI, "lint", "--spec", str(WORK / "spec"), "--dbt", str(WORK), "--json"],
        capture_output=True, text=True, check=False,
    )
    dt = time.perf_counter() - t0
    data = json.loads(res.stdout)
    conflict = next(f for f in data["findings"] if f["check"] == "cross-layer metric conflict")
    print(
        f"  {RED}✗ REFUSE{RESET}  {BOLD}{conflict['check']}{RESET}  "
        f"{YELLOW}{conflict['where']}{RESET}  {DIM}· 0 LLM calls · {dt:.2f}s{RESET}"
    )
    print(f"  {DIM}dbt: status IN ('ACTIVE', 'TRIAL')   spec: status = 'ACTIVE' AND is_internal = 0{RESET}\n")
    return 0


def beat2() -> int:
    round_json = WORK / "round.json"
    att_json = WORK / "att.json"
    res = subprocess.run(
        [
            CLI, "--workspace", str(WORK / "ws"),
            "round",
            "--db", str(WORK / "finance.duckdb"),
            "--spec", str(WORK / "spec"),
            "--golds", str(WORK / "golds.csv"),
            "--predictions-control", str(WORK / "ctrl.csv"),
            "--predictions-treatment", str(WORK / "treat.csv"),
            "--holdout-share", "0.43", "--seed", "0",
            "--target-lift", "50", "--yes", "--budget", "1",
            "--out", str(round_json),
            "--attestation-out", str(att_json),
            "--sign-key", "demo-ci-hmac-key",
        ],
        capture_output=True, text=True, check=True,
    )
    _ = res
    ver = subprocess.run(
        [CLI, "verify-attestation", str(att_json), "--sign-key", "demo-ci-hmac-key", "--require-signature", "--json"],
        capture_output=True, text=True, check=True,
    )
    v_ok = json.loads(ver.stdout)["verified"]
    rd = json.loads(round_json.read_text(encoding="utf-8"))["round"]
    base_pct = 100.0 * rd["without_rate"]
    cand_pct = 100.0 * rd["with_rate"]
    lift_pp = rd["lift_pp"]
    ci_lo = rd["ci_low_pp"]
    ci_hi = rd["ci_high_pp"]
    pval = rd["p_value"]
    n_ho = rd["n_scored_holdout"]
    seal_txt = f"{GREEN}HMAC-SHA256 SEAL VERIFIED{RESET}" if v_ok else f"{RED}SEAL INVALID{RESET}"

    def _bar(pct: float, color: str) -> str:
        filled = max(1, round(pct / 5.0))
        return f"{color}{'█' * filled}{DIM}{'░' * (20 - filled)}{RESET}"

    print(f"  baseline {base_pct:5.1f}%  {_bar(base_pct, YELLOW)}")
    print(f"  context  {cand_pct:5.1f}%  {_bar(cand_pct, GREEN)}  {GREEN}+{lift_pp:.1f} pts{RESET}  {DIM}95% CI [+{ci_lo:.1f}, +{ci_hi:.1f}]{RESET}")
    print(f"  {GREEN}✓ {rd['verdict']}{RESET} · p = {pval:.4f} · {n_ho} held-out questions · {seal_txt}\n")
    return 0


def beat3() -> int:
    msgs = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
    ]) + "\n"
    res = subprocess.run(
        [CLI, "serve-mcp", "--spec", str(WORK / "spec"), "--attestation", str(WORK / "att.json")],
        input=msgs, capture_output=True, text=True, check=True,
    )
    replies = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
    info = replies[0]["result"]["serverInfo"]
    tools = [t["name"] for t in replies[1]["result"]["tools"]]
    arm_id = info["arm_id"][:8]
    print(f"  {GREEN}✓ Certified MCP server listening on stdio{RESET} {DIM}({len(tools)} tools · arm {arm_id} · local only){RESET}")
    print(f"  {CYAN}tools:{RESET} {DIM}{' · '.join(tools[:4])}{RESET}")
    print(f"         {DIM}{' · '.join(tools[4:])}{RESET}")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    raise SystemExit({"setup": setup, "beat1": beat1, "beat2": beat2, "beat3": beat3}[cmd]())
