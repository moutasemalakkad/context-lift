# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Milestone 4 Part 5 tests: CLI decomposition, packaged tools, and uniform --json."""
from __future__ import annotations

import ast
import csv
import json
import pathlib
import sys

import pytest

from context_lift import cli
from context_lift import commands as cli_commands

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_cli_is_decomposed_into_commands_package_with_lean_facade():
    """cli.py acts as a thin compatibility facade over src/context_lift/commands/."""
    cli_path = REPO_ROOT / "src" / "context_lift" / "cli.py"
    cmd_dir = REPO_ROOT / "src" / "context_lift" / "commands"

    expected_modules = {
        "__init__.py",
        "common.py",
        "eval_cmds.py",
        "curate_cmds.py",
        "catalog_cmds.py",
        "workspace_cmds.py",
        "tools_cmds.py",
        "parser.py",
    }
    assert expected_modules <= {p.name for p in cmd_dir.glob("*.py")}
    assert len(cli_path.read_text(encoding="utf-8").splitlines()) < 300

    # Key facade attributes stay exported from context_lift.cli and match commands.
    for attr in (
        "main",
        "_build_parser",
        "CORE_VERBS",
        "VERB_GROUPS",
        "grouped_verbs",
        "HELP_EPILOG",
        "DEFAULT_ROW_CAP",
        "DB_HELP",
        "format_score_report",
        "format_gate_report",
        "format_routing_report",
        "spend_line",
        "_executor_for",
        "_spec_for",
        "_make_runner",
    ):
        assert hasattr(cli, attr), f"cli facade lost {attr}"
    assert cli.main is cli_commands.main
    assert cli._build_parser is cli_commands._build_parser
    assert len(cli.CORE_VERBS) == 8


def test_cli_and_commands_keep_top_level_imports_pure_stdlib():
    """No top-level third-party imports exist in cli.py or commands/*.py."""
    stdlib = set(sys.stdlib_module_names)
    files = [
        REPO_ROOT / "src" / "context_lift" / "cli.py",
        *sorted((REPO_ROOT / "src" / "context_lift" / "commands").glob("*.py")),
    ]
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root in stdlib, f"{path.name} imports non-stdlib {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                root = (node.module or "").split(".")[0]
                assert root in stdlib, f"{path.name} imports non-stdlib {node.module}"


def test_all_packaged_tools_are_exposed_and_every_verb_accepts_json():
    """Every subcommand (53 total, including all packaged tools) declares --json."""
    parser = cli._build_parser(show_all=True)
    choices = parser._subparsers._group_actions[0].choices

    for verb in ("scan", "estate-shape", "doc-coverage", "resolvable-lift", "spec-schema"):
        assert verb in choices, f"missing packaged tool subcommand {verb!r}"

    missing_json = [
        name
        for name, sub in sorted(choices.items())
        if not any("--json" in act.option_strings for act in sub._actions)
    ]
    assert missing_json == [], f"subcommands missing --json: {missing_json}"
    assert len(choices) == 61   # 54 in v0.2.x + 7 in v0.3.0 (init, ingest-failures, compile, serve-mcp, suggest, verify-attestation, export-otel)

    # Score --row-cap help accurately reflects M3 semantics (PRED_ROW_CAP_EXCEEDED).
    score_help = " ".join(choices["score"].format_help().split())
    assert "only a capped answer key is excluded" in score_help
    assert "PRED_ROW_CAP_EXCEEDED" in score_help


