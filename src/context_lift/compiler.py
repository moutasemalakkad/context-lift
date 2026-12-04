# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Bidirectional verified context compiler (`contextlift compile`).

Compiles a contextlift `--spec` directory into standard enterprise semantic
formats (`ossie`, `snowflake-yaml`, `dbt-yaml`) with `arm_id` and optional
signed attestation metadata (`verdict`, `lift_points`, `content_sha256`)
stamped into the output header so downstream tools consume certified context.

Pure stdlib YAML/JSON emitter: zero `pyyaml` dependency required.
"""
from __future__ import annotations

import json
import pathlib
import re
from typing import Any

from .attest import attestation_spec_match, certification_status, verify_attestation
from .export import Spec, build_arms
from .io_atomic import atomic_write_text

VALID_TARGETS = ("ossie", "snowflake-yaml", "dbt-yaml")


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    if (
        not s
        or any(ch in s for ch in (":", "#", "\n", "\r", "'", '"', "{", "}", "[", "]", ",", "&", "*", "!", "|", ">", "%", "@", "`"))
        or s[0] in (" ", "-", "?")
        or s[-1] == " "
        or s.lower() in ("true", "false", "null", "yes", "no", "on", "off")
    ):
        return json.dumps(s, ensure_ascii=False)
    return s


def _dump_yaml(obj: Any, indent: int = 0) -> list[str]:
    """Minimal deterministic pure-stdlib YAML serializer for dicts, lists, and scalars."""
    pad = " " * indent
    if isinstance(obj, dict):
        if not obj:
            return [f"{pad}{{}}"]
        lines: list[str] = []
        for k, v in obj.items():
            key_str = _yaml_scalar(str(k))
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{key_str}:")
                lines.extend(_dump_yaml(v, indent + 2))
            else:
                lines.append(f"{pad}{key_str}: {_yaml_scalar(v) if not isinstance(v, (dict, list)) else ('{}' if isinstance(v, dict) else '[]')}")
        return lines
    if isinstance(obj, list):
        if not obj:
            return [f"{pad}[]"]
        lines = []
        for item in obj:
            if isinstance(item, dict) and item:
                items = list(item.items())
                first_k, first_v = items[0]
                if isinstance(first_v, (dict, list)) and first_v:
                    lines.append(f"{pad}- {_yaml_scalar(str(first_k))}:")
                    lines.extend(_dump_yaml(first_v, indent + 4))
                else:
                    val_s = _yaml_scalar(first_v) if not isinstance(first_v, (dict, list)) else ("{}" if isinstance(first_v, dict) else "[]")
                    lines.append(f"{pad}- {_yaml_scalar(str(first_k))}: {val_s}")
                for k, v in items[1:]:
                    if isinstance(v, (dict, list)) and v:
                        lines.append(f"{pad}  {_yaml_scalar(str(k))}:")
                        lines.extend(_dump_yaml(v, indent + 4))
                    else:
                        val_s = _yaml_scalar(v) if not isinstance(v, (dict, list)) else ("{}" if isinstance(v, dict) else "[]")
                        lines.append(f"{pad}  {_yaml_scalar(str(k))}: {val_s}")
            elif isinstance(item, list):
                lines.append(f"{pad}-")
                lines.extend(_dump_yaml(item, indent + 2))
            else:
                lines.append(f"{pad}- {_yaml_scalar(item)}")
        return lines
    return [f"{pad}{_yaml_scalar(obj)}"]


def _extract_rule_metrics(spec: Spec) -> list[dict[str, str]]:
    """Extract structured metric definitions from spec rules and vocabulary terms."""
    metrics: list[dict[str, str]] = []
    seen: set[str] = set()
    rule_pat = re.compile(r'^\s*[-*]\s*"([^"]+)"\s*->\s*(.+)$')
    for _fname, body in spec.rules:
        for line in body.splitlines():
            m = rule_pat.match(line)
            if not m:
                continue
            raw_name = m.group(1).strip()
            rhs = m.group(2).strip()
            key = re.sub(r"[^a-z0-9]+", "_", raw_name.lower()).strip("_")
            if not key or key in seen:
                continue
            seen.add(key)
            backticks = re.findall(r"`([^`]+)`", rhs)
            expr = backticks[-1] if backticks else rhs
            metrics.append({
                "name": key,
                "display_name": raw_name,
                "description": rhs,
                "expression": expr,
            })
    for term in spec.terms:
        key = re.sub(r"[^a-z0-9]+", "_", term.name.lower()).strip("_")
        if key and key not in seen:
            seen.add(key)
            metrics.append({
                "name": key,
                "display_name": term.name,
                "description": term.definition,
                "expression": term.definition,
            })
    return metrics


def _header_lines(
    arm_id: str,
    target: str,
    attestation: dict[str, Any] | None,
    *,
    integrity_ok: bool | None = None,
    integrity_errors: list[str] | None = None,
    certified: bool = False,
    certification_reason: str = "no attestation provided",
) -> list[str]:
    lines = [
        f"# Compiled by contextlift compile (--target {target})",
        f"# arm_id: {arm_id}",
    ]
    if attestation:
        ok = integrity_ok
        errs = list(integrity_errors or [])
        if ok is None:
            ok, errs = verify_attestation(attestation)
        m = attestation.get("metrics") or {}
        verdict = m.get("verdict") or "UNKNOWN"
        lift = m.get("lift_points")
        lift_str = f"{float(lift):+.1f} pts" if lift is not None else "n/a"
        sha = str(attestation.get("content_sha256") or "")[:16]
        cert_text = "YES" if certified else f"NO ({certification_reason})"
        lines.append(
            f"# attestation: {verdict} ({lift_str}), sha256={sha}, "
            f"integrity={'VERIFIED' if ok else 'INVALID (' + '; '.join(errs) + ')'}, "
            f"certified={cert_text}"
        )
    else:
        lines.append(f"# integrity=NONE, certified=NO ({certification_reason})")
    return lines


def compile_spec(
    spec: Spec,
    target: str,
    *,
    out_path: str | pathlib.Path | None = None,
    attestation: dict[str, Any] | str | pathlib.Path | None = None,
    sign_key: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Compile `spec` to `ossie`, `snowflake-yaml`, or `dbt-yaml`."""
    if target not in VALID_TARGETS:
        raise ValueError(f"unsupported compile target {target!r}; expected one of {VALID_TARGETS}")

    att_data: dict[str, Any] | None = None
    if isinstance(attestation, (str, pathlib.Path)):
        att_data = json.loads(pathlib.Path(attestation).read_text(encoding="utf-8"))
    elif isinstance(attestation, dict):
        att_data = dict(attestation)

    _ctrl, treat = build_arms(spec)
    arm_matches, current_spec_sha, att_spec_sha, arm_id = attestation_spec_match(
        spec, treat.arm_id, att_data
    )
    att_ok: bool | None = None
    att_errs: list[str] = []
    if att_data is not None:
        att_ok, att_errs = verify_attestation(att_data, sign_key=sign_key)
    certified, cert_reason = certification_status(
        att_data, arm_matches=arm_matches, integrity_ok=att_ok
    )
    rule_metrics = _extract_rule_metrics(spec)

    if certified:
        proof_note = f"Certified contextlift arm {arm_id}"
    else:
        proof_note = f"UNVERIFIED contextlift arm {arm_id} (not certified: {cert_reason})"
    if att_data:
        m = att_data.get("metrics") or {}
        proof_note += f" | verdict={m.get('verdict', 'UNKNOWN')} | sha256={str(att_data.get('content_sha256') or '')[:12]}"

    if target == "ossie":
        datasets = []
        for tbl in sorted(spec.schemas):
            ts = spec.schemas[tbl]
            fields = []
            for cname, meta in sorted(ts.columns.items()):
                fields.append({
                    "name": cname,
                    "datatype": "STRING",
                    "description": str(meta.get("description") or ""),
                    "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": cname}]},
                })
            datasets.append({
                "name": tbl.rsplit(".", 1)[-1],
                "source": tbl,
                "description": ts.description or "",
                "fields": fields,
            })
        relationships = []
        for idx, rel in enumerate(spec.relationships, start=1):
            left = str(rel.get("left") or rel.get("from") or "")
            right = str(rel.get("right") or rel.get("to") or "")
            on = str(rel.get("on") or "")
            from_cols, to_cols = [], []
            for pair in re.findall(r"([\w.]+)\s*=\s*([\w.]+)", on):
                from_cols.append(pair[0].rsplit(".", 1)[-1])
                to_cols.append(pair[1].rsplit(".", 1)[-1])
            relationships.append({
                "name": str(rel.get("relationship") or f"rel_{idx}"),
                "from": left.rsplit(".", 1)[-1],
                "to": right.rsplit(".", 1)[-1],
                "from_columns": from_cols,
                "to_columns": to_cols,
            })
        metrics = [
            {
                "name": met["name"],
                "description": met["description"],
                "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": met["expression"]}]},
            }
            for met in rule_metrics
        ]
        doc: dict[str, Any] = {
            "version": "0.1.1",
            "semantic_model": [{
                "name": spec.root.name or "contextlift_spec",
                "ai_context": {
                    "instructions": "\n".join(filter(None, [proof_note, treat.system_instruction])),
                    "examples": [ex.question for ex in spec.examples],
                },
                "datasets": datasets,
                "relationships": relationships,
                "metrics": metrics,
            }],
        }
    elif target == "snowflake-yaml":
        tables = []
        for tbl in sorted(spec.schemas):
            ts = spec.schemas[tbl]
            dims = [
                {
                    "name": cname,
                    "expr": cname,
                    "description": str(meta.get("description") or ""),
                }
                for cname, meta in sorted(ts.columns.items())
            ]
            tables.append({
                "name": tbl.rsplit(".", 1)[-1],
                "base_table": tbl,
                "description": ts.description or "",
                "dimensions": dims,
            })
        sf_rels = []
        for idx, rel in enumerate(spec.relationships, start=1):
            left = str(rel.get("left") or rel.get("from") or "").rsplit(".", 1)[-1]
            right = str(rel.get("right") or rel.get("to") or "").rsplit(".", 1)[-1]
            on = str(rel.get("on") or "")
            cols = [
                {"left_column": a.rsplit(".", 1)[-1], "right_column": b.rsplit(".", 1)[-1]}
                for a, b in re.findall(r"([\w.]+)\s*=\s*([\w.]+)", on)
            ]
            sf_rels.append({
                "name": str(rel.get("relationship") or f"rel_{idx}"),
                "left_table": left,
                "right_table": right,
                "relationship_columns": cols,
            })
        doc = {
            "name": spec.root.name or "contextlift_semantic_view",
            "description": proof_note,
            "custom_instructions": treat.system_instruction,
            "tables": tables,
            "metrics": [
                {"name": m["name"], "description": m["description"], "expr": m["expression"]}
                for m in rule_metrics
            ],
            "relationships": sf_rels,
            "verified_queries": [
                {"question": ex.question, "sql": ex.sql}
                for ex in spec.examples
            ],
        }
    else:  # dbt-yaml
        models = []
        for tbl in sorted(spec.schemas):
            ts = spec.schemas[tbl]
            models.append({
                "name": tbl.rsplit(".", 1)[-1],
                "description": ts.description or "",
                "columns": [
                    {"name": cname, "description": str(meta.get("description") or "")}
                    for cname, meta in sorted(ts.columns.items())
                ],
            })
        doc = {
            "version": 2,
            "models": models,
            "metrics": [
                {
                    "name": m["name"],
                    "description": m["description"],
                    "type": "derived",
                    "type_params": {"expr": m["expression"]},
                }
                for m in rule_metrics
            ],
        }

    is_json = bool(out_path) and str(out_path).lower().endswith(".json")
    if is_json:
        rendered = json.dumps(doc, indent=2) + "\n"
    else:
        header = _header_lines(
            arm_id,
            target,
            att_data,
            integrity_ok=att_ok,
            integrity_errors=att_errs,
            certified=certified,
            certification_reason=cert_reason,
        )
        rendered = "\n".join(header + _dump_yaml(doc)) + "\n"

    if out_path is not None:
        atomic_write_text(out_path, rendered)

    return rendered, {
        "target": target,
        "arm_id": arm_id,
        "tables": len(spec.schemas),
        "metrics": len(rule_metrics),
        "examples": len(spec.examples),
        "certified": certified,
        "certification_reason": cert_reason,
        "attestation_verified": att_ok,
        "attestation_arm_matches": arm_matches,
        "spec_sha256": current_spec_sha,
        "attested_spec_sha256": att_spec_sha,
        "out": str(out_path) if out_path else None,
    }
