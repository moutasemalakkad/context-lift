# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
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


_YAML_AMBIGUOUS_WORDS = frozenset({
    "true", "false", "null", "yes", "no", "on", "off", "y", "n",
    "~", "=", "<<", ".inf", "+.inf", "-.inf", ".nan",
})
_YAML_NUMBER_OR_DATE_RE = re.compile(
    r"^(?:"
    r"[+-]?(?:0[xX][0-9a-fA-F_]+|0[oO][0-7_]+|0[bB][01_]+|0[0-9_]+)"
    r"|[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    r"|\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:?\d{2})?)?"
    r")$"
)


def _sanitize_comment(value: Any) -> str:
    """Keep YAML header comment fields strictly single-line so newlines cannot inject keys."""
    s = str(value or "")
    for ch in ("\r", "\n", "\u0085", "\u2028", "\u2029"):
        s = s.replace(ch, " ")
    return " ".join(s.split())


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
        or any(
            ch in s
            for ch in (
                ":", "#", "\n", "\r", "\t", "'", '"', "{", "}", "[", "]",
                ",", "&", "*", "!", "|", ">", "%", "@", "`",
            )
        )
        or any(ord(ch) < 0x20 or ch in ("\u0085", "\u2028", "\u2029") for ch in s)
        or s[0] in (" ", "-", "?", "~", "=")
        or s[-1] == " "
        or s.lower() in _YAML_AMBIGUOUS_WORDS
        or bool(_YAML_NUMBER_OR_DATE_RE.match(s))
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


_NEGATIVE_RULE_PREFIXES = (
    "never ",
    "do not ",
    "don't ",
    "must not ",
    "avoid ",
    "do not use ",
)
_AGG_OR_FORMULA_RE = re.compile(
    r"\b(?:SUM|COUNT|AVG|MIN|MAX|MEDIAN|PERCENTILE|COALESCE|NULLIF|CASE)\s*\(|[/*+-]",
    re.I,
)
_METRIC_SQL_RE = re.compile(
    r"\b(?:SUM|COUNT|AVG|MIN|MAX|MEDIAN|PERCENTILE|COALESCE|NULLIF|ROUND|CAST|SAFE_DIVIDE)\s*\("
    r"|\bCASE\s+WHEN\b"
    r"|\b[a-z_][a-z0-9_.]*\s+[/*+-]\s+[a-z0-9_.(]",
    re.I,
)
_PREDICATE_RE = re.compile(
    r"(?:!=|<>|<=|>=|=|\b(?:IN|NOT\s+IN|IS\s+NULL|IS\s+NOT\s+NULL|BETWEEN|LIKE|ILIKE)\b)",
    re.I,
)
_EXCLUSION_CUE_RE = re.compile(
    r"\b(?:excluding|exclude|except|omit|omitting|without)\b"
    r"(?:\s+(?:rows\s+where|records\s+where|where|any|all))?\s*$",
    re.I,
)


def _has_sql_metric_content(rhs: str) -> bool:
    """Return True only when a rule/term RHS carries a backticked SQL formula,
    SQL aggregate/CASE call, or explicit SQL expression (never pure English prose)."""
    if re.search(r"`[^`]+`", rhs):
        return True
    return bool(_METRIC_SQL_RE.search(rhs))


