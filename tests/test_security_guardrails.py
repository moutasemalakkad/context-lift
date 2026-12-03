# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Targeted security and guardrail tests for v0.2.0 Milestone 1 core modules.

Covers:
- VER-01 / G-01 / F-03 / U-04 / U-15: confirm.py real PTY, CI approval token,
  strict budget validation, explicit $0.00 offline replay path.
- F-02 / G-03: backends.py 16-thread concurrent budget reservation lock and
  shell=False command_backend injection resistance.
- G-04 / F-02: judge.py allow_rows default raw-row withholding, missing-columns
  prompt fix, and budget_usd enforcement.
- G-05: provenance.py recursive nested dict/list validation and >80 char refusal
  in gate_rows; share.py ensure_ascii=False Unicode and token leak scanning;
  secret_scan.py NUL-delimited `git ls-files -z` with spaces in filenames.
- G-02 / F-09 / S3: ledger.py atomic flock-protected recording, default
  workspace ledger path, and scored-only recording (no 0-read pre-flight writes).
- O-02: csv_safe.py OWASP CSV formula injection neutralization and guard strip.
- VER-01 / G-04 / G-05 / O-01: docs/SECURITY-AND-DATA.md honesty and style checks.
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import os
import pathlib
import pty
import re
import select
import stat
import subprocess
import sys
import threading
import time
import types

import pytest

from context_lift.backends import (
    _raw_cost_usd,
    command_backend,
    echo_backend,
    gemini_backend,
    price_table,
)
from context_lift.confirm import (
    APPROVAL_EXPECTED_ENV,
    APPROVAL_SECRET_ENV,
    APPROVAL_TOKEN_ENV,
    RUN_WORD,
    ask_tty,
    confirm_holdout_read,
    confirm_paid,
    make_approval_token,
    validate_budget,
    verify_approval_token,
)
from context_lift.csv_safe import (
    csv_safe_cell,
    csv_safe_row,
    needs_csv_guard,
    strip_csv_guard,
    strip_csv_guard_row,
)
from context_lift.judge import build_judge_prompt, judge
from context_lift.ledger import (
    DEFAULT_LEDGER_FILENAME,
    read_ledger,
    record_reads,
    record_scored_reads,
    workspace_ledger_path,
)
from context_lift.provenance import MAX_STRING, check_payload, gate_rows
from context_lift.secret_scan import load_patterns, run_scan, tree_hits
from context_lift.share import Pseudonyms, export, find_leaks

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src"


# ---------------------------------------------------------------------------
# 1. confirm.py: real PTY, budget validation, offline $0.00 path, CI token