def test_estate_shape_and_doc_coverage_and_resolvable_lift_cli_with_json(tmp_path, capsys):
    thelook = REPO_ROOT / "examples" / "thelook" / "golds.csv"
    assert thelook.is_file()

    # 1. estate-shape prose & --json
    assert cli.main(["estate-shape", str(thelook)]) == 0
    prose = capsys.readouterr().out
    assert "104 questions over 7 tables" in prose

    assert cli.main(["estate-shape", str(thelook), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "estate-shape"
    assert payload["exit_code"] == 0
    assert payload["ok"] is True
    assert "104 questions over 7 tables" in payload["output"]

    # 2. doc-coverage prose, --json, and clean error exit 2 when manifest absent
    manifest = tmp_path / "catalog.yaml"
    manifest.write_text("entries:\n  - dataset: ecomm\n", encoding="utf-8")
    golds = tmp_path / "golds.csv"
    with golds.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql", "gate_status"])
        writer.writerow(["q1", "count", "SELECT COUNT(*) FROM proj.ecomm.orders", "ok"])
        writer.writerow(["q2", "other", "SELECT COUNT(*) FROM proj.other.users", "ok"])

    assert cli.main(["doc-coverage", "--manifest", str(manifest), str(golds), "--json"]) == 0
    doc_json = json.loads(capsys.readouterr().out)
    assert doc_json["command"] == "doc-coverage"
    assert doc_json["ok"] is True
    assert "1 read a documented dataset, 1 of those pass the gate" in doc_json["output"]

    assert cli.main(["doc-coverage", str(golds), "--json"]) == 2
    err_json = json.loads(capsys.readouterr().out)
    capsys.readouterr()
    assert err_json["command"] == "doc-coverage"
    assert err_json["exit_code"] == 2
    assert err_json["ok"] is False

    # 3. resolvable-lift prose & --json
    assert cli.main(["resolvable-lift", "--n", "40", "--json"]) == 0
    rl_json = json.loads(capsys.readouterr().out)
    assert rl_json["command"] == "resolvable-lift"
    assert rl_json["ok"] is True
    assert "n=40:" in rl_json["output"]

    assert cli.main(["resolvable-lift", "--no-plan", "--json"]) == 0
    rl_full = json.loads(capsys.readouterr().out)
    assert "THE HARD FLOOR" in rl_full["output"]


def test_spec_schema_cli_wiring_passes_flags_cleanly(tmp_path, monkeypatch, capsys):
    seen: list[list[str]] = []

    def _fake_spec_schema(argv=None, out=print):
        seen.append(list(argv or []))
        out("1 schema file(s) -> out")
        return 0

    monkeypatch.setattr("context_lift.packaged_tools.spec_schema_main", _fake_spec_schema)

    out_dir = tmp_path / "schema"
    tfile = tmp_path / "tables.txt"
    tfile.write_text("ds.t1\n", encoding="utf-8")

    rc = cli.main([
        "spec-schema",
        "--project", "bill-proj",
        "--out", str(out_dir),
        "--tables-file", str(tfile),
        "--tables", "ds.t2",
        "--search-projects", "p1,p2",
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "spec-schema"
    assert payload["ok"] is True
    assert seen == [[
        "--project", "bill-proj",
        "--out", str(out_dir),
        "--tables-file", str(tfile),
        "--tables", "ds.t2",
        "--search-projects", "p1,p2",
    ]]


@pytest.mark.parametrize(
    "argv",
    [
        ["doctor", "--json"],
        ["scan", "--repo", ".", "--patterns", "examples/thelook/golds.csv", "--tree", "--json"],
        ["resolvable-lift", "--n", "25", "--json"],
    ],
)
def test_uniform_json_works_for_standard_utility_commands(argv, capsys, tmp_path):
    if argv[0] == "scan":
        import subprocess

        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "notes.txt").write_text("clean text\n", encoding="utf-8")
        subprocess.run(["git", "add", "notes.txt"], cwd=repo, check=True)
        pat = tmp_path / "pats.txt"
        pat.write_text("SECRET_TOKEN_REGEX_999\n", encoding="utf-8")
        argv = ["scan", "--repo", str(repo), "--patterns", str(pat), "--tree", "--json"]
    rc = cli.main(argv)
    out = capsys.readouterr().out
    assert rc == 0
    parsed = json.loads(out)
    assert parsed["command"] == argv[0]
    assert parsed["exit_code"] == 0
    assert parsed["ok"] is True


def test_uniform_json_works_with_split_lint_and_workspace_history(tmp_path, capsys):
    golds = tmp_path / "golds.csv"
    with golds.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "question", "gold_sql"])
        for i in range(10):
            writer.writerow([f"q{i}", f"count {i}", f"SELECT {i}"])

    ws = tmp_path / "ws"
    rc_split = cli.main([
        "--workspace", str(ws),
        "split",
        "--golds", str(golds),
        "--out-curate", str(tmp_path / "c.txt"),
        "--out-holdout", str(tmp_path / "h.txt"),
        "--json",
    ])
    capsys.readouterr()
    assert rc_split == 0
    # Workspace split stdout.txt captured JSON cleanly too.
    split_run = next((ws / "runs").glob("*-split"))
    split_json = json.loads((split_run / "stdout.txt").read_text(encoding="utf-8"))
    assert split_json["command"] == "split"
    assert split_json["ok"] is True

    # history --json works both recorded error (no workspace) and success (with workspace).
    assert cli.main(["history", "--json"]) == 2
    hist_err = json.loads(capsys.readouterr().out)
    assert hist_err["exit_code"] == 2
    assert hist_err["ok"] is False

    assert cli.main(["history", "--workspace", str(ws), "--json"]) == 0
    hist_ok = json.loads(capsys.readouterr().out)
    assert hist_ok["command"] == "history"
    assert hist_ok["ok"] is True
