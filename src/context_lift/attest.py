# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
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
import math
import os
import pathlib
from typing import Any

from . import __version__
from .io_atomic import atomic_write_json

ATTESTATION_SCHEMA_VERSION = "1.0"

def _redact_db_uri(db: str | None) -> str:
    if not db:
        return ""
    from .workspace import redact_uri_secrets

    return redact_uri_secrets(str(db))


_IGNORED_HASH_FILENAMES = frozenset({".DS_Store", "Thumbs.db"})


def sha256_path(path: str | pathlib.Path | None) -> str | None:
    """Deterministic SHA-256 of a file or directory tree (length-prefixed POSIX paths).

    Rejects symlinks that resolve outside the directory root so an attacker
    cannot hash arbitrary host files via a crafted spec directory.
    """
    if not path:
        return None
    p = pathlib.Path(path)
    if not p.exists():
        return None
    h = hashlib.sha256()
    if p.is_file():
        h.update(p.read_bytes())
        return h.hexdigest()
    root_resolved = p.resolve()
    files = [
        f for f in p.rglob("*")
        if f.is_file() and f.name not in _IGNORED_HASH_FILENAMES
    ]
    for child in sorted(files, key=lambda f: f.relative_to(p).as_posix()):
        resolved_child = child.resolve()
        if not resolved_child.is_relative_to(root_resolved):
            raise ValueError(
                f"refusing to hash {child}: resolves outside root {root_resolved}"
            )
        rel_bytes = child.relative_to(p).as_posix().encode("utf-8")
        data = resolved_child.read_bytes()
        h.update(f"{len(rel_bytes)}:".encode("ascii") + rel_bytes + b"\x00")
        h.update(f"{len(data)}:".encode("ascii") + data + b"\x00")
    return h.hexdigest()


def _canonical_json(data: dict[str, Any]) -> bytes:
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _unsigned_payload(attestation: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in attestation.items()
        if k not in ("content_sha256", "signature")
    }


VALID_POLICY_KEYS = frozenset({
    "min_lift",
    "min_ci_low",
    "max_regressions",
    "max_holdout_reads",
    "min_holdout_n",
    "min_k_reps",
    "require_holdout",
    "require_lint_clean",
    "require_leak_clean",
    "require_signed",
    "max_cost_delta_usd",
    "max_latency_delta_ms",
    "allowed_verdicts",
})


def _validate_finite_number(val: Any, key: str, *, non_negative: bool = False) -> None:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise ValueError(f"policy.{key} must be a finite number, got {val!r}")
    if non_negative and float(val) < 0.0:
        raise ValueError(f"policy.{key} must be non-negative, got {val!r}")


def validate_policy_config(policy: Any) -> dict[str, Any]:
    """Validate declarative merge policy keys and value types upfront (fail closed)."""
    if policy is None:
        return {}
    if not isinstance(policy, dict):
        raise ValueError(f"policy must be a YAML mapping, got {type(policy).__name__}")
    unknown = sorted(set(policy.keys()) - VALID_POLICY_KEYS)
    if unknown:
        raise ValueError(
            f"unknown policy key(s): {', '.join(unknown)} "
            f"(valid keys: {', '.join(sorted(VALID_POLICY_KEYS))})"
        )
    for fkey in ("min_lift", "min_ci_low"):
        if fkey in policy and policy[fkey] is not None:
            _validate_finite_number(policy[fkey], fkey)
    for fkey in ("max_cost_delta_usd", "max_latency_delta_ms"):
        if fkey in policy and policy[fkey] is not None:
            _validate_finite_number(policy[fkey], fkey, non_negative=True)
    if "max_regressions" in policy and policy["max_regressions"] is not None:
        val = policy["max_regressions"]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"policy.max_regressions must be a non-negative integer, got {val!r}")
    for pos_ikey in ("max_holdout_reads", "min_holdout_n", "min_k_reps"):
        if pos_ikey in policy and policy[pos_ikey] is not None:
            val = policy[pos_ikey]
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ValueError(f"policy.{pos_ikey} must be a positive integer, got {val!r}")
    for bkey in ("require_holdout", "require_lint_clean", "require_leak_clean", "require_signed"):
        if bkey in policy and policy[bkey] is not None and not isinstance(policy[bkey], bool):
            raise ValueError(f"policy.{bkey} must be a boolean, got {policy[bkey]!r}")
    if "allowed_verdicts" in policy and policy["allowed_verdicts"] is not None:
        av = policy["allowed_verdicts"]
        if not isinstance(av, list) or not all(isinstance(x, str) and x.strip() for x in av):
            raise ValueError(f"policy.allowed_verdicts must be a list of verdict strings, got {av!r}")
    return dict(policy)


