# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Zero-dependency JSON-RPC 2.0 stdio MCP server exposing a certified Arm.

`contextlift serve-mcp --spec SPEC [--db DB] [--attestation FILE]` serves the
exact `Arm` (tables, column descriptions, metrics/terms, join paths, rules,
verified examples, and attestation proof) that CI verified, so what CI proves
is byte-identical to what Claude Desktop, Cursor, Claude Code, or production
agents query at runtime.

Pure stdlib (`json`, `sys`, `re`, `pathlib`). Supports both `Content-Length`
LSP-style framing and newline-delimited JSON-RPC 2.0 on stdin/stdout.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import sys
from typing import Any, BinaryIO

from . import __version__
from .attest import attestation_spec_match, certification_status, verify_attestation
from .export import Spec, build_arms
from .runners import Arm

MCP_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_MCP_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
MAX_CONTENT_LENGTH_BYTES = 10 * 1024 * 1024  # 10 MiB framing cap
MAX_HEADER_COUNT = 32
MAX_HEADER_LINE_BYTES = 8192

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "search_schema",
        "description": "Search certified warehouse tables and column descriptions by keyword.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or table/column substring to search."},
                "limit": {"type": "integer", "description": "Maximum tables to return (default 10)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_metric",
        "description": "Look up a certified business metric or glossary term definition.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Metric or business term name."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "get_join_path",
        "description": "Find certified join relationships involving one or two tables.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_table": {"type": "string", "description": "Source table name."},
                "to_table": {"type": "string", "description": "Optional target table name."},
            },
            "required": ["from_table"],
        },
    },
    {
        "name": "list_rules",
        "description": "List certified business reporting rules from the arm, optionally filtered by topic.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Optional keyword filter."},
            },
        },
    },
    {
        "name": "lookup_verified_example",
        "description": "Search certified verified-query examples by natural-language question.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "User question to match against verified queries."},
                "limit": {"type": "integer", "description": "Maximum examples to return (default 3)."},
            },
            "required": ["question"],
        },
    },
    {
        "name": "get_attestation_status",
        "description": "Return the certified arm_id and signed CI attestation verification status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class CertifiedContextMCPServer:
    """In-process JSON-RPC 2.0 MCP handler over a compiled `Arm` and optional attestation."""

    def __init__(
        self,
        spec: Spec,
        *,
        db: str | None = None,
        attestation_path: str | pathlib.Path | None = None,
        sign_key: str | None = None,
        require_signature: bool = False,
        require_certified: bool = False,
        max_age_seconds: float | None = None,
        audit_log: str | pathlib.Path | None = None,
    ):
        self.spec = spec
        _, arm = build_arms(spec)
        self.arm: Arm = arm
        self.db = db
        self.sign_key = sign_key
        self.require_signature = bool(require_signature)
        self.require_certified = bool(require_certified)
        self.max_age_seconds = max_age_seconds
        self.audit_log = pathlib.Path(audit_log) if audit_log else None
        self.attestation: dict[str, Any] | None = None
        self.attestation_verified: bool | None = None
        self.attestation_errors: list[str] = []
        if attestation_path is not None:
            p = pathlib.Path(attestation_path)
            if not p.is_file():
                raise SystemExit(f"attestation file not found: {p}")
            try:
                loaded_att = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise SystemExit(f"could not read attestation file {p}: {exc}") from exc
            if not isinstance(loaded_att, dict):
                raise SystemExit(f"attestation file {p} must contain a JSON object")
            self.attestation = loaded_att
            ok, errs = verify_attestation(
                self.attestation,
                sign_key=sign_key,
                require_signature=self.require_signature,
                max_age_seconds=self.max_age_seconds,
            )
            self.attestation_verified = ok
            self.attestation_errors = errs
        elif self.require_signature:
            raise SystemExit("serve-mcp refused (--require-signature): no --attestation file provided")

        if self.require_signature and not self.attestation_verified:
            detail = "; ".join(self.attestation_errors) or "signature verification failed"
            raise SystemExit(f"serve-mcp refused (--require-signature): {detail}")

        if self.require_signature:
            arm_matches, _cur_sha, _att_sha, _matched = attestation_spec_match(
                self.spec, self.arm.arm_id, self.attestation
            )
            if arm_matches is not True:
                raise SystemExit(
                    "serve-mcp refused (--require-signature): spec or arm does not match the signed attestation"
                )

        if self.require_certified:
            status = self.call_tool("get_attestation_status")
            if not status.get("certified"):
                raise SystemExit(
                    f"serve-mcp refused (--require-certified): {status.get('certification_reason')}"
                )

    def _audit(self, event: dict[str, Any]) -> None:
        if self.audit_log is None:
            return
        record = {
            "timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "arm_id": self.arm.arm_id,
            **event,
        }
        try:
            self.audit_log.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True) + "\n")
        except OSError:
            pass

    def _tokens(self, text: str) -> set[str]:
        return {t for t in re.findall(r"[a-z0-9_]+", (text or "").lower()) if len(t) >= 2}

    def _parse_limit(self, raw: Any, default: int, *, maximum: int = 100) -> int:
        if raw is None:
            return default
        if isinstance(raw, bool):
            raise ValueError("limit must be an integer")
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid limit {raw!r}: expected integer") from exc
        if val < 1:
            raise ValueError("limit must be >= 1")
        return min(val, maximum)

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if arguments is not None and not isinstance(arguments, dict):
            raise ValueError("tool arguments must be a JSON object")
        args = arguments or {}
        if name == "search_schema":
            q = str(args.get("query") or "").strip().lower()
            if not q:
                raise ValueError("search_schema requires a non-empty 'query' string")
            limit = self._parse_limit(args.get("limit"), 10)
            q_toks = self._tokens(q)
            scored: list[tuple[int, dict[str, Any]]] = []
            for tbl in sorted(set(self.arm.tables) | set(self.arm.field_descriptions)):
                tdesc = self.arm.table_descriptions.get(tbl, "")
                cols = self.arm.field_descriptions.get(tbl, {})
                hay = f"{tbl} {tdesc} " + " ".join(f"{c} {d}" for c, d in cols.items())
                hay_l = hay.lower()
                score = (5 if q in hay_l else 0) + len(q_toks & self._tokens(hay_l))
                if score > 0:
                    scored.append((score, {
                        "table": tbl,
                        "description": tdesc,
                        "columns": dict(cols),
                    }))
            scored.sort(key=lambda pair: (-pair[0], pair[1]["table"]))
            return {"arm_id": self.arm.arm_id, "matches": [item for _, item in scored[:limit]]}

        if name == "get_metric":
            q = str(args.get("name") or "").strip().lower()
            q_norm = re.sub(r"[^a-z0-9]+", " ", q).strip()
            if not q or not q_norm:
                raise ValueError("get_metric requires a non-empty 'name' string")
            hits: list[dict[str, Any]] = []
            for term in self.arm.terms:
                tnorm = re.sub(r"[^a-z0-9]+", " ", term.name.lower()).strip()
                if (tnorm and (q_norm in tnorm or tnorm in q_norm)) or q in term.definition.lower():
                    hits.append({
                        "source": "term",
                        "name": term.name,
                        "definition": term.definition,
                        "synonyms": list(term.synonyms),
                    })
            for line in (self.arm.system_instruction or "").splitlines():
                stripped = line.strip()
                if stripped.startswith(("-", "*")) and (q in stripped.lower() or q_norm in re.sub(r"[^a-z0-9]+", " ", stripped.lower())):
                    hits.append({"source": "rule", "rule": stripped})
            return {"arm_id": self.arm.arm_id, "query": args.get("name"), "matches": hits}

        if name == "get_join_path":
            t1 = str(args.get("from_table") or "").strip().lower()
            if not t1:
                raise ValueError("get_join_path requires a non-empty 'from_table' string")
            t2 = str(args.get("to_table") or "").strip().lower()
            found = []
            for rel in self.arm.relationships:
                text = json.dumps(rel).lower()
                if t1 in text and (not t2 or t2 in text):
                    found.append(rel)
            return {"arm_id": self.arm.arm_id, "relationships": found}

        if name == "list_rules":
            topic = str(args.get("topic") or "").strip().lower()
            lines = [
                line.strip()
                for line in (self.arm.system_instruction or "").splitlines()
                if line.strip().startswith(("-", "*"))
            ]
            if topic:
                lines = [rule for rule in lines if topic in rule.lower()]
            return {"arm_id": self.arm.arm_id, "rules": lines}

        if name == "lookup_verified_example":
            q = str(args.get("question") or "").strip()
            if not q:
                raise ValueError("lookup_verified_example requires a non-empty 'question' string")
            limit = self._parse_limit(args.get("limit"), 3)
            q_toks = self._tokens(q)
            ranked: list[tuple[int, dict[str, str]]] = []
            for ex in self.arm.examples:
                overlap = len(q_toks & self._tokens(ex.question))
                if overlap > 0:
                    ranked.append((overlap, {"question": ex.question, "sql": ex.sql}))
            ranked.sort(key=lambda pair: -pair[0])
            return {"arm_id": self.arm.arm_id, "examples": [item for _, item in ranked[:limit]]}

        if name == "get_attestation_status":
            att = self.attestation or {}
            arm_matches, current_spec_sha, att_spec_sha, matched_arm_id = attestation_spec_match(
                self.spec, self.arm.arm_id, self.attestation
            )
            signed = isinstance(att.get("signature"), dict)
            certified, cert_reason = certification_status(
                self.attestation,
                arm_matches=arm_matches,
                integrity_ok=self.attestation_verified,
            )
            return {
                "arm_id": matched_arm_id,
                "db_configured": bool(self.db),
                "has_attestation": self.attestation is not None,
                "attestation_verified": self.attestation_verified,
                "local_integrity_ok": bool(self.attestation_verified),
                "signed": signed,
                "attestation_arm_matches": arm_matches,
                "spec_sha256": current_spec_sha,
                "attested_spec_sha256": att_spec_sha,
                "certified": certified,
                "certification_reason": cert_reason,
                "attestation_errors": self.attestation_errors,
                "verdict": (att.get("metrics") or {}).get("verdict"),
                "safety": (att.get("metrics") or {}).get("safety"),
                "lift_points": (att.get("metrics") or {}).get("lift_points"),
                "content_sha256": att.get("content_sha256"),
            }

        raise KeyError(f"unknown tool: {name}")

    def handle_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request and return the response dict (or None for notifications)."""
        is_notification = "id" not in msg
        req_id = msg.get("id")
        if not is_notification and req_id is not None and (
            isinstance(req_id, bool) or not isinstance(req_id, (str, int, float))
        ):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: id must be string, number, or null"},
            }
        if msg.get("jsonrpc") != "2.0":
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: jsonrpc must be '2.0'"},
            }
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: method must be a non-empty string"},
            }
        raw_params = msg.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: expected JSON object"},
            }

        if is_notification or method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "").strip()
            negotiated = (
                client_proto
                if client_proto in SUPPORTED_MCP_PROTOCOL_VERSIONS
                else MCP_PROTOCOL_VERSION
            )
            self._audit({"method": "initialize", "protocolVersion": negotiated})
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "contextlift-mcp",
                        "version": __version__,
                        "arm_id": self.arm.arm_id,
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            self._audit({"method": "tools/list"})
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}

        if method == "tools/call":
            tname = str(params.get("name") or "")
            raw_targs = params.get("arguments")
            if raw_targs is not None and not isinstance(raw_targs, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid arguments: expected JSON object"},
                }
            targs = raw_targs or {}
            try:
                result_obj = self.call_tool(tname, targs)
                self._audit({"method": "tools/call", "tool": tname, "ok": True})
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result_obj, indent=2)}],
                        "structuredContent": result_obj,
                        "isError": False,
                    },
                }
            except (KeyError, ValueError) as exc:
                self._audit({"method": "tools/call", "tool": tname, "ok": False, "error": str(exc)})
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": str(exc)},
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _write_frame(self, writer: BinaryIO, resp: dict[str, Any], *, framed: bool) -> None:
        encoded = json.dumps(resp).encode("utf-8")
        if framed:
            writer.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
        else:
            writer.write(encoded + b"\n")
        writer.flush()

    def serve_stdio(
        self,
        in_stream: BinaryIO | None = None,
        out_stream: BinaryIO | None = None,
    ) -> int:
        """Serve MCP JSON-RPC 2.0 over stdio until EOF."""
        reader = in_stream or getattr(sys.stdin, "buffer", None) or sys.__stdin__.buffer
        writer = out_stream or getattr(sys.stdout, "buffer", None) or sys.__stdout__.buffer
        while True:
            line = reader.readline(MAX_CONTENT_LENGTH_BYTES + 1)
            if not line:
                break
            if len(line) > MAX_CONTENT_LENGTH_BYTES and not line.endswith(b"\n"):
                self._write_frame(
                    writer,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": f"line exceeds {MAX_CONTENT_LENGTH_BYTES} byte limit",
                        },
                    },
                    framed=False,
                )
                break
            stripped = line.strip()
            if not stripped:
                continue

            framed = False
            # Support LSP/MCP headers in any order (e.g., Content-Type before Content-Length),
            # while bounding header count and header line size fail-closed.
            is_header_block = (
                not stripped.startswith((b"{", b"["))
                and b":" in stripped
                and stripped.split(b":", 1)[0].strip().lower() in (b"content-length", b"content-type")
            )
            if is_header_block:
                framed = True
                headers: dict[bytes, bytes] = {}
                header_err: str | None = None
                cur_line = line
                header_count = 0
                while True:
                    if not cur_line or cur_line in (b"\r\n", b"\n"):
                        break
                    header_count += 1
                    if header_count > MAX_HEADER_COUNT:
                        header_err = f"too many headers (max {MAX_HEADER_COUNT})"
                        break
                    if len(cur_line) > MAX_HEADER_LINE_BYTES:
                        header_err = f"header line exceeds {MAX_HEADER_LINE_BYTES} byte limit"
                        break
                    if b":" not in cur_line:
                        header_err = "malformed header line"
                        break
                    hname, hval = cur_line.split(b":", 1)
                    hkey = hname.strip().lower()
                    hval_clean = hval.strip()
                    if hkey == b"content-length" and hkey in headers and headers[hkey] != hval_clean:
                        header_err = "conflicting duplicate Content-Length headers"
                        break
                    headers[hkey] = hval_clean
                    cur_line = reader.readline(MAX_HEADER_LINE_BYTES + 1)
                if header_err is not None:
                    self._write_frame(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32600, "message": header_err},
                        },
                        framed=True,
                    )
                    break
                raw_len = headers.get(b"content-length")
                if raw_len is None:
                    self._write_frame(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Missing Content-Length header"},
                        },
                        framed=True,
                    )
                    break
                try:
                    length = int(raw_len)
                except ValueError:
                    self._write_frame(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Invalid Content-Length header"},
                        },
                        framed=True,
                    )
                    break
                if length < 0 or length > MAX_CONTENT_LENGTH_BYTES:
                    self._write_frame(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32600,
                                "message": (
                                    f"Content-Length {length} out of bounds "
                                    f"(0..{MAX_CONTENT_LENGTH_BYTES} bytes)"
                                ),
                            },
                        },
                        framed=True,
                    )
                    break
                raw = reader.read(length)
                if len(raw) < length:
                    break
            else:
                if len(stripped) > MAX_CONTENT_LENGTH_BYTES:
                    self._write_frame(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32600,
                                "message": f"message exceeds {MAX_CONTENT_LENGTH_BYTES} byte limit",
                            },
                        },
                        framed=False,
                    )
                    break
                raw = stripped

            try:
                msg = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                resp: dict[str, Any] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            else:
                if isinstance(msg, dict):
                    resp = self.handle_request(msg)
                else:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
                    }

            if resp is not None:
                self._write_frame(writer, resp, framed=framed)
        return 0
