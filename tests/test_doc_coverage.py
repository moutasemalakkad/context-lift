# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Unit tests for scripts/doc_coverage.py.

Pins removal of the hardcoded personal manifest path and verifies both
--manifest and CONTEXTLIFT_DOC_MANIFEST CLI paths.
"""
from __future__ import annotations

import csv
import importlib.util
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "doc_coverage.py"


def _module():
    spec = importlib.util.spec_from_file_location("doc_coverage", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_sample(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    manifest = tmp_path / "in_scope.yaml"
    manifest.write_text(
        "products:\n"
        "  - name: Orders\n"
        "    dataset: mart_orders\n"
        "  - name: Inventory\n"
        "    dataset: mart_inventory\n"
        "  - name: Duplicate\n"
        "    dataset: mart_orders\n",
        encoding="utf-8",
    )
    csv_path = tmp_path / "candidates.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "gold_sql", "gate_status"])
        writer.writeheader()
        writer.writerow({"id": "q1", "gold_sql": "SELECT 1 FROM proj.mart_orders.f", "gate_status": "ok"})
        writer.writerow({"id": "q2", "gold_sql": "SELECT 1 FROM proj.mart_inventory.s", "gate_status": "EXEC_FAIL"})
        writer.writerow({"id": "q3", "gold_sql": "SELECT 1 FROM proj.undoc_ds.t", "gate_status": "ok"})
    return manifest, csv_path


def test_script_contains_no_hardcoded_personal_paths():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "/Users/" not in source
    assert "_personal/" not in source
    assert "/home/" not in source


def test_documented_datasets_reads_sorted_unique_names(tmp_path):
    mod = _module()
    manifest, _ = _write_sample(tmp_path)
    assert mod.documented_datasets(manifest) == ["mart_inventory", "mart_orders"]


def test_cli_accepts_manifest_flag(tmp_path):
    manifest, csv_path = _write_sample(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--manifest", str(manifest), str(csv_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert f"2 documented datasets in {manifest}" in proc.stdout
    assert "3 rows, 2 read a documented dataset, 1 of those pass the gate" in proc.stdout


def test_cli_accepts_manifest_env_var(tmp_path):
    manifest, csv_path = _write_sample(tmp_path)
    env = {**os.environ, "CONTEXTLIFT_DOC_MANIFEST": str(manifest)}
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), str(csv_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "3 rows, 2 read a documented dataset, 1 of those pass the gate" in proc.stdout


def test_cli_refuses_when_no_manifest_given(tmp_path):
    _, csv_path = _write_sample(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "CONTEXTLIFT_DOC_MANIFEST"}
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), str(csv_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "--manifest" in proc.stderr
    assert "CONTEXTLIFT_DOC_MANIFEST" in proc.stderr


def test_cli_refuses_missing_manifest_file(tmp_path):
    _, csv_path = _write_sample(tmp_path)
    missing = tmp_path / "does_not_exist.yaml"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--manifest", str(missing), str(csv_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 2
    assert "manifest not found" in proc.stderr