def evaluate_policy(metrics: dict[str, Any], policy: dict[str, Any] | None) -> dict[str, Any]:
    """Evaluate declarative merge policy rules against measured round metrics.

    Supported keys in `policy`:
      - min_lift: float (minimum held-out lift in percentage points)
      - min_ci_low: float (minimum lower bound of 95% lift CI in percentage points)
      - max_regressions: int (maximum held-out questions broken by context)
      - max_holdout_reads: int (maximum times the holdout may be read; enforced even without require_holdout)
      - min_holdout_n: int (minimum scored held-out questions)
      - min_k_reps: int (minimum repetitions per question)
      - require_holdout: bool (must have scored held-out questions)
      - require_lint_clean: bool (zero lint refusals / no unwaived refusals)
      - require_leak_clean: bool (zero leaked holdout answers)
      - require_signed: bool (attestation must be HMAC-signed)
      - max_cost_delta_usd: float (maximum increase in cost per run in USD)
      - max_latency_delta_ms: float (maximum increase in median latency in ms)
      - allowed_verdicts: list[str] (optional explicit verdict allowlist)
    """
    verdict_word = str(metrics.get("verdict") or "")
    if not policy or not isinstance(policy, dict):
        if verdict_word.upper() == "INVALID":
            return {
                "enforced": True,
                "passed": False,
                "violations": ["verdict is INVALID (evaluation failed validity gates)"],
                "policy": {},
            }
        return {"enforced": False, "passed": True, "violations": [], "policy": {}}

    validate_policy_config(policy)
    violations: list[str] = []
    holdout_n = int(metrics.get("holdout_n") or 0)
    holdout_reads = int(metrics.get("holdout_reads") or 0)
    holdout_forced = bool(metrics.get("holdout_forced", False))
    explicit_max_reads = "max_holdout_reads" in policy and policy["max_holdout_reads"] is not None
    max_holdout_reads = int(policy["max_holdout_reads"]) if explicit_max_reads else 1
    lift_pts = metrics.get("lift_points")
    lift_ci = metrics.get("lift_ci_points")
    broke = int(metrics.get("broke") or 0)
    lint_clean = bool(metrics.get("lint_clean", True))
    leak_clean = bool(metrics.get("leak_clean", True))

    if policy.get("require_holdout"):
        if holdout_n <= 0:
            violations.append("require_holdout: round has 0 scored held-out questions")
        elif holdout_reads > max_holdout_reads or (holdout_forced and max_holdout_reads <= 1):
            reads_disp = max(holdout_reads, 2 if holdout_forced else holdout_reads)
            violations.append(
                f"require_holdout: holdout read {reads_disp} times (exceeds max_holdout_reads={max_holdout_reads})"
            )
    elif explicit_max_reads and (
        holdout_reads > max_holdout_reads or (holdout_forced and max_holdout_reads <= 1)
    ):
        reads_disp = max(holdout_reads, 2 if holdout_forced else holdout_reads)
        violations.append(
            f"max_holdout_reads: holdout read {reads_disp} times (exceeds max_holdout_reads={max_holdout_reads})"
        )

    if "min_holdout_n" in policy and policy["min_holdout_n"] is not None:
        min_hn = int(policy["min_holdout_n"])
        if holdout_n < min_hn:
            violations.append(
                f"min_holdout_n: scored {holdout_n} held-out question(s), below policy minimum {min_hn}"
            )

    if "min_k_reps" in policy and policy["min_k_reps"] is not None:
        min_k = int(policy["min_k_reps"])
        k_reps = int(metrics.get("k_reps") or 1)
        if k_reps < min_k:
            violations.append(
                f"min_k_reps: ran k={k_reps} repetition(s), below policy minimum {min_k}"
            )

    if policy.get("require_lint_clean") and not lint_clean:
        violations.append("require_lint_clean: context lint recorded hard refusal(s)")
    if policy.get("require_leak_clean") and not leak_clean:
        violations.append("require_leak_clean: leakage gate failed")

    if "min_lift" in policy and policy["min_lift"] is not None:
        min_lift = float(policy["min_lift"])
        if lift_pts is None or not math.isfinite(float(lift_pts)):
            violations.append(f"min_lift: lift is unavailable (required >= {min_lift:+.1f} pts)")
        elif float(lift_pts) < min_lift - 1e-9:
            violations.append(
                f"min_lift: measured lift {float(lift_pts):+.1f} pts is below policy minimum {min_lift:+.1f} pts"
            )

    if "min_ci_low" in policy and policy["min_ci_low"] is not None:
        min_ci_low = float(policy["min_ci_low"])
        ci_low = (
            float(lift_ci[0])
            if isinstance(lift_ci, (list, tuple)) and len(lift_ci) >= 2 and lift_ci[0] is not None
            else None
        )
        if ci_low is None or not math.isfinite(ci_low):
            violations.append(f"min_ci_low: lift CI lower bound is unavailable (required >= {min_ci_low:+.1f} pts)")
        elif ci_low < min_ci_low - 1e-9:
            violations.append(
                f"min_ci_low: lift CI lower bound {ci_low:+.1f} pts is below policy minimum {min_ci_low:+.1f} pts"
            )

    if "max_regressions" in policy and policy["max_regressions"] is not None:
        max_reg = int(policy["max_regressions"])
        if broke > max_reg:
            violations.append(
                f"max_regressions: context broke {broke} question(s), exceeding policy maximum {max_reg}"
            )

    if "max_cost_delta_usd" in policy and policy["max_cost_delta_usd"] is not None:
        max_cd = float(policy["max_cost_delta_usd"])
        cd = metrics.get("cost_delta_usd")
        if cd is not None and math.isfinite(float(cd)) and float(cd) > max_cd + 1e-9:
            violations.append(
                f"max_cost_delta_usd: cost delta ${float(cd):.4f} exceeds policy maximum ${max_cd:.4f}"
            )

    if "max_latency_delta_ms" in policy and policy["max_latency_delta_ms"] is not None:
        max_ld = float(policy["max_latency_delta_ms"])
        ld = metrics.get("latency_delta_ms")
        if ld is not None and math.isfinite(float(ld)) and float(ld) > max_ld + 1e-9:
            violations.append(
                f"max_latency_delta_ms: latency delta {float(ld):.1f}ms exceeds policy maximum {max_ld:.1f}ms"
            )

    verdict_upper = verdict_word.strip().upper()
    if verdict_upper == "INVALID":
        violations.append("verdict is INVALID: round failed a pre-flight or post-run validity gate")

    allowed = policy.get("allowed_verdicts")
    if isinstance(allowed, list) and allowed:
        norm_allowed = {str(v).strip().upper() for v in allowed}
        if verdict_upper not in norm_allowed:
            violations.append(
                f"allowed_verdicts: verdict {verdict_word!r} not in {sorted(norm_allowed)}"
            )
    elif verdict_upper in ("OVERFIT", "REAL LOSS"):
        violations.append(
            f"verdict is {verdict_upper}: refused by default unless explicitly permitted in allowed_verdicts"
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
    holdout_reads: int | None = None,
    holdout_forced: bool = False,
    lift_points: float | None = None,
    lift_ci_points: list[float] | tuple[float, float] | None = None,
    mcnemar_p: float | None = None,
    fixed: int = 0,
    broke: int = 0,
    gate_defects: int = 0,
    leak_clean: bool = True,
    lint_clean: bool = True,
    k_reps: int | None = None,
    cost_delta_usd: float | None = None,
    latency_delta_ms: float | None = None,
    spec_path: str | pathlib.Path | None = None,
    golds_path: str | pathlib.Path | None = None,
    holdout_ids: list[str] | tuple[str, ...] | None = None,
    runner_id: str = "",
    model_id: str = "",
    db_spec: str | None = None,
    warehouse_dialect: str = "",
    db_role: str | None = None,
    db_role_enforced: bool | None = None,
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
        "holdout_reads": (
            int(holdout_reads)
            if holdout_reads is not None
            else (1 if int(holdout_n) > 0 else 0)
        ),
        "holdout_forced": bool(holdout_forced),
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
    if k_reps is not None:
        metrics["k_reps"] = int(k_reps)
    if cost_delta_usd is not None and math.isfinite(float(cost_delta_usd)):
        metrics["cost_delta_usd"] = round(float(cost_delta_usd), 6)
    if latency_delta_ms is not None and math.isfinite(float(latency_delta_ms)):
        metrics["latency_delta_ms"] = round(float(latency_delta_ms), 2)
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
            "db_role_enforced": (
                bool(db_role_enforced)
                if db_role_enforced is not None
                else (
                    bool(db_role)
                    and str(warehouse_dialect or "").strip().lower() in ("postgres", "snowflake")
                )
            ),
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
    if policy_eval.get("enforced") and isinstance(policy, dict) and policy.get("require_signed") and not resolved_key:
        policy_eval = dict(policy_eval)
        policy_eval["violations"] = list(policy_eval.get("violations") or []) + [
            "require_signed: attestation was not signed (provide --sign-key or CONTEXTLIFT_SIGN_KEY)"
        ]
        policy_eval["passed"] = False
        body["policy"] = policy_eval
        digest = hashlib.sha256(_canonical_json(_unsigned_payload(body))).hexdigest()
        body["content_sha256"] = digest

    if resolved_key:
        clean_key_id = str(key_id or "default")
        sig_payload = f"v2|hmac-sha256|{clean_key_id}|{digest}".encode("utf-8")
        sig = hmac.new(
            resolved_key.encode("utf-8"),
            sig_payload,
            hashlib.sha256,
        ).hexdigest()
        body["signature"] = {
            "version": 2,
            "algorithm": "hmac-sha256",
            "key_id": clean_key_id,
            "hmac_sha256": sig,
        }
    return body


def certification_status(
    attestation: dict[str, Any] | None,
    *,
    arm_matches: bool | None,
    integrity_ok: bool | None,
    require_signature: bool = True,
) -> tuple[bool, str]:
    """Separate statistical certification from local unkeyed SHA-256 integrity.

    An attestation is certified only when:
      1. It is present and passes hash/HMAC verification (`integrity_ok is True`),
      2. When `require_signature` is True (the default), it carries a verified
         HMAC-SHA256 signature (unkeyed local SHA-256 alone cannot certify),
      3. The loaded spec/arm matches the attested arm and spec hash (`arm_matches is True`),
      4. The measured verdict is `REAL GAIN`, with scored held-out questions,
         fresh holdout (`holdout_reads <= 1` and not forced), clean lint/leak/gate
         checks, and non-regression safety, and
      5. Any configured merge policy passed (`policy.passed` is not False).
    """
    if not attestation:
        return False, "no attestation provided"
    if integrity_ok is not True:
        return False, "HMAC integrity check failed"
    sig_block = attestation.get("signature")
    has_sig = isinstance(sig_block, dict)
    if has_sig and sig_block.get("algorithm") != "hmac-sha256":
        return False, f"unsupported signature algorithm: {sig_block.get('algorithm')!r}"
    if require_signature and not has_sig:
        return (
            False,
            "attestation is unsigned (local SHA-256 integrity only; sign with CONTEXTLIFT_SIGN_KEY to certify)",
        )
    if arm_matches is not True:
        return False, "spec modified since attestation"
    metrics = attestation.get("metrics") or {}
    verdict = str(metrics.get("verdict") or "UNKNOWN").strip()
    if verdict.upper() != "REAL GAIN":
        return False, f"verdict is {verdict} (requires REAL GAIN)"
    if "holdout_n" in metrics and int(metrics.get("holdout_n") or 0) <= 0:
        return False, "round has 0 scored held-out questions"
    h_reads = int(metrics.get("holdout_reads") or 0)
    h_forced = bool(metrics.get("holdout_forced", False))
    if h_reads > 1 or h_forced:
        reads_disp = max(h_reads, 2 if h_forced else h_reads)
        return False, f"holdout read {reads_disp} times (forced)"
    if metrics.get("leak_clean") is False:
        return False, "leakage gate failed"
    if metrics.get("lint_clean") is False:
        return False, "context lint recorded hard refusal(s)"
    if int(metrics.get("gate_defects") or 0) > 0:
        return False, f"answer key had {int(metrics.get('gate_defects') or 0)} gate defect(s)"
    if str(metrics.get("safety") or "").strip().upper() == "REGRESSION":
        return False, "safety status is REGRESSION"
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


def parse_verify_keyring(raw: str | None = None) -> dict[str, str]:
    """Parse `CONTEXTLIFT_VERIFY_KEYS` (JSON object or comma-separated `kid=secret` pairs)."""
    text = (os.environ.get("CONTEXTLIFT_VERIFY_KEYS") if raw is None else raw) or ""
    text = text.strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            loaded = json.loads(text)
        except ValueError:
            return {}
        if isinstance(loaded, dict):
            return {str(k): str(v) for k, v in loaded.items() if str(k) and isinstance(v, str) and v}
        return {}
    keyring: dict[str, str] = {}
    for entry in text.split(","):
        if "=" in entry:
            kid, secret = entry.split("=", 1)
            kid = kid.strip()
            secret = secret.strip()
            if kid and secret:
                keyring[kid] = secret
    return keyring


def _parse_verify_keyring() -> dict[str, str]:
    return parse_verify_keyring()


def _resolve_verify_key(sign_key: str | None, key_id: str | None) -> str | None:
    if sign_key is not None:
        return sign_key or None
    keyring = _parse_verify_keyring()
    if keyring:
        kid = str(key_id or "default")
        if kid in keyring:
            return keyring[kid]
    return os.environ.get("CONTEXTLIFT_SIGN_KEY") or None


def _parse_iso_utc(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def verify_attestation(
    source: dict[str, Any] | str | pathlib.Path,
    *,
    sign_key: str | None = None,
    require_signature: bool = False,
    prev_attestation: dict[str, Any] | str | pathlib.Path | None = None,
    max_age_seconds: float | None = None,
) -> tuple[bool, list[str]]:
    """Verify hash integrity, optional HMAC signature (with keyring rotation),
    optional hash chain, and optional attestation freshness TTL."""
    if isinstance(source, (str, pathlib.Path)):
        try:
            data = json.loads(pathlib.Path(source).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return False, [f"invalid attestation JSON ({source}): {exc}"]
    elif isinstance(source, dict):
        data = dict(source)
    else:
        return False, ["attestation payload is not a JSON object"]

    errors: list[str] = []
    if not isinstance(data, dict):
        return False, ["attestation payload is not a JSON object"]

    claimed_sha = str(data.get("content_sha256") or "").strip()
    if not claimed_sha:
        errors.append("missing content_sha256 field")
    else:
        try:
            expected_sha = hashlib.sha256(_canonical_json(_unsigned_payload(data))).hexdigest()
        except ValueError as exc:
            errors.append(f"non-canonical attestation payload: {exc}")
        else:
            if not hmac.compare_digest(claimed_sha.encode("utf-8"), expected_sha.encode("utf-8")):
                errors.append(
                    f"tampered attestation: content_sha256 {claimed_sha[:12]} != recomputed {expected_sha[:12]}"
                )

    if max_age_seconds is not None:
        if isinstance(max_age_seconds, bool) or not math.isfinite(float(max_age_seconds)) or float(max_age_seconds) <= 0:
            errors.append(f"invalid max_age_seconds: {max_age_seconds!r}")
        else:
            ts = _parse_iso_utc(data.get("timestamp"))
            if ts is None:
                errors.append("attestation is missing a valid ISO-8601 timestamp for freshness check")
            else:
                age = (dt.datetime.now(dt.timezone.utc) - ts).total_seconds()
                if age > float(max_age_seconds):
                    errors.append(
                        f"attestation expired: age {int(age)}s exceeds max_age_seconds={int(max_age_seconds)}s"
                    )
                elif age < -300.0:
                    errors.append(
                        f"attestation timestamp is {-int(age)}s in the future (exceeds 300s clock skew limit)"
                    )

    if prev_attestation is not None:
        if isinstance(prev_attestation, (str, pathlib.Path)):
            try:
                prev_data = json.loads(pathlib.Path(prev_attestation).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                errors.append(f"invalid previous attestation JSON ({prev_attestation}): {exc}")
                prev_data = None
        elif isinstance(prev_attestation, dict):
            prev_data = dict(prev_attestation)
        else:
            errors.append("previous attestation payload is not a JSON object")
            prev_data = None
        if isinstance(prev_data, dict):
            expected_prev = str(prev_data.get("content_sha256") or "")
            actual_prev = str(data.get("prev_attestation_sha256") or "")
            if not expected_prev or not hmac.compare_digest(
                actual_prev.encode("utf-8"), expected_prev.encode("utf-8")
            ):
                errors.append(
                    f"hash-chain mismatch: prev_attestation_sha256 {actual_prev[:12]!r} "
                    f"!= expected {expected_prev[:12]!r}"
                )

    sig_block = data.get("signature")
    key_id = sig_block.get("key_id") if isinstance(sig_block, dict) else None
    resolved_key = _resolve_verify_key(sign_key, key_id)

    if require_signature and resolved_key is None:
        errors.append("cannot satisfy --require-signature without --sign-key, CONTEXTLIFT_SIGN_KEY, or CONTEXTLIFT_VERIFY_KEYS")

    if not isinstance(sig_block, dict):
        if require_signature:
            errors.append("attestation is unsigned (--require-signature set)")
        elif resolved_key is not None:
            errors.append("attestation is unsigned but a signing key is configured")
    else:
        alg = sig_block.get("algorithm")
        if alg != "hmac-sha256":
            errors.append(f"unsupported signature algorithm: {alg!r}")
        elif resolved_key is None:
            errors.append(
                "attestation is signed but no --sign-key, CONTEXTLIFT_SIGN_KEY, or matching CONTEXTLIFT_VERIFY_KEYS entry was provided"
            )
        else:
            claimed_sig = str(sig_block.get("hmac_sha256") or "")
            sig_ver = sig_block.get("version")
            if sig_ver == 2:
                kid = str(sig_block.get("key_id") or "default")
                payload_bytes = f"v2|{alg}|{kid}|{claimed_sha}".encode("utf-8")
            else:
                payload_bytes = claimed_sha.encode("utf-8")
            expected_sig = hmac.new(
                resolved_key.encode("utf-8"),
                payload_bytes,
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(claimed_sig.encode("utf-8"), expected_sig.encode("utf-8")):
                errors.append("invalid HMAC-SHA256 signature")

    return (not errors), errors


def _unwrap_otel_source(source: dict[str, Any]) -> dict[str, Any]:
    """Unwrap --workspace JSON envelopes (`{"command": ..., "output": ...}`),
    including envelopes where `output` is a string containing embedded JSON."""
    if isinstance(source, dict) and "command" in source and "output" in source:
        inner = source.get("output")
        if isinstance(inner, dict):
            return dict(inner)
        if isinstance(inner, str) and "{" in inner:
            decoder = json.JSONDecoder()
            idx = inner.find("{")
            while idx != -1:
                try:
                    parsed, _end = decoder.raw_decode(inner, idx)
                except ValueError:
                    idx = inner.find("{", idx + 1)
                    continue
                if isinstance(parsed, dict):
                    return parsed
                idx = inner.find("{", idx + 1)
    return dict(source)


def _derive_ablate_verdict_and_safety(
    ab: dict[str, Any],
    *,
    lift_pts: float | None,
    mcnemar_p: float | None,
    fixed: int,
    broke: int,
    n_questions: int,
) -> tuple[str, str]:
    """Derive canonical verdict + safety words for raw `ablate --json` payloads."""
    from .ablate import DEFAULT_TARGET_PP, questions_for_target

    gates = ab.get("gates") or []
    failed_gates = [
        g for g in gates if isinstance(g, (list, tuple)) and len(g) >= 2 and not bool(g[1])
    ]
    if failed_gates:
        verdict = "INVALID"
    elif (
        fixed + broke > 0
        and mcnemar_p is not None
        and float(mcnemar_p) < 0.05
        and lift_pts is not None
        and float(lift_pts) != 0.0
    ):
        verdict = "REAL GAIN" if float(lift_pts) > 0 else "REAL LOSS"
    else:
        needed = questions_for_target(DEFAULT_TARGET_PP)
        if needed and n_questions < needed:
            verdict = "UNDERPOWERED"
        elif fixed + broke == 0:
            verdict = "NO CHANGE"
        else:
            verdict = "NOT PROVEN"

    from .ablate import safety_word

    safety = safety_word(fixed, broke, None, n_questions)[0]
    return verdict, safety


def build_otel_export(
    source: dict[str, Any],
    *,
    service_name: str = "contextlift",
) -> dict[str, Any]:
    """Convert an attestation, round.json, ablate.json, workspace JSON, or
    bundle verdict.json payload into OTLP-compatible JSON.

    Emits standard `resourceMetrics` and `resourceSpans` dicts with zero external
    OpenTelemetry SDK dependencies so Datadog, Braintrust, MLflow, or Langfuse
    pipelines can ingest contextlift verdicts directly.
    """
    from .ablate import safety_word

    source = _unwrap_otel_source(source)
    parsed_ts = _parse_iso_utc(source.get("timestamp") or source.get("generated_at"))
    ts_dt = parsed_ts if parsed_ts is not None else dt.datetime.now(dt.timezone.utc)
    now_ns = str(int(ts_dt.timestamp() * 1e9))
    round_block = source.get("round") if isinstance(source.get("round"), dict) else {}
    ablation_block = source.get("ablation") if isinstance(source.get("ablation"), dict) else {}
    round_gates_block = source.get("round_gates") if isinstance(source.get("round_gates"), dict) else {}
    metrics_block = (
        source.get("metrics")
        if isinstance(source.get("metrics"), dict)
        else (round_block or ablation_block or source)
    )
    arms = source.get("arms") if isinstance(source.get("arms"), dict) else {}
    runner = source.get("runner") if isinstance(source.get("runner"), dict) else {}
    warehouse = source.get("warehouse") if isinstance(source.get("warehouse"), dict) else {}
    policy_block = source.get("policy") if isinstance(source.get("policy"), dict) else {}

    lift_pts = metrics_block.get("lift_points")
    if lift_pts is None:
        lift_pts = metrics_block.get("lift_pp")
    if lift_pts is None and isinstance(metrics_block.get("lift"), (int, float)):
        lift_pts = float(metrics_block["lift"]) * 100.0
    if lift_pts is None and isinstance(source.get("holdout"), dict):
        lift_pts = source["holdout"].get("lift_points") or source["holdout"].get("lift_pp")

    mcnemar_p = metrics_block.get("mcnemar_p")
    if mcnemar_p is None:
        mcnemar_p = metrics_block.get("p_value")
    if mcnemar_p is None and isinstance(metrics_block.get("clustered"), dict):
        mcnemar_p = metrics_block["clustered"].get("p_value")
    if mcnemar_p is None and isinstance(metrics_block.get("mcnemar"), dict):
        mcnemar_p = metrics_block["mcnemar"].get("p_value")
    if mcnemar_p is None and isinstance(source.get("verdict"), dict):
        mcnemar_p = source["verdict"].get("p_defended")
    if mcnemar_p is None and isinstance(source.get("holdout"), dict):
        mcnemar_p = source["holdout"].get("mcnemar_p") or source["holdout"].get("p_value")

    # Prioritize question-level `per_question` counts over observation-level
    # `fixed_ids`/`broke_ids` so K > 1 OTel metrics never inflate by K.
    per_q = metrics_block.get("per_question")
    fixed_val = metrics_block.get("fixed")
    if fixed_val is None and isinstance(per_q, list) and per_q:
        fixed_val = sum(1 for e in per_q if isinstance(e, dict) and e.get("status") == "fixed")
    if fixed_val is None and isinstance(metrics_block.get("clustered"), dict) and "c" in metrics_block["clustered"]:
        fixed_val = metrics_block["clustered"]["c"]
    if fixed_val is None and isinstance(metrics_block.get("fixed_ids"), list):
        fixed_val = len(metrics_block["fixed_ids"])
    if fixed_val is None and isinstance(metrics_block.get("mcnemar"), dict) and "c" in metrics_block["mcnemar"]:
        fixed_val = metrics_block["mcnemar"]["c"]
    if fixed_val is None and isinstance(source.get("holdout"), dict):
        fixed_val = source["holdout"].get("fixed")
    fixed = int(fixed_val or 0)

    broke_val = metrics_block.get("broke")
    if broke_val is None and isinstance(per_q, list) and per_q:
        broke_val = sum(1 for e in per_q if isinstance(e, dict) and e.get("status") == "broke")
    if broke_val is None and isinstance(metrics_block.get("clustered"), dict) and "b" in metrics_block["clustered"]:
        broke_val = metrics_block["clustered"]["b"]
    if broke_val is None and isinstance(metrics_block.get("broke_ids"), list):
        broke_val = len(metrics_block["broke_ids"])
    if broke_val is None and isinstance(metrics_block.get("mcnemar"), dict) and "b" in metrics_block["mcnemar"]:
        broke_val = metrics_block["mcnemar"]["b"]
    if broke_val is None and isinstance(source.get("holdout"), dict):
        broke_val = source["holdout"].get("broke")
    broke = int(broke_val or 0)

    holdout_n_val = metrics_block.get("holdout_n")
    if holdout_n_val is None:
        holdout_n_val = metrics_block.get("n_scored_holdout")
    if holdout_n_val is None:
        holdout_n_val = (
            metrics_block.get("n_holdout")
            or metrics_block.get("n_questions")
            or metrics_block.get("n_paired")
        )
    if holdout_n_val is None and isinstance(per_q, list) and per_q:
        holdout_n_val = len(per_q)
    if holdout_n_val is None and isinstance(source.get("holdout"), dict):
        holdout_n_val = source["holdout"].get("n") or source["holdout"].get("n_scored")
    holdout_n = int(holdout_n_val or 0)

    raw_verdict = (
        metrics_block.get("verdict")
        or metrics_block.get("ruling")
        or source.get("verdict")
        or source.get("ruling")
        or round_gates_block.get("verdict")
    )
    if isinstance(raw_verdict, dict):
        raw_verdict = raw_verdict.get("word") or raw_verdict.get("ruling")

    raw_safety = (
        metrics_block.get("safety")
        or source.get("safety")
        or round_gates_block.get("safety")
    )
    if isinstance(raw_safety, dict):
        raw_safety = raw_safety.get("word")

    is_ablate_like = (
        "without_context" in metrics_block
        or "with_context" in metrics_block
        or "mcnemar" in metrics_block
    )
    if not raw_verdict and is_ablate_like:
        derived_verdict, derived_safety = _derive_ablate_verdict_and_safety(
            metrics_block,
            lift_pts=float(lift_pts) if lift_pts is not None else None,
            mcnemar_p=float(mcnemar_p) if mcnemar_p is not None else None,
            fixed=fixed,
            broke=broke,
            n_questions=holdout_n,
        )
        verdict = derived_verdict
        safety = str(raw_safety or derived_safety)
    else:
        verdict = str(raw_verdict or "UNKNOWN")
        if raw_safety:
            safety = str(raw_safety)
        elif is_ablate_like:
            safety = safety_word(fixed, broke, None, holdout_n)[0]
        else:
            safety = "UNKNOWN"

    baseline_obj = source.get("baseline") if isinstance(source.get("baseline"), dict) else {}
    candidate_obj = source.get("candidate") if isinstance(source.get("candidate"), dict) else {}
    ctrl_arm = (
        arms.get("control_arm_id")
        or round_block.get("arm_control_hash")
        or source.get("control_arm_id")
        or baseline_obj.get("arm_id")
        or ""
    )
    treat_arm = (
        arms.get("treatment_arm_id")
        or round_block.get("arm_treatment_hash")
        or source.get("treatment_arm_id")
        or candidate_obj.get("arm_id")
        or ""
    )
    model_name = runner.get("model") or round_block.get("model_alias") or ""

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
        _attr("contextlift.control_arm_id", ctrl_arm),
        _attr("contextlift.treatment_arm_id", treat_arm),
        _attr("contextlift.model", model_name),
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

    verdict_upper = verdict.strip().upper()
    policy_failed = policy_block.get("enforced") is True and policy_block.get("passed") is False
    is_error = (
        verdict_upper in ("INVALID", "REAL LOSS", "OVERFIT", "UNKNOWN")
        or broke > 0
        or policy_failed
    )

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
                    "status": {"code": 2 if is_error else 1},
                }],
            }],
        }],
    }
