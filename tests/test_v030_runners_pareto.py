# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Offline tests for Phase 1.2: stdlib OpenAI/Anthropic HTTP runners, multi-turn
clarification CommandRunner, telemetry preservation, and paired Pareto metrics."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import urllib.error

import pytest

from context_lift.ablate import ablate
from context_lift.executor import SQLiteExecutor
from context_lift.harness import QuestionResult, evaluate, load_report, save_report
from context_lift.runners import (
    REFUSED,
    AnthropicRunner,
    Arm,
    CommandRunner,
    OpenAICompatRunner,
    Runner,
    Term,
)
from context_lift.runners.openai_compat import read_secret_file


class _FakeHttpResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_openai_compat_runner_answers_tracks_retries_refusals_and_budget():
    calls: list[dict] = []

    def fake_urlopen(req, timeout=120.0):
        body = json.loads(req.data.decode("utf-8"))
        calls.append({"url": req.full_url, "headers": dict(req.header_items()), "body": body})
        n = len(calls)
        if n == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
        if n == 2:
            return _FakeHttpResp({
                "choices": [{"message": {"content": "```sql\nSELECT 42 AS answer\n```"}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 50},
            })
        return _FakeHttpResp({
            "choices": [{"message": {"content": "INSUFFICIENT context to determine fiscal cutoff."}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 20},
        })

    arm = Arm(
        label="rules",
        tables=["orders"],
        terms=[Term("Net revenue", "Exclude CANCELLED orders.")],
    )
    runner = OpenAICompatRunner(
        model="gpt-4o",
        api_key="sk-test-secret",
        base_url="https://proxy.example.local/v1",
        budget_usd=0.0020,
        urlopen_fn=fake_urlopen,
        sleep_fn=lambda _s: None,
    )
    assert isinstance(runner, Runner)
    sheet = runner.cost_sheet(10, 2, 1)
    assert sheet.calls == 20
    assert "warehouse SQL execution is billed separately" in sheet.basis
    assert sheet.usd_estimate is not None and sheet.usd_estimate > 0

    p1 = runner.answer("q1", "What is net revenue?", arm)
    assert p1.pred_sql == "SELECT 42 AS answer"
    assert p1.retries == 1
    assert runner.retries == 1
    assert p1.cost_usd is not None and p1.cost_usd > 0
    assert calls[0]["url"] == "https://proxy.example.local/v1/chat/completions"
    assert "gold_sql" not in calls[0]["body"]["messages"][0]["content"]

    p2 = runner.answer("q2", "What is FY26 revenue?", arm)
    assert p2.is_refusal
    assert p2.pred_sql is None
    assert p2.error_class == REFUSED

    # Spend is now >= $0.0020 -> third call must stop at budget ceiling before HTTP
    p3 = runner.answer("q3", "Another question?", arm)
    assert p3.pred_sql is None
    assert p3.error_class == "budget_exceeded"
    assert len(calls) == 3


def test_anthropic_runner_messages_api_and_url_and_secret_file_hygiene(tmp_path):
    captured: list[dict] = []

    def fake_urlopen(req, timeout=120.0):
        captured.append({"url": req.full_url, "headers": {k.lower(): v for k, v in req.header_items()}})
        return _FakeHttpResp({
            "content": [{"type": "text", "text": "SELECT COUNT(*) FROM orders"}],
            "usage": {"input_tokens": 400, "output_tokens": 40},
        })

    key_file = tmp_path / "anthropic.key"
    key_file.write_text("sk-ant-test-key\n", encoding="utf-8")
    os.chmod(key_file, 0o644)
    with pytest.raises(PermissionError, match="chmod 600"):
        read_secret_file(key_file)

    os.chmod(key_file, 0o600)
    runner = AnthropicRunner(
        model="claude-sonnet-4-20250514",
        key_file=key_file,
        urlopen_fn=fake_urlopen,
        sleep_fn=lambda _s: None,
    )
    assert isinstance(runner, Runner)
    pred = runner.answer("q1", "Count orders", Arm(label="base", tables=["orders"]))
    assert pred.pred_sql == "SELECT COUNT(*) FROM orders"
    assert captured[0]["url"] == "https://api.anthropic.com/v1/messages"
    assert captured[0]["headers"]["x-api-key"] == "sk-ant-test-key"
    assert captured[0]["headers"]["anthropic-version"] == "2023-06-01"

    with pytest.raises(ValueError, match="http:// or https://"):
        OpenAICompatRunner(model="llama3", base_url="file:///etc/passwd", api_key="x")


def test_command_runner_multiturn_clarification_loop_answers_from_arm_only(tmp_path):
    agent_script = tmp_path / "clarifying_agent.py"
    agent_script.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        "assert 'gold_sql' not in req\n"
        "if req.get('turn', 1) == 1:\n"
        "    print(json.dumps({\n"
        "        'sql': None,\n"
        "        'clarification_asked': True,\n"
        "        'turns': 1,\n"
        "        'tool_calls': [{'name': 'inspect_schema'}],\n"
        "        'cost_usd': 0.005,\n"
        "        'note': 'Which statuses are excluded from net revenue?'\n"
        "    }))\n"
        "else:\n"
        "    ans = req.get('clarification_answer', '')\n"
        "    assert 'CANCELLED' in ans\n"
        "    print(json.dumps({\n"
        "        'sql': \"SELECT SUM(amount) FROM orders WHERE status != 'CANCELLED'\",\n"
        "        'turns': 1,\n"
        "        'tool_calls': [{'name': 'run_dry_check'}],\n"
        "        'cost_usd': 0.007\n"
        "    }))\n",
        encoding="utf-8",
    )

    arm = Arm(
        label="finance",
        tables=["orders"],
        terms=[Term("Net revenue", "Exclude CANCELLED orders from amount.")],
    )
    runner = CommandRunner([sys.executable, str(agent_script)], max_turns=3)
    pred = runner.answer("q1", "What is net revenue?", arm)
    assert pred.pred_sql == "SELECT SUM(amount) FROM orders WHERE status != 'CANCELLED'"
    assert pred.turns == 2
    assert len(pred.tool_calls) == 2
    assert pred.clarification_asked is True
    assert abs((pred.cost_usd or 0.0) - 0.012) < 1e-9
    assert runner.usage["clarifications"] == 1


def test_harness_telemetry_roundtrip_and_ablate_pareto_summary(tmp_path):
    db = tmp_path / "shop.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (id INT, status TEXT, amt REAL)")
    con.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(1, "OK", 10.0), (2, "CANCELLED", 5.0)])
    con.commit()
    con.close()

    ex = SQLiteExecutor(str(db))
    ctrl_preds = [
        ("q1", "Total OK amt", "SELECT SUM(amt) FROM orders WHERE status='OK'", None),
        ("q2", "Count OK", "SELECT COUNT(*) FROM orders WHERE status='OK'", "SELECT COUNT(*) FROM orders"),
    ]
    treat_preds = [
        ("q1", "Total OK amt", "SELECT SUM(amt) FROM orders WHERE status='OK'", "SELECT SUM(amt) FROM orders WHERE status='OK'"),
        ("q2", "Count OK", "SELECT COUNT(*) FROM orders WHERE status='OK'", "SELECT COUNT(*) FROM orders WHERE status='OK'"),
    ]
    r_ctrl = evaluate(
        ex,
        ctrl_preds,
        error_classes={"q1": REFUSED},
        telemetry={
            "q1": {"turns": 1, "cost_usd": 0.01, "refused": True},
            "q2": {"turns": 2, "tool_calls": [{"name": "schema"}], "cost_usd": 0.02},
        },
    )
    r_treat = evaluate(
        ex,
        treat_preds,
        telemetry={
            "q1": {"turns": 2, "tool_calls": [{"name": "get_metric"}], "cost_usd": 0.01, "matched_example": "ex1"},
            "q2": {"turns": 1, "cost_usd": 0.01},
        },
    )
    saved = tmp_path / "treat.json"
    save_report(r_treat, saved)
    reloaded = load_report(saved)
    assert reloaded.results[0].turns == 2
    assert reloaded.results[0].matched_example == "ex1"
    assert reloaded.results[0].cost_usd == 0.01

    ab = ablate(r_ctrl, reloaded)
    assert ab.pareto is not None
    assert ab.pareto["without"]["refusals"] == 1
    assert ab.pareto["with"]["refusals"] == 0
    assert ab.pareto["with"]["lookups"] == 1
    assert ab.pareto["with"]["generative_accuracy"] == 1.0
    assert ab.pareto["with"]["cost_per_correct_usd"] == 0.01
    text = ab.summary()
    assert "pareto" in text
    assert "cost/verified answer" in text