def _run_in_pty(tmp_path: pathlib.Path, input_bytes: bytes, child_expr: str) -> dict:
    """Run a child Python snippet attached to a real controlling PTY (/dev/tty)."""
    result_file = tmp_path / "pty_result.json"
    child_code = (
        "import fcntl, json, pathlib, sys, termios\n"
        "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
        f"sys.path.insert(0, {str(SRC)!r})\n"
        "from context_lift.confirm import ask_tty, confirm_paid, confirm_holdout_read\n"
        f"res = ({child_expr})\n"
        f"pathlib.Path({str(result_file)!r}).write_text(json.dumps(res), encoding='utf-8')\n"
    )
    master_fd, slave_fd = pty.openpty()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    env.pop(APPROVAL_TOKEN_ENV, None)
    env.pop(APPROVAL_SECRET_ENV, None)
    env.pop(APPROVAL_EXPECTED_ENV, None)

    proc = subprocess.Popen(
        [sys.executable, "-c", child_code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        start_new_session=True,
        close_fds=True,
        env=env,
    )
    os.close(slave_fd)

    buf = b""
    sent = False
    deadline = time.monotonic() + 10.0
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                buf += chunk
                if not sent and (b"to start" in buf or b"enter:" in buf or b"to open" in buf):
                    os.write(master_fd, input_bytes)
                    sent = True
            if proc.poll() is not None and not ready:
                break
        proc.wait(timeout=5)
    finally:
        os.close(master_fd)

    assert proc.returncode == 0, f"PTY child failed (rc={proc.returncode}): {buf.decode('utf-8', 'replace')}"
    return json.loads(result_file.read_text(encoding="utf-8"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX /dev/tty and pty.openpty() test")
def test_ask_tty_works_on_real_pty_and_handles_crlf(tmp_path):
    """Separate read/write handles on /dev/tty work on a real PTY without r+ seek errors."""
    res_lf = _run_in_pty(
        tmp_path / "lf" if not (tmp_path / "lf").mkdir() else tmp_path / "lf",
        b"RUN\n",
        "ask_tty('enter: ')",
    )
    assert res_lf == "RUN"

    res_crlf = _run_in_pty(
        tmp_path / "crlf" if not (tmp_path / "crlf").mkdir() else tmp_path / "crlf",
        b"RUN\r\n",
        "ask_tty('enter: ')",
    )
    assert res_crlf == "RUN"


@pytest.mark.skipif(os.name == "nt", reason="POSIX /dev/tty and pty.openpty() test")
def test_confirm_paid_over_real_pty_accepts_exact_run_and_rejects_wrong_word(tmp_path):
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    ok = _run_in_pty(
        ok_dir,
        b"RUN\n",
        "confirm_paid('cost $1.00', budget=5.0).manifest_entry()",
    )
    assert ok["allowed"] is True
    assert ok["waived"] is False
    assert ok["approval"] == "tty"

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad = _run_in_pty(
        bad_dir,
        b"RUN \n",
        "confirm_paid('cost $1.00', budget=5.0).manifest_entry()",
    )
    assert bad["allowed"] is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX detached session /dev/tty test")
def test_piped_stdin_without_controlling_tty_is_refused(tmp_path):
    """`echo RUN | ...` in a session with no controlling terminal cannot approve."""
    child_code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(SRC)!r})\n"
        "from context_lift.confirm import confirm_paid\n"
        "d = confirm_paid('cost $1.00', budget=5.0)\n"
        "print(json.dumps({'allowed': d.allowed, 'reason': d.reason}))\n"
    )
    env = dict(os.environ)
    env.pop(APPROVAL_TOKEN_ENV, None)
    env.pop(APPROVAL_SECRET_ENV, None)
    env.pop(APPROVAL_EXPECTED_ENV, None)
    done = subprocess.run(
        [sys.executable, "-c", child_code],
        input="RUN\n",
        capture_output=True,
        text=True,
        start_new_session=True,
        env=env,
        timeout=10,
    )
    assert done.returncode == 0, done.stderr
    data = json.loads(done.stdout)
    assert data["allowed"] is False
    assert "no controlling terminal" in data["reason"]


@pytest.mark.parametrize("bad_budget", [0, 0.0, -0.01, -5.0, float("nan"), float("inf"), float("-inf"), True, False])
def test_confirm_paid_rejects_invalid_budgets_across_all_approval_paths(bad_budget, monkeypatch):
    """Zero, negative, NaN, infinite, and bool budgets are ALWAYS refused on paid calls."""
    monkeypatch.delenv(APPROVAL_TOKEN_ENV, raising=False)
    monkeypatch.delenv(APPROVAL_SECRET_ENV, raising=False)
    monkeypatch.delenv(APPROVAL_EXPECTED_ENV, raising=False)

    with pytest.raises(ValueError):
        validate_budget(bad_budget)

    assert not confirm_paid("cost", budget=bad_budget, yes=True)
    assert not confirm_paid("cost", budget=bad_budget, yes=False, ask=lambda _: RUN_WORD)
    assert not confirm_paid(
        "cost",
        budget=bad_budget,
        approval_token="tok",
        expected_token="tok",
    )


def test_free_and_offline_zero_dollar_paths_bypass_tty_and_yes():
    """$0.00 offline replay does not demand /dev/tty or --yes --budget."""
    def must_not_prompt(_prompt):
        raise AssertionError("free/offline path must not prompt /dev/tty")

    d1 = confirm_paid("offline replay ($0.00)", free=True, ask=must_not_prompt)
    assert d1.allowed and not d1.waived and d1.budget == 0.0

    d2 = confirm_paid("offline replay", budget=0.0, free=True, ask=must_not_prompt)
    assert d2.allowed and d2.budget == 0.0

    d3 = confirm_paid(
        "offline replay",
        estimated_usd=0.0,
        offline_replay=True,
        ask=must_not_prompt,
    )
    assert d3.allowed and d3.budget == 0.0

    # Non-zero offline replay (e.g. CSV runner over BigQuery) is NOT free.
    d4 = confirm_paid(
        "bq replay ($1.50)",
        estimated_usd=1.50,
        offline_replay=True,
        ask=lambda _: "",
    )
    assert not d4.allowed

    # Negative / NaN / inf budgets are still refused even on free=True.
    for bad in (-1.0, float("nan"), float("inf")):
        assert not confirm_paid("offline", budget=bad, free=True, ask=must_not_prompt)


