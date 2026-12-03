# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Hardening checks for Cloud Run Job deployment (SA-10) and Dockerfile (C-01)."""
from __future__ import annotations

import json
import os
import pathlib
import re
import stat
import subprocess

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "deploy" / "cloud_run_job.sh"
DOCKERFILE = REPO_ROOT / "Dockerfile"


def _make_stub_gcloud(bin_dir: pathlib.Path, log_file: pathlib.Path) -> None:
    """Install a stub gcloud binary that records each invocation as JSON lines."""
    stub = bin_dir / "gcloud"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"log_path = {str(log_file)!r}\n"
        "args = sys.argv[1:]\n"
        "with open(log_path, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(args) + '\\n')\n"
        "# Pretend the job does not exist yet on describe so script uses create\n"
        "if len(args) >= 3 and args[:3] == ['run', 'jobs', 'describe']:\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run_script(
    args: list[str], tmp_path: pathlib.Path, extra_env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess, list[list[str]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log_file = tmp_path / "gcloud.jsonl"
    if log_file.exists():
        log_file.unlink()
    _make_stub_gcloud(bin_dir, log_file)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["CONTEXTLIFT_RUN_PROJECT"] = "demo-proj"
    env["CONTEXTLIFT_RUN_SA"] = "runner@demo-proj.iam.gserviceaccount.com"
    env.pop("CONTEXTLIFT_WORKSPACE_GCS", None)
    if extra_env:
        env.update(extra_env)

    proc = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = (
        [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
        if log_file.exists()
        else []
    )
    return proc, calls


def test_cloud_run_job_script_passes_bash_syntax_check():
    proc = subprocess.run(
        ["bash", "-n", str(SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_cloud_run_job_preserves_commas_in_datasets_via_custom_gcloud_delimiter(tmp_path):
    """SA-10: --datasets a,b must not be split on gcloud's default comma separator."""
    proc, calls = _run_script(
        [
            "run",
            "log",
            "--datasets",
            "sales,finance",
            "--tables",
            "p.d.orders,p.d.users",
        ],
        tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    create_call = next(c for c in calls if c[:3] == ["run", "jobs", "create"])
    args_flag = next(a for a in create_call if a.startswith("--args="))
    assert args_flag == "--args=^|^log|--datasets|sales,finance|--tables|p.d.orders,p.d.users"


def test_cloud_run_job_switches_delimiter_when_argument_contains_pipe(tmp_path):
    """SA-10: arguments containing '|' switch to an unused custom delimiter."""
    proc, calls = _run_script(
        ["run", "round", "--filter", "a|b", "--datasets", "x,y"],
        tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    create_call = next(c for c in calls if c[:3] == ["run", "jobs", "create"])
    args_flag = next(a for a in create_call if a.startswith("--args="))
    assert args_flag.startswith("--args=^")
    delim = args_flag[len("--args=^")]
    assert delim != "|" and delim != ","
    assert args_flag == f"--args=^{delim}^round{delim}--filter{delim}a|b{delim}--datasets{delim}x,y"


def test_cloud_run_job_supports_workspace_gcs_flag_and_env(tmp_path):
    """SA-10: --workspace-gcs mounts the GCS bucket and sets CONTEXTLIFT_WORKSPACE."""
    proc, calls = _run_script(
        [
            "run",
            "--workspace-gcs",
            "gs://my-eval-bucket/team/ws1",
            "classes",
            "--datasets",
            "a,b",
        ],
        tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    create_call = next(c for c in calls if c[:3] == ["run", "jobs", "create"])
    assert "--add-volume=name=workspace,type=cloud-storage,bucket=my-eval-bucket" in create_call
    assert "--add-volume-mount=volume=workspace,mount-path=/workspace" in create_call
    env_flag = next(a for a in create_call if a.startswith("--set-env-vars="))
    assert "CONTEXTLIFT_WORKSPACE=/workspace/team/ws1" in env_flag
    assert "CONTEXTLIFT_WORKSPACE_GCS=gs://my-eval-bucket/team/ws1" in env_flag
    args_flag = next(a for a in create_call if a.startswith("--args="))
    assert "--workspace-gcs" not in args_flag
    assert args_flag == "--args=^|^classes|--datasets|a,b"


def test_cloud_run_job_supports_workspace_gcs_env_without_prefix(tmp_path):
    """SA-10: CONTEXTLIFT_WORKSPACE_GCS pointing at bucket root mounts at /workspace."""
    proc, calls = _run_script(
        ["run", "next"],
        tmp_path,
        extra_env={"CONTEXTLIFT_WORKSPACE_GCS": "gs://my-eval-bucket"},
    )
    assert proc.returncode == 0, proc.stderr
    create_call = next(c for c in calls if c[:3] == ["run", "jobs", "create"])
    assert "--add-volume=name=workspace,type=cloud-storage,bucket=my-eval-bucket" in create_call
    env_flag = next(a for a in create_call if a.startswith("--set-env-vars="))
    assert "CONTEXTLIFT_WORKSPACE=/workspace," in env_flag or env_flag.endswith(
        "CONTEXTLIFT_WORKSPACE=/workspace"
    )


def test_cloud_run_job_rejects_non_gcs_workspace_uri(tmp_path):
    proc, _calls = _run_script(
        ["run", "--workspace-gcs=/tmp/local-dir", "next"],
        tmp_path,
    )
    assert proc.returncode == 2
    assert "gs://" in proc.stderr


def test_cloud_run_job_sync_verb_invokes_gcloud_storage_rsync(tmp_path):
    proc, calls = _run_script(
        ["sync", "gs://my-eval-bucket/team/ws1", str(tmp_path / "ws")],
        tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    assert calls == [["storage", "rsync", "-r", "gs://my-eval-bucket/team/ws1", str(tmp_path / "ws")]]


def test_dockerfile_runs_as_non_root_user_with_pinned_install_and_no_makefile():
    """C-01: hardened non-root Dockerfile with pinned install, smoke test, and no broken Makefile/uv."""
    content = DOCKERFILE.read_text(encoding="utf-8")
    lines = [line.strip() for line in content.splitlines() if line.strip() and not line.strip().startswith("#")]

    # Pinned patch Python base image (not unpinned python:3.12-slim)
    assert re.search(r"python:3\.12\.\d+-slim", content), (
        "Dockerfile should pin a specific Python 3.12.x slim patch image"
    )

    # Non-root user created and activated via USER
    user_lines = [line for line in lines if line.upper().startswith("USER ")]
    assert user_lines, "Dockerfile must switch to a non-root USER"
    final_user = user_lines[-1].split()[1]
    assert final_user not in ("root", "0"), f"final USER must be non-root, got {final_user}"

    # Pinned pip/build backend for reproducible installation
    assert re.search(r"pip==\d+\.\d+", content), "Dockerfile must pin pip version"
    assert re.search(r"hatchling==\d+\.\d+", content), "Dockerfile must pin hatchling build backend"
    assert "--no-build-isolation" in content

    # No broken Makefile / uv expectation inside the image
    assert "COPY Makefile" not in content, "Dockerfile must not copy Makefile that depends on uv"
    assert "make example-thelook" not in content, "Dockerfile must not advertise make inside an image without make/uv"

    # Build-time smoke check runs as non-root user and default CMD succeeds cleanly
    user_idx = next(i for i, line in enumerate(lines) if line.upper().startswith("USER "))
    smoke_indices = [
        i for i, line in enumerate(lines)
        if line.upper().startswith("RUN ") and "contextlift --help" in line
    ]
    assert smoke_indices and smoke_indices[-1] > user_idx, (
        "Dockerfile must verify `contextlift --help` as the non-root USER"
    )
    assert 'CMD ["contextlift", "--help"]' in content
