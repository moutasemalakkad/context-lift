# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Signed verdict attestations, declarative merge policy gates, and OTel JSON export.

Turns a contextlift evaluation round into a tamper-evident control artifact
suitable for CI merge gates, SOX / Model-Risk Governance, and EU AI Act audit
trails, plus zero-SDK OpenTelemetry JSON export for Datadog, Braintrust,
MLflow, or Langfuse. Pure stdlib (`hashlib`, `hmac`, `json`, `datetime`).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import pathlib
import re
from typing import Any

from . import __version__
from .io_atomic import atomic_write_json

ATTESTATION_SCHEMA_VERSION = "1.0"

_CREDENTIAL_IN_URI_RE = re.compile(r"://([^:/@\s]+):([^@\s]+)@")


def _redact_db_uri(db: str | None) -> str:
    if not db:
        return ""
    return _CREDENTIAL_IN_URI_RE.sub(r"://\1:***@", str(db))


def sha256_path(path: str | pathlib.Path | None) -> str | None:
    """Deterministic SHA-256 of a file or directory tree (sorted relative paths)."""
    if not path:
        return None
    p = pathlib.Path(path)
    if not p.exists():
        return None
    h = hashlib.sha256()
    if p.is_file():
        h.update(p.read_bytes())
        return h.hexdigest()
    for child in sorted(f for f in p.rglob("*") if f.is_file()):
        rel = child.relative_to(p).as_posix()
        h.update(rel.encode("utf-8") + b"\x00")
        h.update(child.read_bytes() + b"\x00")
    return h.hexdigest()


def _canonical_json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _unsigned_payload(attestation: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in attestation.items()
        if k not in ("content_sha256", "signature")
    }


def evaluate_policy(metrics: dict[str, Any], policy: dict[str, Any] | None) -> dict[str, Any]:
    """Evaluate declarative merge policy rules against measured round metrics.

    Supported keys in `policy`:
      - min_lift: float (minimum held-out lift in percentage points)
      - max_regressions: int (maximum held-out questions broken by context)
      - require_holdout: bool (must have scored held-out questions)
      - require_lint_clean: bool (zero lint refusals / no unwaived refusals)
      - require_leak_clean: bool (zero leaked holdout answers)
      - allowed_verdicts: list[str] (optional explicit verdict allowlist)
    """
    if not policy or not isinstance(policy, dict):
        return {"enforced": False, "passed": True, "violations": [], "policy": {}}

    violations: list[str] = []
    holdout_n = int(metrics.get("holdout_n") or 0)
    lift_pts = metrics.get("lift_points")
    broke = int(metrics.get("broke") or 0)
    lint_clean = bool(metrics.get("lint_clean", True))
    leak_clean = bool(metrics.get("leak_clean", True))
    verdict_word = str(metrics.get("verdict") or "")

    if policy.get("require_holdout") and holdout_n <= 0:
        violations.append("require_holdout: round has 0 scored held-out questions")
    if policy.get("require_lint_clean") and not lint_clean:
        violations.append("require_lint_clean: context lint recorded hard refusal(s)")
    if policy.get("require_leak_clean") and not leak_clean:
        violations.append("require_leak_clean: leakage gate failed")

    if "min_lift" in policy and policy["min_lift"] is not None:
        min_lift = float(policy["min_lift"])
        if lift_pts is None:
            violations.append(f"min_lift: lift is unavailable (required >= {min_lift:+.1f} pts)")
        elif float(lift_pts) < min_lift - 1e-9:
            violations.append(
                f"min_lift: measured lift {float(lift_pts):+.1f} pts is below policy minimum {min_lift:+.1f} pts"
            )

    if "max_regressions" in policy and policy["max_regressions"] is not None:
        max_reg = int(policy["max_regressions"])
        if broke > max_reg:
            violations.append(
                f"max_regressions: context broke {broke} question(s), exceeding policy maximum {max_reg}"
            )

    allowed = policy.get("allowed_verdicts")
    if isinstance(allowed, list) and allowed:
        norm_allowed = {str(v).strip().upper() for v in allowed}
        if verdict_word.upper() not in norm_allowed:
            violations.append(
                f"allowed_verdicts: verdict {verdict_word!r} not in {sorted(norm_allowed)}"
            )

    return {
        "enforced": True,
        "passed": not violations,
        "violations": violations,
        "policy": dict(policy),
    }