def test_ci_approval_token_hmac_and_expected_verification(monkeypatch):
    secret = "ci-signing-secret-2026"
    token_5 = make_approval_token(secret, "paid:5.00")

    assert verify_approval_token(token_5, secret=secret, scope="paid:5.00")
    assert not verify_approval_token(token_5, secret=secret, scope="paid:10.00")
    assert not verify_approval_token("wrong", secret=secret, scope="paid:5.00")
    assert not verify_approval_token(token_5)  # no secret or expected_token

    monkeypatch.setenv(APPROVAL_SECRET_ENV, secret)
    monkeypatch.setenv(APPROVAL_TOKEN_ENV, token_5)

    # Matching scope approves without TTY and records waived without leaking secret/token.
    ok = confirm_paid("cost $2.00", budget=5.0, argv=["generate", "--budget", "5"], ask=lambda _: "")
    assert ok.allowed and ok.waived and ok.approval == "token"
    manifest = ok.manifest_entry()
    serialized = json.dumps(manifest)
    assert secret not in serialized
    assert token_5 not in serialized
    assert manifest["budget_usd"] == 5.0

    # Tampered budget ceiling mismatches HMAC scope and is refused.
    tampered = confirm_paid("cost $2.00", budget=50.0, ask=lambda _: "")
    assert not tampered.allowed

    # Configured secret prevents --yes alone from bypassing token verification.
    monkeypatch.delenv(APPROVAL_TOKEN_ENV)
    bypass = confirm_paid("cost $2.00", budget=5.0, yes=True)
    assert not bypass.allowed

    # Unverified token with no secret or expected value is refused.
    monkeypatch.delenv(APPROVAL_SECRET_ENV)
    monkeypatch.setenv(APPROVAL_TOKEN_ENV, "unverified-token")
    unverified = confirm_paid("cost $2.00", budget=5.0, ask=lambda _: RUN_WORD)
    assert not unverified.allowed

    # Expected-token constant-time verification works directly too.
    monkeypatch.delenv(APPROVAL_TOKEN_ENV)
    expected_ok = confirm_paid(
        "cost $2.00",
        budget=5.0,
        approval_token="ci-one-time-tok",
        expected_token="ci-one-time-tok",
        ask=lambda _: "",
    )
    assert expected_ok.allowed and expected_ok.waived

    # Holdout read token verification scoped to workspace name.
    h_tok = make_approval_token(secret, "holdout:ws-alpha")
    h_ok = confirm_holdout_read(
        "ws-alpha",
        reads_so_far=1,
        approval_token=h_tok,
        approval_secret=secret,
        ask=lambda _: "",
    )
    assert h_ok.allowed and h_ok.waived and "no longer a holdout" in h_ok.reason

    h_wrong_ws = confirm_holdout_read(
        "ws-beta",
        reads_so_far=1,
        approval_token=h_tok,
        approval_secret=secret,
        ask=lambda _: "",
    )
    assert not h_wrong_ws.allowed

    with pytest.raises(ValueError):
        confirm_holdout_read("ws-alpha", reads_so_far=-1)


# ---------------------------------------------------------------------------
# 2. backends.py: 16-thread concurrent budget lock & shell=False


def _install_fake_genai(monkeypatch, handler):
    """Install a stand-in google.genai whose generate_content delegates to `handler`."""
    class APIError(Exception):
        def __init__(self, code: int):
            super().__init__(f"HTTP {code}")
            self.code = code

    class Models:
        def generate_content(self, **kwargs):
            return handler(**kwargs)

        def count_tokens(self, **kwargs):
            return types.SimpleNamespace(total_tokens=10)

    class Client:
        def __init__(self, **kwargs):
            self.models = Models()

    class HttpOptions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class ThinkingConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class GenerateContentConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = Client
    fake_genai.errors = types.SimpleNamespace(APIError=APIError)
    fake_genai.types = types.SimpleNamespace(
        HttpOptions=HttpOptions,
        ThinkingConfig=ThinkingConfig,
        GenerateContentConfig=GenerateContentConfig,
    )
    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)


