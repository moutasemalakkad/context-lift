# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Enterprise CI output formatters: JUnit XML and OASIS SARIF v2.1.0.

Pure Python stdlib (`xml.etree.ElementTree`, `json`) so core retains zero
runtime dependencies. All outputs are written atomically and redact secrets.
"""
from __future__ import annotations

import json
import pathlib
import re
import xml.etree.ElementTree as ET
from typing import Any

from . import __version__
from .io_atomic import atomic_write_text
from .workspace import redact_uri_secrets

SARIF_SCHEMA = (
    "https://json.schemastore.org/sarif-2.1.0.json"
)


def _xml_to_string(root: ET.Element) -> str:
    """Serialize an XML ElementTree with pretty indentation and XML header."""
    if hasattr(ET, "indent"):
        ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n"


def gate_to_junit_xml(findings: list[Any], *, suite_name: str = "contextlift.gate") -> str:
    """Render `gate()` findings into a standard JUnit XML report string."""
    total = len(findings)
    failures = sum(1 for f in findings if not getattr(f, "ok", True))

    testsuites = ET.Element("testsuites")
    suite = ET.SubElement(
        testsuites,
        "testsuite",
        attrib={
            "name": suite_name,
            "tests": str(total),
            "failures": str(failures),
            "errors": "0",
            "skipped": "0",
        },
    )
    for finding in findings:
        gold_id = str(getattr(finding, "gold_id", "unknown"))
        ok = bool(getattr(finding, "ok", True))
        defects = list(getattr(finding, "defects", ()) or ())
        warnings = list(getattr(finding, "warnings", ()) or ())
        detail = redact_uri_secrets(str(getattr(finding, "detail", "") or ""))
        tc = ET.SubElement(
            suite,
            "testcase",
            attrib={
                "classname": suite_name,
                "name": gold_id,
            },
        )
        if not ok:
            msg = "+".join(str(d) for d in defects) or "gate defect"
            fail = ET.SubElement(
                tc,
                "failure",
                attrib={
                    "type": msg,
                    "message": detail or msg,
                },
            )
            fail.text = detail or msg
        elif warnings:
            sys_out = ET.SubElement(tc, "system-out")
            sys_out.text = "warnings: " + ", ".join(str(w) for w in warnings)
    return _xml_to_string(testsuites)


def round_to_junit_xml(
    result: Any,
    *,
    policy: dict[str, Any] | None = None,
    suite_name: str = "contextlift.round",
) -> str:
    """Render a `round` result (gates, verdict, regressions, policy) as JUnit XML."""
    testsuites = ET.Element("testsuites")
    cases: list[tuple[str, str, bool, str, str]] = []

    for g in getattr(result, "gates", ()) or ():
        name = f"gate.{getattr(g, 'name', 'unknown')}"
        passed = bool(getattr(g, "passed", True))
        detail = redact_uri_secrets(str(getattr(g, "detail", "") or ""))
        cases.append((suite_name, name, passed, "GateFailed", detail))

    verdict = getattr(result, "verdict", None)
    verdict_word = str(getattr(verdict, "word", "UNKNOWN"))
    verdict_reason = redact_uri_secrets(str(getattr(verdict, "reason", "") or ""))
    verdict_ok = verdict_word not in ("INVALID", "REAL LOSS", "OVERFIT")
    cases.append((
        suite_name,
        "verdict",
        verdict_ok,
        verdict_word,
        f"{verdict_word}: {verdict_reason}",
    ))

    safety_obj = getattr(result, "safety", None)
    if safety_obj is not None:
        broke_ids = list(getattr(safety_obj, "broke_ids", ()) or ())
        safety_word = str(getattr(safety_obj, "word", "UNKNOWN"))
        cases.append((
            suite_name,
            "safety",
            len(broke_ids) == 0,
            safety_word,
            f"{safety_word}: broke {len(broke_ids)} question(s): {', '.join(broke_ids)}"
            if broke_ids
            else f"{safety_word}: 0 regressions",
        ))

    if isinstance(policy, dict) and policy.get("enforced"):
        violations = list(policy.get("violations") or ())
        cases.append((
            suite_name,
            "merge_policy",
            bool(policy.get("passed", False)),
            "PolicyViolation",
            "; ".join(str(v) for v in violations) if violations else "all policy rules passed",
        ))

    failures = sum(1 for _cls, _n, ok, _t, _m in cases if not ok)
    suite = ET.SubElement(
        testsuites,
        "testsuite",
        attrib={
            "name": suite_name,
            "tests": str(len(cases)),
            "failures": str(failures),
            "errors": "0",
            "skipped": "0",
        },
    )
    for cls_name, case_name, ok, fail_type, msg in cases:
        tc = ET.SubElement(
            suite,
            "testcase",
            attrib={"classname": cls_name, "name": case_name},
        )
        if not ok:
            el = ET.SubElement(
                tc,
                "failure",
                attrib={"type": fail_type, "message": msg},
            )
            el.text = msg
        elif msg:
            sys_out = ET.SubElement(tc, "system-out")
            sys_out.text = msg
    return _xml_to_string(testsuites)


def write_junit_xml(path: str | pathlib.Path, xml_text: str) -> pathlib.Path:
    """Atomically write JUnit XML to `path`."""
    target = pathlib.Path(path)
    atomic_write_text(target, xml_text)
    return target


def _sarif_level(severity: str) -> str:
    low = str(severity or "").strip().lower()
    if low in ("refusal", "error", "high", "critical"):
        return "error"
    if low in ("warning", "warn", "medium"):
        return "warning"
    return "note"


def _parse_location(where: str) -> tuple[str, int | None]:
    """Split a `path:line` or `path` descriptor into `(uri, line_number)`."""
    text = redact_uri_secrets(str(where or "").strip())
    m = re.match(r"^([^:\n]+):(\d+)(?::.*)?$", text)
    if m:
        line_no = int(m.group(2))
        return m.group(1), line_no if line_no >= 1 else None
    return text or "spec", None


def lint_to_sarif(report: Any, *, domain: str | None = None) -> dict[str, Any]:
    """Convert a `LintReport` to an OASIS SARIF v2.1.0 dictionary."""
    findings = list(getattr(report, "findings", ()) or ())
    rules_seen: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for finding in findings:
        rule_id = str(getattr(finding, "check", "lint.finding"))
        severity = str(getattr(finding, "severity", "warning"))
        level = _sarif_level(severity)
        where = str(getattr(finding, "where", "") or "")
        detail = redact_uri_secrets(str(getattr(finding, "detail", "") or ""))
        basis = redact_uri_secrets(str(getattr(finding, "basis", "") or ""))

        if rule_id not in rules_seen:
            rules_seen[rule_id] = {
                "id": rule_id,
                "name": rule_id,
                "shortDescription": {"text": f"contextlift lint check: {rule_id}"},
                "defaultConfiguration": {"level": level},
            }

        uri, line_no = _parse_location(where)
        phys: dict[str, Any] = {"artifactLocation": {"uri": uri}}
        if line_no is not None:
            phys["region"] = {"startLine": line_no}

        msg = f"{detail} ({basis})" if basis else detail
        entry: dict[str, Any] = {
            "ruleId": rule_id,
            "level": level,
            "message": {"text": msg or rule_id},
            "locations": [{"physicalLocation": phys}],
        }
        if domain:
            entry["properties"] = {"domain": domain}
        results.append(entry)

    return {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "contextlift",
                        "version": __version__,
                        "informationUri": "https://github.com/contextlift/contextlift",
                        "rules": list(rules_seen.values()),
                    }
                },
                "results": results,
            }
        ],
    }


def scan_hits_to_sarif(
    hits: list[tuple[str, str]],
    *,
    mask_fn=None,
) -> dict[str, Any]:
    """Convert `secret_scan` `(pattern, line)` hits into an OASIS SARIF v2.1.0 dict."""
    rules_seen: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for pattern, line in hits:
        if pattern not in rules_seen:
            # Stable deterministic rule index by insertion order
            rule_id = f"contextlift.secret.{len(rules_seen) + 1:03d}"
            rules_seen[pattern] = {
                "id": rule_id,
                "name": "SecretPatternMatch",
                "shortDescription": {"text": f"Matched restricted secret pattern /{pattern}/"},
                "defaultConfiguration": {"level": "error"},
            }
        else:
            rule_id = rules_seen[pattern]["id"]

        masked = mask_fn(pattern, line) if mask_fn is not None else line
        uri, line_no = _parse_location(masked)
        phys: dict[str, Any] = {"artifactLocation": {"uri": uri}}
        if line_no is not None:
            phys["region"] = {"startLine": line_no}

        results.append({
            "ruleId": rule_id,
            "level": "error",
            "message": {"text": f"Matched restricted pattern /{pattern}/: {masked}"},
            "locations": [{"physicalLocation": phys}],
        })

    return {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "contextlift",
                        "version": __version__,
                        "informationUri": "https://github.com/contextlift/contextlift",
                        "rules": list(rules_seen.values()),
                    }
                },
                "results": results,
            }
        ],
    }


def dumps_sarif(doc: dict[str, Any]) -> str:
    """Serialize a SARIF v2.1.0 document as indented JSON."""
    return json.dumps(doc, indent=2) + "\n"
