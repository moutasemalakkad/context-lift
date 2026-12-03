# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""End-to-end verbatim execution test for `contextlift demo` follow-up commands (U-01).

Every single `contextlift ...` command printed at the end of `contextlift demo`
must be copy-pasteable and exit 0 from an arbitrary working directory with no
API key, no cloud account, and no manual edits.
"""
from __future__ import annotations

import pathlib
import shlex

from context_lift import cli, demo


def _extract_printed_commands(output_lines: list[str]) -> list[list[str]]:
    commands: list[list[str]] = []
    for line in output_lines:
        stripped = line.strip()
        if stripped.startswith("contextlift ") and not stripped.startswith("contextlift demo"):
            argv = shlex.split(stripped)
            assert argv[0] == "contextlift"
            commands.append(argv[1:])
    return commands


def test_every_demo_followup_command_runs_verbatim_and_exits_zero(tmp_path, monkeypatch, capsys):
    demo_workdir = tmp_path / "demo_bundle"
    isolated_cwd = tmp_path / "empty_cwd"
    isolated_cwd.mkdir()

    # Run from an empty working directory (mirrors standalone wheel / uvx install)
    monkeypatch.chdir(isolated_cwd)

    printed: list[str] = []
    assert demo.run(printed.append, workdir=demo_workdir) == 0

    # Re-running demo on the same directory must stay idempotent
    printed_again: list[str] = []
    assert demo.run(printed_again.append, workdir=demo_workdir) == 0

    commands = _extract_printed_commands(printed)
    assert len(commands) == 3, f"expected 3 follow-up commands, got {commands}"
    assert commands[0][0] == "gate"
    assert commands[1][0] == "round"
    assert commands[2][0] == "--workspace" and commands[2][-1] == "next"

    # Schema must be written as JSON (not YAML) so dependency-free wheel runs without pyyaml
    assert (demo_workdir / "spec" / "schema" / "demo.main.order_items.json").is_file()
    assert not (demo_workdir / "spec" / "schema" / "demo.main.order_items.yaml").exists()

    # 1. gate command exits 0 with all demo golds clean and 0 flagged
    capsys.readouterr()
    rc_gate = cli.main(commands[0])
    out_gate = capsys.readouterr()
    assert rc_gate == 0, f"gate failed ({rc_gate}):\n{out_gate.out}\n{out_gate.err}"
    n_golds = len(demo.ROUND_QUESTIONS)
    assert f"{n_golds} golds, {n_golds} clean, 0 flagged" in out_gate.out

    # 2. round command exits 0 offline with real gates and a valid non-INVALID verdict
    rc_round = cli.main(commands[1])
    out_round = capsys.readouterr()
    assert rc_round == 0, f"round failed ({rc_round}):\n{out_round.out}\n{out_round.err}"
    assert "[ok  ]" in out_round.out
    assert "verdict:" in out_round.out
    assert "verdict: INVALID" not in out_round.out
    assert ", 0 answers scored" not in out_round.out
    assert "60 answers scored" in out_round.out
    assert "verdict: REAL GAIN" in out_round.out
    assert "safety: SAFE" in out_round.out

    # 3. next command exits 0 with valid global --workspace placement
    rc_next = cli.main(commands[2])
    out_next = capsys.readouterr()
    assert rc_next == 0, f"next failed ({rc_next}):\n{out_next.out}\n{out_next.err}"
    assert out_next.out.strip()


def test_demo_default_workdir_prints_existing_files_and_valid_commands(tmp_path, monkeypatch, capsys):
    isolated_cwd = tmp_path / "empty_default"
    isolated_cwd.mkdir()
    monkeypatch.chdir(isolated_cwd)

    printed: list[str] = []
    assert demo.run(printed.append) == 0

    commands = _extract_printed_commands(printed)
    assert len(commands) == 3

    for idx, argv in enumerate(commands):
        capsys.readouterr()
        rc = cli.main(argv)
        captured = capsys.readouterr()
        assert rc == 0, f"command {argv!r} failed with rc={rc}:\n{captured.out}\n{captured.err}"
        if idx == 1:
            assert "verdict: INVALID" not in captured.out
            assert ", 0 answers scored" not in captured.out
            assert "60 answers scored" in captured.out