def test_gemini_backend_16_thread_concurrent_budget_never_overshoots(monkeypatch):
    """16 concurrent threads racing against a tight budget NEVER overshoot budget_usd."""
    rpc_lock = threading.Lock()
    rpc_calls = {"count": 0}

    def slow_rpc(**kwargs):
        time.sleep(0.015)
        with rpc_lock:
            rpc_calls["count"] += 1
        meta = types.SimpleNamespace(
            prompt_token_count=40,
            candidates_token_count=100,
            thoughts_token_count=0,
            cached_content_token_count=0,
        )
        return types.SimpleNamespace(text="SELECT 1", usage_metadata=meta)

    _install_fake_genai(monkeypatch, slow_rpc)
    backend = gemini_backend(
        model="gemini-2.5-flash",
        project="test-proj",
        max_output_tokens=100,
        thinking_budget=0,
    )
    # Prompt "SELECT 1" -> est_prompt=8+32=40, est_output=100 -> worst-case=$0.14/call.
    # Actual RPC also bills 40 + 100 tokens -> $0.14/call.
    # Budget $0.45 allows at most 3 calls ($0.42); 4th ($0.56) MUST be blocked.
    backend.prices = {
        "model": "test",
        "input_per_million_usd": 1000.0,
        "output_per_million_usd": 1000.0,
        "as_of": "2026-09-01",
    }
    backend.budget_usd = 0.45

    n_threads = 16
    barrier = threading.Barrier(n_threads)

    def worker(_idx: int) -> str:
        barrier.wait()
        return backend("SELECT 1")

    with concurrent.futures.ThreadPoolExecutor(max_workers=n_threads) as pool:
        results = list(pool.map(worker, range(n_threads)))

    actual_spent = _raw_cost_usd(
        backend.prices,
        backend.usage["prompt_tokens"],
        backend.usage["output_tokens"],
        backend.usage["thought_tokens"],
    )
    assert actual_spent is not None
    assert actual_spent <= backend.budget_usd
    assert rpc_calls["count"] == 3
    assert backend.usage["calls"] == 3
    assert backend.usage["stopped_at_budget"] is True
    assert sum(1 for r in results if r == "SELECT 1") == 3
    assert sum(1 for r in results if r == "") == 13


def test_gemini_backend_16_thread_reconciles_below_worst_case_without_deadlock(monkeypatch):
    """When actual cost is lower than worst-case reservation, threads reconcile cleanly."""
    def cheap_rpc(**kwargs):
        time.sleep(0.005)
        meta = types.SimpleNamespace(
            prompt_token_count=10,
            candidates_token_count=40,
            thoughts_token_count=0,
            cached_content_token_count=0,
        )
        return types.SimpleNamespace(text="SELECT 1", usage_metadata=meta)

    _install_fake_genai(monkeypatch, cheap_rpc)
    backend = gemini_backend(
        model="gemini-2.5-flash",
        project="test-proj",
        max_output_tokens=100,
        thinking_budget=0,
    )
    # Worst-case = $0.14/call, actual = $0.05/call, budget = $0.35.
    # Up to 2 can reserve concurrently (0.28 <= 0.35); after reconciliation,
    # 5 calls succeed ($0.25) and 6th cannot reserve (0.25 + 0.14 = 0.39 > 0.35).
    backend.prices = {
        "model": "test",
        "input_per_million_usd": 1000.0,
        "output_per_million_usd": 1000.0,
        "as_of": "2026-09-01",
    }
    backend.budget_usd = 0.35

    barrier = threading.Barrier(16)

    def worker(_idx: int) -> str:
        barrier.wait()
        return backend("SELECT 1")

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(worker, range(16)))

    actual_spent = _raw_cost_usd(
        backend.prices,
        backend.usage["prompt_tokens"],
        backend.usage["output_tokens"],
        backend.usage["thought_tokens"],
    )
    assert actual_spent is not None
    assert actual_spent <= backend.budget_usd
    assert backend.usage["calls"] == 5
    assert sum(1 for r in results if r == "SELECT 1") == 5
    assert backend.usage["stopped_at_budget"] is True