def _compile_rule_expression(rhs: str) -> str:
    """Extract a metric formula from a rule RHS while preserving WHERE/exclusion predicates."""
    matches = [m for m in re.finditer(r"`([^`]+)`", rhs) if m.group(1).strip()]
    backticks = [m.group(1).strip() for m in matches]
    if not backticks:
        return rhs
    if len(backticks) == 1:
        return backticks[0]

    # Pick the primary formula (aggregate or arithmetic expression), never discarding it
    # in favor of a trailing filter predicate.
    primary_idx: int | None = None
    for idx, seg in enumerate(backticks):
        if _AGG_OR_FORMULA_RE.search(seg) and not re.match(r"^\s*WHERE\b", seg, re.I):
            primary_idx = idx
            break
    if primary_idx is None:
        for idx, seg in enumerate(backticks):
            if not _PREDICATE_RE.search(seg):
                primary_idx = idx
                break
    if primary_idx is None:
        primary_idx = 0

    primary = backticks[primary_idx]
    filters: list[str] = []
    for idx, m in enumerate(matches):
        if idx == primary_idx:
            continue
        seg = m.group(1).strip()
        cleaned = re.sub(r"^\s*WHERE\s+", "", seg, flags=re.I).strip()
        if cleaned and _PREDICATE_RE.search(cleaned):
            # Avoid duplicating a predicate already inside the primary expression.
            if cleaned.lower() not in primary.lower():
                prev_end = matches[idx - 1].end() if idx > 0 else 0
                lead_text = rhs[prev_end : m.start()].rstrip(" :,-")
                if _EXCLUSION_CUE_RE.search(lead_text) and not re.match(r"^NOT\b", cleaned, re.I):
                    cleaned = f"NOT ({cleaned})"
                filters.append(cleaned)

    if not filters:
        return primary
    joined_filter = " AND ".join(filters)
    if re.search(r"\b(?:SUM|COUNT|AVG|MIN|MAX)\s*\(", primary, re.I) and "FILTER" not in primary.upper():
        return f"{primary} FILTER (WHERE {joined_filter})"
    if "WHERE" not in primary.upper():
        return f"{primary} WHERE {joined_filter}"
    return f"{primary} AND {joined_filter}"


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
            # Negative rules ("never ...", "do not ...") stay in custom_instructions,
            # not as executable metric formulas.
            if (
                raw_name.lower().startswith(_NEGATIVE_RULE_PREFIXES)
                or rhs.lower().startswith(_NEGATIVE_RULE_PREFIXES)
            ):
                continue
            # Pure-prose business rules without any SQL aggregate, expression, or
            # backticked formula stay in custom_instructions rather than invalid `expr:`.
            if not _has_sql_metric_content(rhs):
                continue
            key = re.sub(r"[^a-z0-9]+", "_", raw_name.lower()).strip("_")
            if not key or key in seen:
                continue
            seen.add(key)
            expr = _compile_rule_expression(rhs)
            metrics.append({
                "name": key,
                "display_name": raw_name,
                "description": rhs,
                "expression": expr,
            })
    for term in spec.terms:
        if term.name.strip().lower().startswith(_NEGATIVE_RULE_PREFIXES):
            continue
        if term.definition.strip().lower().startswith(_NEGATIVE_RULE_PREFIXES):
            continue
        if not _has_sql_metric_content(term.definition):
            continue
        key = re.sub(r"[^a-z0-9]+", "_", term.name.lower()).strip("_")
        if key and key not in seen:
            seen.add(key)
            metrics.append({
                "name": key,
                "display_name": term.name,
                "description": term.definition,
                "expression": _compile_rule_expression(term.definition),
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
        f"# Compiled by contextlift compile (--target {_sanitize_comment(target)}) (https://github.com/moutasemalakkad/context-lift)",
        f"# arm_id: {_sanitize_comment(arm_id)}",
    ]
    safe_reason = _sanitize_comment(certification_reason)
    if attestation:
        ok = integrity_ok
        errs = [_sanitize_comment(e) for e in (integrity_errors or [])]
        if ok is None:
            ok, raw_errs = verify_attestation(attestation)
            errs = [_sanitize_comment(e) for e in raw_errs]
        m = attestation.get("metrics") or {}
        verdict = _sanitize_comment(m.get("verdict") or "UNKNOWN")
        lift = m.get("lift_points")
        try:
            lift_str = f"{float(lift):+.1f} pts" if lift is not None else "n/a"
        except (TypeError, ValueError):
            lift_str = "n/a"
        sha = _sanitize_comment(str(attestation.get("content_sha256") or "")[:16])
        cert_text = "YES" if certified else f"NO ({safe_reason})"
        lines.append(
            f"# attestation: {verdict} ({lift_str}), sha256={sha}, "
            f"integrity={'VERIFIED' if ok else 'INVALID (' + '; '.join(errs) + ')'}, "
            f"certified={cert_text}"
        )
    else:
        lines.append(f"# integrity=NONE, certified=NO ({safe_reason})")
    return lines


def _logical_table_names(tables: list[str]) -> dict[str, str]:
    """Assign collision-free logical names while keeping bare leaf names when unique."""
    leaf_counts: dict[str, int] = {}
    for tbl in tables:
        leaf = tbl.rsplit(".", 1)[-1]
        leaf_counts[leaf] = leaf_counts.get(leaf, 0) + 1
    out: dict[str, str] = {}
    for tbl in tables:
        leaf = tbl.rsplit(".", 1)[-1]
        out[tbl] = leaf if leaf_counts[leaf] == 1 else tbl.replace(".", "__")
    return out


def _is_complex_join_on(on: str, eq_pairs: list[tuple[str, str]]) -> bool:
    """True when `on` carries SCD-2 ranges, inequalities, or extra filter predicates."""
    if not on.strip():
        return False
    if not eq_pairs:
        return True
    upper = on.upper()
    if any(
        tok in upper
        for tok in ("BETWEEN", ">=", "<=", "!=", "<>", "<", ">", " OR ", "IS NULL", "IS NOT NULL")
    ):
        return True
    # Check for literal comparisons such as `b.is_current = 1` or `b.status = 'active'`
    if re.search(r"(?<![<>!])=(?!=)\s*(?:'[^']*'|\d+\b|TRUE\b|FALSE\b)", on, re.I):
        return True
    return False


def _align_join_columns(
    left_table: str,
    right_table: str,
    on: str,
) -> list[tuple[str, str]]:
    """Extract equi-join `(left_col, right_col)` pairs aligned to `left_table` /
    `right_table` ownership even when the ON clause writes the right table first."""
    raw_pairs = re.findall(r"([\w.]+)\s*(?<![<>!])=(?!=)\s*([\w.]+)", on)
    left_keys = {
        k
        for k in (left_table.strip().lower(), left_table.strip().rsplit(".", 1)[-1].lower())
        if k
    }
    right_keys = {
        k
        for k in (right_table.strip().lower(), right_table.strip().rsplit(".", 1)[-1].lower())
        if k
    }

    def _side_of(token: str) -> str | None:
        if "." not in token:
            return None
        prefix = token.rsplit(".", 1)[0].strip().lower()
        leaf = prefix.rsplit(".", 1)[-1]
        in_left = prefix in left_keys or leaf in left_keys
        in_right = prefix in right_keys or leaf in right_keys
        if in_left and not in_right:
            return "left"
        if in_right and not in_left:
            return "right"
        return None

    aligned: list[tuple[str, str]] = []
    for a, b in raw_pairs:
        if a.isdigit() or b.isdigit():
            continue
        if a.lower() in ("true", "false", "null") or b.lower() in ("true", "false", "null"):
            continue
        side_a = _side_of(a)
        side_b = _side_of(b)
        if side_a == "right" or side_b == "left":
            a, b = b, a
        aligned.append((a.rsplit(".", 1)[-1], b.rsplit(".", 1)[-1]))
    return aligned


def compile_spec(
    spec: Spec,
    target: str,
    *,
    out_path: str | pathlib.Path | None = None,
    attestation: dict[str, Any] | str | pathlib.Path | None = None,
    sign_key: str | None = None,
    require_signature: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Compile `spec` to `ossie`, `snowflake-yaml`, or `dbt-yaml`."""
    if target not in VALID_TARGETS:
        raise ValueError(f"unsupported compile target {target!r}; expected one of {VALID_TARGETS}")

    att_data: dict[str, Any] | None = None
    if isinstance(attestation, (str, pathlib.Path)):
        try:
            loaded = json.loads(pathlib.Path(attestation).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"could not read attestation file {attestation}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise SystemExit(f"attestation file {attestation} must contain a JSON object")
        att_data = loaded
    elif isinstance(attestation, dict):
        att_data = dict(attestation)

    _ctrl, treat = build_arms(spec)
    arm_matches, current_spec_sha, att_spec_sha, arm_id = attestation_spec_match(
        spec, treat.arm_id, att_data
    )
    att_ok: bool | None = None
    att_errs: list[str] = []
    if att_data is not None:
        att_ok, att_errs = verify_attestation(
            att_data, sign_key=sign_key, require_signature=require_signature
        )
    elif require_signature:
        raise SystemExit(
            "compile refused (--require-signature): no --attestation file was provided"
        )
    if require_signature and not att_ok:
        raise SystemExit(
            f"compile refused (--require-signature): {'; '.join(att_errs) or 'attestation verification failed'}"
        )
    if require_signature and arm_matches is not True:
        raise SystemExit(
            "compile refused (--require-signature): spec or arm does not match the signed attestation"
        )

    signed = bool(att_data and isinstance(att_data.get("signature"), dict))
    certified, cert_reason = certification_status(
        att_data,
        arm_matches=arm_matches,
        integrity_ok=att_ok,
        require_signature=True,
    )
    rule_metrics = _extract_rule_metrics(spec)

    if certified:
        proof_note = f"Certified contextlift arm {_sanitize_comment(arm_id)}"
    else:
        proof_note = (
            f"UNVERIFIED contextlift arm {_sanitize_comment(arm_id)} "
            f"(not certified: {_sanitize_comment(cert_reason)})"
        )
    if att_data:
        m = att_data.get("metrics") or {}
        proof_note += (
            f" | verdict={_sanitize_comment(m.get('verdict', 'UNKNOWN'))} "
            f"| sha256={_sanitize_comment(str(att_data.get('content_sha256') or '')[:12])}"
        )

    sorted_tables = sorted(spec.schemas)
    logical_of = _logical_table_names(sorted_tables)

    if target == "ossie":
        datasets = []
        for tbl in sorted_tables:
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
                "name": logical_of[tbl],
                "source": tbl,
                "description": ts.description or "",
                "fields": fields,
            })
        relationships = []
        for idx, rel in enumerate(spec.relationships, start=1):
            left = str(rel.get("left") or rel.get("from") or "")
            right = str(rel.get("right") or rel.get("to") or "")
            on = str(rel.get("on") or "")
            eq_pairs = _align_join_columns(left, right, on)
            from_cols = [a for a, _ in eq_pairs]
            to_cols = [b for _, b in eq_pairs]
            rel_entry: dict[str, Any] = {
                "name": str(rel.get("relationship") or f"rel_{idx}"),
                "from": logical_of.get(left, left.rsplit(".", 1)[-1]),
                "to": logical_of.get(right, right.rsplit(".", 1)[-1]),
                "from_columns": from_cols,
                "to_columns": to_cols,
            }
            if _is_complex_join_on(on, eq_pairs):
                rel_entry["join_sql"] = on
            relationships.append(rel_entry)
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
        for tbl in sorted_tables:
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
                "name": logical_of[tbl],
                "base_table": tbl,
                "description": ts.description or "",
                "dimensions": dims,
            })
        sf_rels = []
        for idx, rel in enumerate(spec.relationships, start=1):
            raw_left = str(rel.get("left") or rel.get("from") or "")
            raw_right = str(rel.get("right") or rel.get("to") or "")
            left = logical_of.get(raw_left, raw_left.rsplit(".", 1)[-1])
            right = logical_of.get(raw_right, raw_right.rsplit(".", 1)[-1])
            on = str(rel.get("on") or "")
            eq_pairs = _align_join_columns(raw_left, raw_right, on)
            cols = [
                {"left_column": a, "right_column": b}
                for a, b in eq_pairs
            ]
            sf_entry: dict[str, Any] = {
                "name": str(rel.get("relationship") or f"rel_{idx}"),
                "left_table": left,
                "right_table": right,
                "relationship_columns": cols,
            }
            if _is_complex_join_on(on, eq_pairs):
                sf_entry["expr"] = on
            sf_rels.append(sf_entry)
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
        for tbl in sorted_tables:
            ts = spec.schemas[tbl]
            model_entry: dict[str, Any] = {
                "name": tbl.rsplit(".", 1)[-1],
                "description": ts.description or "",
                "columns": [
                    {"name": cname, "description": str(meta.get("description") or "")}
                    for cname, meta in sorted(ts.columns.items())
                ],
            }
            if "." in tbl:
                model_entry["config"] = {"schema": tbl.rsplit(".", 1)[0]}
            models.append(model_entry)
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
        "local_integrity_ok": bool(att_ok) if att_ok is not None else False,
        "signed": signed,
        "certification_reason": cert_reason,
        "attestation_verified": att_ok,
        "attestation_arm_matches": arm_matches,
        "spec_sha256": current_spec_sha,
        "attested_spec_sha256": att_spec_sha,
        "out": str(out_path) if out_path else None,
    }