def build_attestation(
    *,
    verdict: str,
    safety: str,
    control_arm_id: str,
    treatment_arm_id: str,
    holdout_n: int,
    working_n: int = 0,
    lift_points: float | None = None,
    lift_ci_points: list[float] | tuple[float, float] | None = None,
    mcnemar_p: float | None = None,
    fixed: int = 0,
    broke: int = 0,
    gate_defects: int = 0,
    leak_clean: bool = True,
    lint_clean: bool = True,
    spec_path: str | pathlib.Path | None = None,
    golds_path: str | pathlib.Path | None = None,
    holdout_ids: list[str] | tuple[str, ...] | None = None,
    runner_id: str = "",
    model_id: str = "",
    db_spec: str | None = None,
    warehouse_dialect: str = "",
    db_role: str | None = None,
    policy: dict[str, Any] | None = None,
    prev_attestation_sha256: str | None = None,
    sign_key: str | None = None,
    key_id: str = "default",
    signer: str | None = None,
    ci_run_url: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Create a deterministic, hash-chained HMAC-SHA256 integrity seal dict."""
    ts = timestamp or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    resolved_signer = (
        signer.strip()
        if isinstance(signer, str) and signer.strip()
        else ((os.environ.get("GITHUB_ACTOR") or "").strip() or None)
    )
    if isinstance(ci_run_url, str) and ci_run_url.strip():
        resolved_ci_run_url: str | None = ci_run_url.strip()
    else:
        gh_server = (os.environ.get("GITHUB_SERVER_URL") or "").strip().rstrip("/")
        gh_repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip().strip("/")
        gh_run_id = (os.environ.get("GITHUB_RUN_ID") or "").strip()
        resolved_ci_run_url = (
            f"{gh_server}/{gh_repo}/actions/runs/{gh_run_id}"
            if (gh_server and gh_repo and gh_run_id)
            else None
        )
    split_sha = (
        hashlib.sha256("\n".join(sorted(str(i) for i in holdout_ids)).encode("utf-8")).hexdigest()
        if holdout_ids
        else None
    )
    metrics: dict[str, Any] = {
        "verdict": verdict,
        "safety": safety,
        "holdout_n": int(holdout_n),
        "working_n": int(working_n),
        "lift_points": round(float(lift_points), 4) if lift_points is not None else None,
        "lift_ci_points": (
            [round(float(lift_ci_points[0]), 4), round(float(lift_ci_points[1]), 4)]
            if lift_ci_points is not None
            else None
        ),
        "mcnemar_p": round(float(mcnemar_p), 6) if mcnemar_p is not None else None,
        "fixed": int(fixed),
        "broke": int(broke),
        "gate_defects": int(gate_defects),
        "leak_clean": bool(leak_clean),
        "lint_clean": bool(lint_clean),
    }
    policy_eval = evaluate_policy(metrics, policy)

    body: dict[str, Any] = {
        "schema_version": ATTESTATION_SCHEMA_VERSION,
        "contextlift_version": __version__,
        "timestamp": ts,
        "prev_attestation_sha256": prev_attestation_sha256,
        "arms": {
            "control_arm_id": str(control_arm_id or ""),
            "treatment_arm_id": str(treatment_arm_id or ""),
        },
        "hashes": {
            "spec_sha256": sha256_path(spec_path),
            "golds_sha256": sha256_path(golds_path),
            "holdout_split_sha256": split_sha,
        },
        "runner": {
            "runner_id": str(runner_id or ""),
            "model": str(model_id or ""),
        },
        "warehouse": {
            "dialect": str(warehouse_dialect or ""),
            "db": _redact_db_uri(db_spec),
            "db_role": db_role,
        },
        "metrics": metrics,
        "policy": policy_eval,
    }
    if resolved_signer or resolved_ci_run_url:
        body["seal_metadata"] = {
            "kind": "hmac-sha256-integrity-seal",
            "signer": resolved_signer,
            "ci_run_url": resolved_ci_run_url,
        }
    digest = hashlib.sha256(_canonical_json(body)).hexdigest()
    body["content_sha256"] = digest

    resolved_key = sign_key if sign_key is not None else (os.environ.get("CONTEXTLIFT_SIGN_KEY") or None)
    if resolved_key:
        sig = hmac.new(
            resolved_key.encode("utf-8"),
            digest.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        body["signature"] = {
            "algorithm": "hmac-sha256",
            "key_id": str(key_id or "default"),
            "hmac_sha256": sig,
        }
    return body


def certification_status(
    attestation: dict[str, Any] | None,
    *,
    arm_matches: bool | None,
    integrity_ok: bool | None,
) -> tuple[bool, str]:
    """Separate statistical certification from hash/HMAC integrity.

    An attestation is statistically certified only when it is present, passes
    integrity verification, matches the loaded spec/arm, recorded a `REAL GAIN`
    verdict, and passed any configured merge policy.
    """
    if not attestation:
        return False, "no attestation provided"
    if integrity_ok is not True:
        return False, "HMAC integrity check failed"
    if arm_matches is not True:
        return False, "spec modified since attestation"
    metrics = attestation.get("metrics") or {}
    verdict = str(metrics.get("verdict") or "UNKNOWN").strip()
    if verdict.upper() != "REAL GAIN":
        return False, f"verdict is {verdict} (requires REAL GAIN)"
    policy = attestation.get("policy") or {}
    if policy.get("passed") is False:
        return False, "merge policy failed"
    return True, "certified"


def attestation_spec_match(
    spec: Any,
    default_arm_id: str,
    attestation: dict[str, Any] | None,
) -> tuple[bool | None, str | None, str | None, str]:
    """Compare a loaded `Spec` against an attestation's arm_id and spec hash.

    Returns `(arm_matches, current_spec_sha, attested_spec_sha, matched_arm_id)`.
    """
    from .export import build_arms

    spec_root = getattr(spec, "root", None)
    current_spec_sha = (
        sha256_path(spec_root)
        if spec_root is not None and pathlib.Path(spec_root).exists()
        else None
    )
    if not attestation:
        return None, current_spec_sha, None, default_arm_id

    att_arm = (attestation.get("arms") or {}).get("treatment_arm_id") or None
    att_model = (
        (attestation.get("runner") or {}).get("model")
        or (attestation.get("execution") or {}).get("model_id")
        or None
    )
    att_spec_sha = (
        (attestation.get("hashes") or {}).get("spec_sha256")
        or (attestation.get("inputs") or {}).get("spec_sha256")
        or None
    )

    candidate_ids: list[str] = []
    if att_model:
        candidate_ids.append(build_arms(spec, model_alias=str(att_model))[1].arm_id)
        if ":" in str(att_model):
            provider_prefix = str(att_model).split(":", 1)[0]
            if provider_prefix:
                candidate_ids.append(build_arms(spec, model_alias=provider_prefix)[1].arm_id)
    if default_arm_id not in candidate_ids:
        candidate_ids.append(default_arm_id)

    matched_arm_id = candidate_ids[0] if candidate_ids else default_arm_id
    if not att_arm:
        return None, current_spec_sha, att_spec_sha, matched_arm_id

    id_ok = att_arm in candidate_ids
    if id_ok:
        matched_arm_id = att_arm

    sha_ok = True
    if att_spec_sha and current_spec_sha:
        sha_ok = hmac.compare_digest(str(current_spec_sha), str(att_spec_sha))

    return bool(id_ok and sha_ok), current_spec_sha, att_spec_sha, matched_arm_id


def write_attestation(attestation: dict[str, Any], path: str | pathlib.Path) -> pathlib.Path:
    return atomic_write_json(path, attestation, indent=2)


def verify_attestation(
    source: dict[str, Any] | str | pathlib.Path,
    *,
    sign_key: str | None = None,
    require_signature: bool = False,
    prev_attestation: dict[str, Any] | str | pathlib.Path | None = None,
) -> tuple[bool, list[str]]:
    """Verify hash integrity, optional HMAC signature, and optional hash chain."""
    if isinstance(source, (str, pathlib.Path)):
        data = json.loads(pathlib.Path(source).read_text(encoding="utf-8"))
    else:
        data = dict(source)

    errors: list[str] = []
    if not isinstance(data, dict):
        return False, ["attestation payload is not a JSON object"]

    claimed_sha = str(data.get("content_sha256") or "").strip()
    if not claimed_sha:
        errors.append("missing content_sha256 field")
    else:
        expected_sha = hashlib.sha256(_canonical_json(_unsigned_payload(data))).hexdigest()
        if not hmac.compare_digest(claimed_sha, expected_sha):
            errors.append(
                f"tampered attestation: content_sha256 {claimed_sha[:12]} != recomputed {expected_sha[:12]}"
            )

    if prev_attestation is not None:
        if isinstance(prev_attestation, (str, pathlib.Path)):
            prev_data = json.loads(pathlib.Path(prev_attestation).read_text(encoding="utf-8"))
        else:
            prev_data = dict(prev_attestation)
        expected_prev = str(prev_data.get("content_sha256") or "")
        actual_prev = str(data.get("prev_attestation_sha256") or "")
        if not expected_prev or not hmac.compare_digest(actual_prev, expected_prev):
            errors.append(
                f"hash-chain mismatch: prev_attestation_sha256 {actual_prev[:12]!r} "
                f"!= expected {expected_prev[:12]!r}"
            )

    sig_block = data.get("signature")
    resolved_key = sign_key if sign_key is not None else (os.environ.get("CONTEXTLIFT_SIGN_KEY") or None)
    if require_signature and not isinstance(sig_block, dict):
        errors.append("attestation is unsigned (--require-signature set)")
    elif isinstance(sig_block, dict):
        if sig_block.get("algorithm") != "hmac-sha256":
            errors.append(f"unsupported signature algorithm: {sig_block.get('algorithm')!r}")
        elif resolved_key is not None:
            claimed_sig = str(sig_block.get("hmac_sha256") or "")
            expected_sig = hmac.new(
                resolved_key.encode("utf-8"),
                claimed_sha.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(claimed_sig, expected_sig):
                errors.append("invalid HMAC-SHA256 signature")

    return (not errors), errors


def build_otel_export(
    source: dict[str, Any],
    *,
    service_name: str = "contextlift",
) -> dict[str, Any]:
    """Convert an attestation or round/ablate JSON payload into OTLP-compatible JSON.

    Emits standard `resourceMetrics` and `resourceSpans` dicts with zero external
    OpenTelemetry SDK dependencies so Datadog, Braintrust, MLflow, or Langfuse
    pipelines can ingest contextlift verdicts directly.
    """
    now_ns = str(int(dt.datetime.now(dt.timezone.utc).timestamp() * 1e9))
    metrics_block = source.get("metrics") if isinstance(source.get("metrics"), dict) else source
    arms = source.get("arms") if isinstance(source.get("arms"), dict) else {}
    runner = source.get("runner") if isinstance(source.get("runner"), dict) else {}
    warehouse = source.get("warehouse") if isinstance(source.get("warehouse"), dict) else {}

    verdict = str(metrics_block.get("verdict") or source.get("verdict") or "UNKNOWN")
    safety = str(metrics_block.get("safety") or source.get("safety") or "UNKNOWN")
    lift_pts = metrics_block.get("lift_points")
    if lift_pts is None and isinstance(source.get("holdout"), dict):
        lift_pts = source["holdout"].get("lift_points")
    mcnemar_p = metrics_block.get("mcnemar_p")
    if mcnemar_p is None and isinstance(source.get("holdout"), dict):
        mcnemar_p = source["holdout"].get("mcnemar_p")
    fixed = int(metrics_block.get("fixed") or (source.get("holdout") or {}).get("fixed") or 0)
    broke = int(metrics_block.get("broke") or (source.get("holdout") or {}).get("broke") or 0)
    holdout_n = int(metrics_block.get("holdout_n") or (source.get("holdout") or {}).get("n") or 0)

    def _attr(k: str, v: Any) -> dict[str, Any]:
        if isinstance(v, bool):
            return {"key": k, "value": {"boolValue": v}}
        if isinstance(v, int):
            return {"key": k, "value": {"intValue": str(v)}}
        if isinstance(v, float):
            return {"key": k, "value": {"doubleValue": v}}
        return {"key": k, "value": {"stringValue": str(v)}}

    common_attrs = [
        _attr("contextlift.verdict", verdict),
        _attr("contextlift.safety", safety),
        _attr("contextlift.control_arm_id", arms.get("control_arm_id") or source.get("control_arm_id") or ""),
        _attr("contextlift.treatment_arm_id", arms.get("treatment_arm_id") or source.get("treatment_arm_id") or ""),
        _attr("contextlift.model", runner.get("model") or ""),
        _attr("contextlift.warehouse.dialect", warehouse.get("dialect") or ""),
    ]

    otel_metrics: list[dict[str, Any]] = []
    if lift_pts is not None:
        otel_metrics.append({
            "name": "contextlift.eval.lift_points",
            "unit": "pp",
            "gauge": {"dataPoints": [{"asDouble": float(lift_pts), "timeUnixNano": now_ns, "attributes": common_attrs}]},
        })
    if mcnemar_p is not None:
        otel_metrics.append({
            "name": "contextlift.eval.mcnemar_p",
            "unit": "1",
            "gauge": {"dataPoints": [{"asDouble": float(mcnemar_p), "timeUnixNano": now_ns, "attributes": common_attrs}]},
        })
    for mname, val in (
        ("contextlift.eval.holdout_n", holdout_n),
        ("contextlift.eval.fixed_questions", fixed),
        ("contextlift.eval.broke_questions", broke),
    ):
        otel_metrics.append({
            "name": mname,
            "unit": "1",
            "gauge": {"dataPoints": [{"asInt": str(val), "timeUnixNano": now_ns, "attributes": common_attrs}]},
        })

    trace_seed = str(source.get("content_sha256") or json.dumps(source, sort_keys=True))
    trace_id = hashlib.sha256(trace_seed.encode("utf-8")).hexdigest()[:32]
    span_id = trace_id[:16]

    resource = {
        "attributes": [
            _attr("service.name", service_name),
            _attr("service.version", __version__),
        ]
    }
    return {
        "resourceMetrics": [{
            "resource": resource,
            "scopeMetrics": [{
                "scope": {"name": "contextlift.attest", "version": __version__},
                "metrics": otel_metrics,
            }],
        }],
        "resourceSpans": [{
            "resource": resource,
            "scopeSpans": [{
                "scope": {"name": "contextlift.attest", "version": __version__},
                "spans": [{
                    "traceId": trace_id,
                    "spanId": span_id,
                    "name": "contextlift.round",
                    "kind": 1,
                    "startTimeUnixNano": now_ns,
                    "endTimeUnixNano": now_ns,
                    "attributes": common_attrs + [
                        _attr("contextlift.holdout_n", holdout_n),
                        _attr("contextlift.fixed", fixed),
                        _attr("contextlift.broke", broke),
                    ],
                    "status": {"code": 1 if verdict in ("REAL GAIN", "SAFE") or broke == 0 else 2},
                }],
            }],
        }],
    }