def test_gemini_backend_releases_reservation_on_rpc_exception(monkeypatch):
    """A failed RPC must release its cost reservation in `finally`."""
    attempts = {"n": 0}

    def flaky_rpc(**kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("transient transport drop")
        meta = types.SimpleNamespace(
            prompt_token_count=20,
            candidates_token_count=50,
            thoughts_token_count=0,
            cached_content_token_count=0,
        )
        return types.SimpleNamespace(text="SELECT 42", usage_metadata=meta)

    _install_fake_genai(monkeypatch, flaky_rpc)
    backend = gemini_backend(
        model="gemini-2.5-flash",
        project="test-proj",
        max_output_tokens=100,
        thinking_budget=0,
    )
    backend.prices = {
        "model": "test",
        "input_per_million_usd": 1000.0,
        "output_per_million_usd": 1000.0,
        "as_of": "2026-09-01",
    }
    # Only room for ONE worst-case reservation ($0.14).
    backend.budget_usd = 0.15

    with pytest.raises(RuntimeError, match="transient transport drop"):
        backend("SELECT 1")

    # Reservation was released in finally, so the next call succeeds.
    assert backend("SELECT 1") == "SELECT 42"
    assert backend.usage["calls"] == 1


@pytest.mark.parametrize("bad_budget", [0, -1.0, float("nan"), float("inf")])
def test_gemini_and_echo_backends_refuse_invalid_budgets(monkeypatch, bad_budget):
    called = {"n": 0}

    def should_not_run(**kwargs):
        called["n"] += 1
        raise AssertionError("RPC must not run with invalid budget")

    _install_fake_genai(monkeypatch, should_not_run)
    gem = gemini_backend(model="gemini-2.5-flash", project="p", budget_usd=bad_budget)
    assert gem("SELECT 1") == ""
    assert gem.usage["stopped_at_budget"] is True
    assert called["n"] == 0

    echo = echo_backend("SELECT 1")
    echo.prices = price_table("gemini-2.5-flash")
    echo.budget_usd = bad_budget
    assert echo("SELECT 1") == ""
    assert echo.usage["stopped_at_budget"] is True
    assert echo.usage["calls"] == 0


def test_command_backend_uses_shell_false_and_blocks_shell_injection(tmp_path):
    """Shell metacharacters must never execute injected commands."""
    marker = tmp_path / "pwned.txt"
    runner = tmp_path / "agent.py"
    runner.write_text("import sys; print('SELECT 1')\n", encoding="utf-8")

    # Semicolon injection: shell=False passes extra tokens as literal args, not shell commands.
    inj_semi = command_backend(f"{sys.executable} {runner}; touch {marker}")
    inj_semi("{}")
    assert not marker.exists()

    # && injection with echo: treated as literal arguments to echo.
    inj_and = command_backend(f"/bin/echo hi && touch {marker}")
    out = inj_and("{}")
    assert not marker.exists()
    assert "&&" in out or out == ""

    # Empty, whitespace, and malformed-quote commands are rejected cleanly.
    with pytest.raises(ValueError):
        command_backend("")
    with pytest.raises(ValueError):
        command_backend("   ")
    with pytest.raises(ValueError):
        command_backend("python3 'unclosed quote")

    # Quoted path containing spaces works cleanly via shlex.split with shell=False.
    spaced_dir = tmp_path / "my runner dir"
    spaced_dir.mkdir()
    spaced_script = spaced_dir / "my agent.py"
    spaced_script.write_text("import sys; print('SELECT 7')\n", encoding="utf-8")
    ok_runner = command_backend(f'"{sys.executable}" "{spaced_script}"')
    assert ok_runner("{}").strip() == "SELECT 7"


# ---------------------------------------------------------------------------
# 3. judge.py: allow_rows egress guard, missing-columns prompt, budget_usd


def test_judge_withholds_raw_pii_rows_by_default_and_allows_explicit_opt_in():
    gold_rows = [{"email": "alice@secret.corp", "ssn": "123-45-6789", "salary": 250000}]
    pred_rows = [{"email": "bob@secret.corp", "ssn": "987-65-4321", "salary": 180000}]

    default_prompt = build_judge_prompt(
        "list employees",
        "SELECT email, ssn, salary FROM emp",
        "SELECT email, ssn, salary FROM emp WHERE active = 1",
        gold_rows,
        pred_rows,
    )
    for secret_val in ("alice@secret.corp", "123-45-6789", "250000", "bob@secret.corp", "987-65-4321"):
        assert secret_val not in default_prompt
    assert "1 row(s)" in default_prompt
    assert "email: str" in default_prompt
    assert "raw cell values withheld" in default_prompt

    # judge() default allow_rows=False sends the redacted prompt to backend.
    seen = {}

    def capture(prompt):
        seen["prompt"] = prompt
        return "VERDICT: NOT_EQUIVALENT\nREASON: different filter"

    v = judge("list employees", "SELECT 1", "SELECT 2", gold_rows, pred_rows, capture)
    assert not v.equivalent
    assert "alice@secret.corp" not in seen["prompt"]
    assert "123-45-6789" not in seen["prompt"]

    # Explicit opt-in allow_rows=True includes raw rows.
    opt_in_prompt = build_judge_prompt(
        "list employees",
        "SELECT email, ssn, salary FROM emp",
        "SELECT email, ssn, salary FROM emp WHERE active = 1",
        gold_rows,
        pred_rows,
        allow_rows=True,
    )
    assert "alice@secret.corp" in opt_in_prompt
    assert "bob@secret.corp" in opt_in_prompt


def test_judge_prompt_does_not_excuse_missing_columns():
    prompt = build_judge_prompt(
        "revenue by region",
        "SELECT region, SUM(rev) FROM sales GROUP BY region",
        "SELECT SUM(rev) FROM sales",
        [{"region": "EU", "rev": 10}],
        [{"rev": 10}],
    )
    assert "extra or missing columns" not in prompt
    assert "missing requested columns" in prompt
    assert "NOT_EQUIVALENT" in prompt


def test_judge_enforces_budget_usd_cleanly():
    reply = "VERDICT: EQUIVALENT\nREASON: same"
    backend = echo_backend(reply)
    backend.prices = {
        "model": "test",
        "input_per_million_usd": 10_000.0,
        "output_per_million_usd": 10_000.0,
        "as_of": "2026-09-01",
    }
    prompt = build_judge_prompt("q?", "SELECT 1", "SELECT 2", [{"a": 1}], [{"a": 2}])
    one_call_cost = _raw_cost_usd(
        backend.prices,
        backend.count_tokens(prompt),
        backend.count_tokens(reply),
    )
    assert one_call_cost is not None and one_call_cost > 0
    cap = round(one_call_cost * 1.5, 4)

    # Cap at 1.5x one-call cost: allows 1st call, blocks 2nd call cleanly.
    v1 = judge("q?", "SELECT 1", "SELECT 2", [{"a": 1}], [{"a": 2}], backend, budget_usd=cap)
    assert v1.equivalent is True
    assert backend.usage["calls"] == 1

    v2 = judge("q?", "SELECT 1", "SELECT 2", [{"a": 1}], [{"a": 2}], backend, budget_usd=cap)
    assert v2.equivalent is False
    assert v2.verdict == ""
    assert "budget" in v2.reason.lower()
    assert backend.usage["calls"] == 1

    # Invalid budget fails closed with 0 calls.
    fresh = echo_backend(reply)
    for bad in (0.0, -1.0, float("nan"), float("inf")):
        vb = judge("q?", "SELECT 1", "SELECT 2", [], [], fresh, budget_usd=bad)
        assert vb.equivalent is False and vb.verdict == ""
    assert fresh.usage["calls"] == 0


# ---------------------------------------------------------------------------
# 4. provenance.py: recursive validation & >80 char refusal in gate_rows


def test_provenance_recursively_refuses_long_strings_in_nested_structures():
    long_prose = "SELECT customer_id, net_revenue FROM secret_prod.dw.orders WHERE year = 2026 ORDER BY 2 DESC"
    assert len(long_prose) > MAX_STRING

    nested_cases = [
        {"gates": [long_prose]},
        {"gates": [[long_prose]]},
        {"gates": [{"nested": {"detail": long_prose}}]},
        {"gates": [{"nested": [{"deep": long_prose}]}]},
        {"gates": [{long_prose: True}]},
        {"gates": (long_prose,)},
    ]
    for payload in nested_cases:
        with pytest.raises(SystemExit) as refused:
            check_payload(payload)
        assert "prose" in str(refused.value)


def test_provenance_gate_rows_refuses_over_80_chars_instead_of_truncating():
    exact_80 = "g" * MAX_STRING
    assert gate_rows([(exact_80, True, "long detail stays home")]) == [
        {"name": exact_80, "passed": True}
    ]

    over_80 = "g" * (MAX_STRING + 1)
    with pytest.raises(SystemExit) as refused:
        gate_rows([(over_80, True, "detail")])
    assert "Refusing rather than truncating" in str(refused.value)


# ---------------------------------------------------------------------------
# 5. share.py: ensure_ascii=False & substring/token leak scan


def test_share_catches_non_ascii_and_embedded_and_segment_leaks(tmp_path):
    # Non-ASCII customer name previously bypassed json.dumps(ensure_ascii=True).
    assert find_leaks({"reason": "failed on Müller_GmbH"}, ["Müller_GmbH"]) == ["Müller_GmbH"]
    assert find_leaks({"reason": "failed on müller_gmbh"}, ["MÜLLER_GMBH"]) == ["MÜLLER_GMBH"]
    assert find_leaks({"reason": "table=東京売上_2026"}, ["東京売上"]) == ["東京売上"]

    # Unicode NFC vs NFD normalization.
    assert find_leaks({"reason": "failed on Cafe\u0301"}, ["Caf\u00e9"]) == ["Caf\u00e9"]

    # Embedded substring leak.
    assert find_leaks({"reason": "err_acme-prod_99"}, ["acme-prod"]) == ["acme-prod"]

    # Leaked segment of a qualified table identifier.
    names = Pseudonyms()
    names.alias("acme-prod.dw.fct_sales")
    with pytest.raises(SystemExit):
        export(
            {"verdict": "REAL GAIN", "reason": "outlier in fct_sales"},
            names=names,
        )

    # Non-ASCII names round-trip cleanly with ensure_ascii=False.
    non_ascii = Pseudonyms()
    non_ascii.alias("müller.dw.café_orders")
    save_path = tmp_path / "pseudonyms.json"
    non_ascii.save(save_path)
    raw_json = save_path.read_text(encoding="utf-8")
    assert "müller.dw.café_orders" in raw_json
    assert "\\u00fc" not in raw_json
    assert Pseudonyms.load(save_path).alias("müller.dw.café_orders") == "table_1"


# ---------------------------------------------------------------------------
# 6. ledger.py: atomic flock updates, default workspace ledger, scored-only


def test_ledger_default_workspace_path_and_no_preflight_zero_read_writes(tmp_path):
    ws = tmp_path / "ws"
    default_path = workspace_ledger_path(ws)
    assert default_path == ws / DEFAULT_LEDGER_FILENAME
    assert workspace_ledger_path(ws, tmp_path / "custom.json") == tmp_path / "custom.json"
    assert workspace_ledger_path(None) is None

    # Pre-flight / scored=False / empty ids must NOT create or modify the ledger.
    assert record_reads(default_path, ["q1", "q2"], scored=False) == {}
    assert not default_path.exists()

    assert record_reads(default_path, []) == {}
    assert not default_path.exists()

    assert record_scored_reads(default_path, []) == {}
    assert not default_path.exists()

    # Once scored, records once per distinct id (deduplicating k>1 repeats in a pass).
    counts = record_scored_reads(default_path, ["q1", "q1", "q2"])
    assert counts == {"q1": 1, "q2": 1}
    assert read_ledger(default_path) == {"q1": 1, "q2": 1}

    if os.name != "nt":
        mode = stat.S_IMODE(default_path.stat().st_mode)
        assert mode == 0o600


def test_ledger_concurrent_updates_are_atomic_and_lossless(tmp_path):
    ledger_file = tmp_path / "holdout_ledger.json"
    n_workers = 12
    barrier = threading.Barrier(n_workers)

    def bump(i: int) -> None:
        barrier.wait()
        record_reads(ledger_file, ["shared_q", f"q_{i}"])

    with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as pool:
        list(pool.map(bump, range(n_workers)))

    final = read_ledger(ledger_file)
    assert final["shared_q"] == n_workers
    for i in range(n_workers):
        assert final[f"q_{i}"] == 1


# ---------------------------------------------------------------------------
# 7. csv_safe.py: OWASP CSV formula injection neutralization


@pytest.mark.parametrize(
    "payload",
    [
        "=SUM(A1:A2)",
        "+cmd|' /C calc'!A0",
        "-2+3+cmd|' /C calc'!A0",
        "@SUM(1+1)*cmd|' /C calc'!A0",
        "\t=1+1",
        "\r=1+1",
        "\n=1+1",
        "  =1+1",
        " \t +HYPERLINK(\"http://evil\")",
        "   -1+1",
        "   @SUM(A1)",
    ],
)
def test_csv_safe_cell_neutralizes_owasp_vectors_and_roundtrips_guard(payload):
    assert needs_csv_guard(payload)
    safe = csv_safe_cell(payload)
    assert safe == "'" + payload
    assert strip_csv_guard(safe) == payload


def test_csv_safe_preserves_ordinary_text_numbers_and_skipped_sql_columns():
    assert csv_safe_cell("normal text") == "normal text"
    assert csv_safe_cell("") == ""
    assert csv_safe_cell(None) == ""
    assert csv_safe_cell("'Complete'") == "'Complete'"
    assert strip_csv_guard("'Complete'") == "'Complete'"
    assert strip_csv_guard("SELECT * FROM t WHERE status = 'Complete'") == (
        "SELECT * FROM t WHERE status = 'Complete'"
    )

    # Numeric values stay numeric by default, guarded when requested.
    assert csv_safe_cell(-2.5) == -2.5
    assert csv_safe_cell(-2.5, guard_numbers=True) == "'-2.5"

    row = {
        "id": "q1",
        "question": "=HYPERLINK(\"http://evil\")",
        "gold_sql": "-- comment\nSELECT 1",
        "notes": "+notes",
        "lift_pp": -3.2,
    }
    guarded = csv_safe_row(row, skip_columns=("gold_sql",))
    assert guarded["question"] == "'=HYPERLINK(\"http://evil\")"
    assert guarded["gold_sql"] == "-- comment\nSELECT 1"
    assert guarded["notes"] == "'+notes"
    assert guarded["lift_pp"] == -3.2

    restored = strip_csv_guard_row(guarded, columns=("question", "notes"))
    assert restored["question"] == '=HYPERLINK("http://evil")'
    assert restored["notes"] == "+notes"
    assert restored["gold_sql"] == "-- comment\nSELECT 1"

    seq = csv_safe_row(["q1", "=1+1", -4.0])
    assert seq == ["q1", "'=1+1", -4.0]


# ---------------------------------------------------------------------------
# 8. secret_scan.py & scripts/scan_for_secrets.py: filenames with spaces


def test_secret_scan_handles_filenames_with_spaces_and_non_ascii(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)

    spaced = repo / "customer notes 2026.txt"
    spaced.write_text("clean line\nproject = ACME-SECRET-42\n", encoding="utf-8")
    non_ascii = repo / "café report 2026.txt"
    non_ascii.write_text("value = ACME-SECRET-99\n", encoding="utf-8")

    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    pat_file = tmp_path / "patterns.txt"
    pat_file.write_text("ACME-SECRET-\\d+\n", encoding="utf-8")
    rules = load_patterns(pat_file)

    hits = tree_hits(rules, repo)
    locations = [where for _pat, where in hits]
    assert any(loc.startswith("customer notes 2026.txt:2:") for loc in locations), locations
    assert any(loc.startswith("café report 2026.txt:1:") for loc in locations), locations

    import importlib.util
    import io
    buf = io.StringIO()
    code = run_scan(repo, pat_file, tree=True, out=buf)
    assert code == 1
    assert "customer notes 2026.txt:2:" in buf.getvalue()

    # Verify scripts/scan_for_secrets.py delegates cleanly to secret_scan.
    spec = importlib.util.spec_from_file_location(
        "scan_for_secrets", ROOT / "scripts" / "scan_for_secrets.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.REPO = repo
    script_hits = mod.tree_hits(rules)
    assert any(where.startswith("customer notes 2026.txt:2:") for _, where in script_hits)


# ---------------------------------------------------------------------------
# 9. docs/SECURITY-AND-DATA.md: threat model honesty & human writing style


def test_security_doc_covers_v02_guardrails_and_uses_plain_prose():
    doc = (ROOT / "docs" / "SECURITY-AND-DATA.md").read_text(encoding="utf-8")

    # Zero em-dashes, zero en-dashes, zero emojis.
    assert "\u2014" not in doc, "em-dash found in docs/SECURITY-AND-DATA.md"
    assert "\u2013" not in doc, "en-dash found in docs/SECURITY-AND-DATA.md"
    assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", doc), (
        "emoji found in docs/SECURITY-AND-DATA.md"
    )

    for required in (
        "PTY",
        "CONTEXTLIFT_APPROVAL_TOKEN",
        "CONTEXTLIFT_APPROVAL_SECRET",
        "--judge-allow-rows",
        "allow_rows=False",
        "0o600",
        "--hash-only-cache",
        "csv_safe_cell",
        "contextlift scan",
        "git ls-files -z",
    ):
        assert required in doc, f"docs/SECURITY-AND-DATA.md missing {required!r}"
