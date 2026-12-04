# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Zero-dependency stdlib HTTP runners for OpenAI-compatible and Anthropic APIs.

Supports:
- OpenAI Chat Completions (`--runner openai:gpt-4o`, `OPENAI_API_KEY`)
- Anthropic Messages API (`--runner anthropic:claude-sonnet-4-20250514`,
  `ANTHROPIC_API_KEY`)
- Any OpenAI-compatible local or proxy server via `--base-url` (Ollama, vLLM,
  OpenRouter, LiteLLM, Azure, Cortex/Genie REST proxies)

Pure stdlib (`urllib.request`, `json`, `os`, `stat`, `time`, `urllib.parse`), so
`pyproject.toml` stays `dependencies = []`. Enforces every docs/AUTHORING.md
runner invariant: never sees gold SQL, distinguishes REFUSED from wrong SQL,
tracks retries, reports token-only cost sheets noting warehouse SQL spend is
billed separately, enforces `--budget`, and checks `0o600` permissions on key files.
"""
from __future__ import annotations

import ipaddress
import json
import os
import pathlib
import re
import socket
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from . import REFUSED, Arm, CostSheet, Prediction
from .prompt import render_arm_schema_and_context

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_API_VERSION = "2023-06-01"

# Approximate USD per 1M (input, output) tokens for cost_sheet() estimation.
# Always reported as model-token cost only; warehouse SQL execution is separate.
MODEL_PRICES_PER_M: dict[str, tuple[float, float]] = {
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "o3-mini": (1.10, 4.40),
    "claude-sonnet-4-20250514": (3.00, 15.00),
    "claude-3-7-sonnet-latest": (3.00, 15.00),
    "claude-3-5-sonnet-latest": (3.00, 15.00),
    "claude-3-5-haiku-latest": (0.80, 4.00),
}

_EST_PROMPT_TOKENS_PER_CALL = 1800
_EST_OUTPUT_TOKENS_PER_CALL = 250

_REFUSAL_RE = re.compile(
    r"^\s*(?:INSUFFICIENT|REFUSED|CANNOT\s+ANSWER|I\s+CANNOT\s+(?:ANSWER|GENERATE|WRITE)|"
    r"NOT\s+ENOUGH\s+(?:INFORMATION|CONTEXT)|UNABLE\s+TO\s+(?:ANSWER|GENERATE))\b",
    re.IGNORECASE,
)


_BLOCKED_METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata.azure.internal",
    "metadata",
    "instance-data",
    "169.254.169.254",
    "100.100.100.200",
    "fd00:ec2::254",
})

# RFC 6598 Shared Address Space (CGNAT), including Alibaba Cloud IMDS 100.100.100.200.
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


_NONCANONICAL_INT_RE = re.compile(r"^(?:0x[0-9a-f]+|0o[0-7]+|[0-9]+)$", re.IGNORECASE)
_ALL_NUMERIC_PARTS_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*$", re.IGNORECASE)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect blocker preventing SSRF bypass and API-key leakage."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError(f"HTTP redirects are blocked by SSRF guard (status {code})")


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _is_noncanonical_ip_host(host: str) -> bool:
    """Detect decimal, hex, octal, or short-form IPv4 host encodings (e.g. 2852039166, 0xa9fea9fe, 0251.0376.0251.0376, 169.254.43518, 0)."""
    h = (host or "").strip().lower()
    if not h:
        return False
    if _NONCANONICAL_INT_RE.match(h):
        return True
    if _ALL_NUMERIC_PARTS_RE.match(h):
        parts = h.split(".")
        if len(parts) != 4:
            return True
        for part in parts:
            if part.startswith("0x") or (len(part) > 1 and part.startswith("0")):
                return True
    return False


def _validate_ip_address(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    url: str,
    *,
    allow_loopback: bool = True,
) -> None:
    check_ips = [ip]
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        check_ips.append(ip.ipv4_mapped)
    for addr in check_ips:
        if addr.is_loopback:
            if allow_loopback:
                continue
            raise ValueError(
                f"refusing base_url {url!r}: non-localhost hostname resolved to loopback address {addr} "
                "(SSRF protection); use localhost/127.0.0.1 directly or pass --allow-private-endpoint"
            )
        is_cgnat = isinstance(addr, ipaddress.IPv4Address) and (addr in _CGNAT_NETWORK)
        if (
            addr.is_link_local
            or addr.is_unspecified
            or addr.is_private
            or addr.is_multicast
            or addr.is_reserved
            or is_cgnat
        ):
            raise ValueError(
                f"refusing base_url {url!r}: non-loopback link-local or private address {addr} "
                "is blocked by default (SSRF protection); pass --allow-private-endpoint "
                "(allow_private_endpoint=True) if targeting a trusted VPC/private proxy"
            )


def _resolve_and_validate_host(
    url: str,
    *,
    allow_private_endpoint: bool = False,
    resolver: Callable[..., Any] = socket.getaddrinfo,
) -> None:
    """Resolve DNS hostnames and validate every returned IP against SSRF rules."""
    if allow_private_endpoint:
        return
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost":
        return
    ip_literal = host.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(ip_literal)
    except ValueError:
        ip = None
    if ip is not None:
        _validate_ip_address(ip, url, allow_loopback=True)
        return
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(
            f"refusing base_url {url!r}: DNS lookup failed for {host!r} ({exc}); "
            "cannot verify target IP is public (SSRF protection)"
        ) from exc
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        _validate_ip_address(resolved_ip, url, allow_loopback=False)


def _validate_base_url(
    url: str,
    *,
    allow_private_endpoint: bool = False,
    resolve_dns: bool = False,
    resolver: Callable[..., Any] = socket.getaddrinfo,
) -> str:
    """Validate that a runner endpoint uses http:// or https://, has no control
    chars, rejects non-canonical numeric/octal/hex hosts, and does not target
    cloud metadata, link-local, or non-loopback private network addresses unless
    `allow_private_endpoint=True`.

    Loopback (`localhost`, `127.0.0.1`, `::1`) is always allowed so local
    Ollama/vLLM servers work without extra flags.
    """
    cleaned = str(url or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("base_url must not be empty")
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise ValueError(f"invalid base_url {url!r}: contains control or whitespace characters")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid base_url {url!r}: expected http:// or https:// URL with host")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError(f"invalid base_url {url!r}: missing hostname")

    if not allow_private_endpoint:
        if host in _BLOCKED_METADATA_HOSTS or host.endswith(".internal"):
            raise ValueError(
                f"refusing base_url {url!r}: cloud metadata / internal host {host!r} is blocked by default; "
                "pass --allow-private-endpoint (allow_private_endpoint=True) only for trusted private proxies"
            )
        if _is_noncanonical_ip_host(host):
            raise ValueError(
                f"refusing base_url {url!r}: non-canonical numeric/octal/hex IP host {host!r} "
                "is blocked by SSRF guard"
            )
        # Strip IPv6 zone identifier (e.g. fe80::1%en0) before parsing
        ip_literal = host.split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(ip_literal)
        except ValueError:
            ip = None
        if ip is not None:
            _validate_ip_address(ip, url, allow_loopback=True)
        elif resolve_dns:
            _resolve_and_validate_host(cleaned, allow_private_endpoint=False, resolver=resolver)
    return cleaned


def read_secret_file(path: str | pathlib.Path) -> str:
    """Read an API key from a local file, refusing world- or group-readable permissions."""
    p = pathlib.Path(path)
    if not p.is_file():
        raise ValueError(f"API key file not found: {p}")
    mode = stat.S_IMODE(p.stat().st_mode)
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise PermissionError(
            f"refusing to read API key from {p} with permissions {oct(mode)}; "
            "run `chmod 600` first"
        )
    secret = p.read_text(encoding="utf-8").strip()
    if not secret:
        raise ValueError(f"API key file is empty: {p}")
    return secret


def _resolve_api_key(
    api_key: str | None,
    *,
    env_var: str,
    key_file: str | pathlib.Path | None = None,
    allow_empty: bool = False,
) -> str:
    if api_key is not None and api_key.strip():
        return api_key.strip()
    if key_file is not None:
        return read_secret_file(key_file)
    from_env = (os.environ.get(env_var) or "").strip()
    if from_env:
        return from_env
    if allow_empty:
        return ""
    raise ValueError(
        f"missing API key: set {env_var} or pass an explicit key / 0o600 key_file"
    )


def _price_for_model(model: str) -> tuple[float, float] | None:
    norm = (model or "").strip().lower()
    if norm in MODEL_PRICES_PER_M:
        return MODEL_PRICES_PER_M[norm]
    for prefix, rates in MODEL_PRICES_PER_M.items():
        if norm.startswith(prefix):
            return rates
    return None


def _tokens_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float | None:
    rates = _price_for_model(model)
    if rates is None:
        return None
    in_per_m, out_per_m = rates
    return (prompt_tokens * in_per_m + completion_tokens * out_per_m) / 1_000_000.0


def _looks_like_refusal(raw_text: str) -> bool:
    stripped = (raw_text or "").strip()
    if not stripped:
        return True
    return _REFUSAL_RE.search(stripped) is not None


class _HttpJsonRunnerBase:
    """Shared HTTP transport, retry accounting, budget enforcement, and cost_sheet()."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str,
        api_key: str,
        dialect: str = "SQLite",
        schema: str = "",
        timeout: float = 120.0,
        max_retries: int = 2,
        budget_usd: float | None = None,
        usd_per_call: float | None = None,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        urlopen_fn: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        provider_name: str = "openai",
        allow_private_endpoint: bool = False,
    ):
        if not model or not model.strip():
            raise ValueError("model must not be empty")
        if budget_usd is not None and budget_usd < 0:
            raise ValueError("budget_usd must be non-negative")
        self.model = model.strip()
        self.base_url = _validate_base_url(base_url, allow_private_endpoint=allow_private_endpoint)
        self._api_key = api_key
        self.dialect = dialect
        self.schema = schema
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))
        self.budget_usd = budget_usd
        self.usd_per_call = usd_per_call
        self.temperature = float(temperature)
        self.max_tokens = int(max_tokens)
        self._allow_private_endpoint = bool(allow_private_endpoint)
        self._uses_default_urlopen = urlopen_fn is None
        self._urlopen = urlopen_fn or _NO_REDIRECT_OPENER.open
        self._sleep = sleep_fn
        self.name = f"{provider_name}:{self.model}"
        self.retries = 0
        self._lock = threading.Lock()
        self.usage: dict[str, Any] = {
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_usd": 0.0,
            "refusals": 0,
            "failures": 0,
            "retries": 0,
        }

    def cost_sheet(self, n_questions: int, n_arms: int, k: int) -> CostSheet:
        calls = n_questions * n_arms * k
        if self.usd_per_call is not None:
            return CostSheet(
                calls=calls,
                minutes_at_quota=round(calls * 0.05, 1),
                usd_estimate=calls * self.usd_per_call,
                basis=(
                    f"model tokens only at supplied rate ${self.usd_per_call:.4f}/call; "
                    "warehouse SQL execution is billed separately"
                ),
            )
        rates = _price_for_model(self.model)
        if rates is None:
            return CostSheet(
                calls=calls,
                minutes_at_quota=round(calls * 0.05, 1),
                usd_estimate=None,
                basis=(
                    f"model tokens only ({self.name}, custom/unlisted pricing); "
                    "warehouse SQL execution is billed separately"
                ),
            )
        per_call = (
            _EST_PROMPT_TOKENS_PER_CALL * rates[0]
            + _EST_OUTPUT_TOKENS_PER_CALL * rates[1]
        ) / 1_000_000.0
        return CostSheet(
            calls=calls,
            minutes_at_quota=round(calls * 0.05, 1),
            usd_estimate=round(calls * per_call, 4),
            basis=(
                f"model tokens only (~{_EST_PROMPT_TOKENS_PER_CALL} in / "
                f"{_EST_OUTPUT_TOKENS_PER_CALL} out per call for {self.model}); "
                "warehouse SQL execution is billed separately"
            ),
        )

    def _build_request(self, prompt: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        raise NotImplementedError

    def _extract_reply(self, body: dict[str, Any]) -> tuple[str, int, int]:
        raise NotImplementedError

    def _post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any]) -> tuple[dict[str, Any], int]:
        if not self._allow_private_endpoint and self._uses_default_urlopen:
            _resolve_and_validate_host(url, allow_private_endpoint=False)
        data = json.dumps(payload).encode("utf-8")
        req_headers = {"Content-Type": "application/json", **headers}
        attempts = 0
        call_retries = 0
        while True:
            req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
            try:
                with self._urlopen(req, timeout=self.timeout) as resp:
                    status_code = getattr(resp, "status", getattr(resp, "code", 200))
                    if isinstance(status_code, int) and 300 <= status_code < 400:
                        raise ValueError(
                            f"HTTP redirects are blocked by SSRF guard (status {status_code})"
                        )
                    raw = resp.read()
                parsed = json.loads(raw.decode("utf-8"))
                return parsed, call_retries
            except urllib.error.HTTPError as exc:
                status = getattr(exc, "code", 0)
                if 300 <= status < 400:
                    raise ValueError(
                        f"HTTP redirects are blocked by SSRF guard (status {status})"
                    ) from exc
                if status in (429, 500, 502, 503, 504) and attempts < self.max_retries:
                    attempts += 1
                    call_retries += 1
                    self._sleep(min(2.0 * attempts, 10.0))
                    continue
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:  # noqa: BLE001
                    pass
                raise RuntimeError(f"HTTP {status}: {detail or exc.reason}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempts < self.max_retries:
                    attempts += 1
                    call_retries += 1
                    self._sleep(min(2.0 * attempts, 10.0))
                    continue
                raise

    def answer(self, question_id: str, question: str, arm: Arm) -> Prediction:
        from ..generate import build_prompt, clean_sql

        with self._lock:
            if self.budget_usd is not None and self.usage["cost_usd"] >= self.budget_usd:
                return Prediction(
                    question_id=question_id,
                    arm_id=arm.arm_id,
                    pred_sql=None,
                    error_class="budget_exceeded",
                    note=(
                        f"stopped: cumulative runner spend ${self.usage['cost_usd']:.4f} "
                        f"reached budget ${self.budget_usd:.4f}"
                    ),
                )

        schema_text, context_text = render_arm_schema_and_context(arm, self.schema)
        prompt = build_prompt(question, schema_text, context_text, dialect=self.dialect)
        url, headers, payload = self._build_request(prompt)

        try:
            body, call_retries = self._post_json(url, headers, payload)
            raw_text, prompt_tokens, completion_tokens = self._extract_reply(body)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.usage["calls"] += 1
                self.usage["failures"] += 1
            return Prediction(
                question_id=question_id,
                arm_id=arm.arm_id,
                pred_sql=None,
                error_class="runner_error",
                note=str(exc)[:400],
            )

        call_cost = _tokens_cost_usd(self.model, prompt_tokens, completion_tokens)
        if call_cost is None and self.usd_per_call is not None:
            call_cost = self.usd_per_call

        with self._lock:
            self.usage["calls"] += 1
            self.usage["prompt_tokens"] += prompt_tokens
            self.usage["completion_tokens"] += completion_tokens
            self.usage["retries"] += call_retries
            self.retries += call_retries
            if call_cost is not None:
                self.usage["cost_usd"] += call_cost

        if _looks_like_refusal(raw_text):
            with self._lock:
                self.usage["refusals"] += 1
            return Prediction(
                question_id=question_id,
                arm_id=arm.arm_id,
                pred_sql=None,
                retries=call_retries,
                error_class=REFUSED,
                turns=1,
                cost_usd=call_cost,
                note=(raw_text or "").strip()[:300] or "model declined to generate SQL",
            )

        sql = clean_sql(raw_text)
        if not sql:
            with self._lock:
                self.usage["refusals"] += 1
            return Prediction(
                question_id=question_id,
                arm_id=arm.arm_id,
                pred_sql=None,
                retries=call_retries,
                error_class=REFUSED,
                turns=1,
                cost_usd=call_cost,
                note="model returned empty SQL",
            )

        return Prediction(
            question_id=question_id,
            arm_id=arm.arm_id,
            pred_sql=sql,
            retries=call_retries,
            turns=1,
            cost_usd=call_cost,
        )


class OpenAICompatRunner(_HttpJsonRunnerBase):
    """Stdlib OpenAI Chat Completions runner (also supports Ollama, vLLM, OpenRouter, LiteLLM)."""

    def __init__(
        self,
        model: str = "gpt-4o-mini",
        *,
        api_key: str | None = None,
        key_file: str | pathlib.Path | None = None,
        base_url: str | None = None,
        dialect: str = "SQLite",
        schema: str = "",
        timeout: float = 120.0,
        max_retries: int = 2,
        budget_usd: float | None = None,
        usd_per_call: float | None = None,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        urlopen_fn: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        allow_private_endpoint: bool = False,
    ):
        resolved_base = base_url or os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_BASE_URL
        is_custom_base = resolved_base.rstrip("/") != DEFAULT_OPENAI_BASE_URL
        resolved_key = _resolve_api_key(
            api_key,
            env_var="OPENAI_API_KEY",
            key_file=key_file,
            allow_empty=is_custom_base,
        )
        super().__init__(
            model=model,
            base_url=resolved_base,
            api_key=resolved_key,
            dialect=dialect,
            schema=schema,
            timeout=timeout,
            max_retries=max_retries,
            budget_usd=budget_usd,
            usd_per_call=usd_per_call,
            temperature=temperature,
            max_tokens=max_tokens,
            urlopen_fn=urlopen_fn,
            sleep_fn=sleep_fn,
            provider_name="openai",
            allow_private_endpoint=allow_private_endpoint,
        )

    def _build_request(self, prompt: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = f"{self.base_url}/chat/completions"
        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        return url, headers, payload

    def _extract_reply(self, body: dict[str, Any]) -> tuple[str, int, int]:
        choices = body.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "")
        usage = body.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        return content, prompt_tokens, completion_tokens


class AnthropicRunner(_HttpJsonRunnerBase):
    """Stdlib Anthropic Messages API runner (`--runner anthropic:<model>`)."""

    def __init__(
        self,
        model: str = "claude-sonnet-4-20250514",
        *,
        api_key: str | None = None,
        key_file: str | pathlib.Path | None = None,
        base_url: str | None = None,
        dialect: str = "SQLite",
        schema: str = "",
        timeout: float = 120.0,
        max_retries: int = 2,
        budget_usd: float | None = None,
        usd_per_call: float | None = None,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        urlopen_fn: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        allow_private_endpoint: bool = False,
    ):
        resolved_base = base_url or os.environ.get("ANTHROPIC_BASE_URL") or DEFAULT_ANTHROPIC_BASE_URL
        resolved_key = _resolve_api_key(
            api_key,
            env_var="ANTHROPIC_API_KEY",
            key_file=key_file,
            allow_empty=False,
        )
        super().__init__(
            model=model,
            base_url=resolved_base,
            api_key=resolved_key,
            dialect=dialect,
            schema=schema,
            timeout=timeout,
            max_retries=max_retries,
            budget_usd=budget_usd,
            usd_per_call=usd_per_call,
            temperature=temperature,
            max_tokens=max_tokens,
            urlopen_fn=urlopen_fn,
            sleep_fn=sleep_fn,
            provider_name="anthropic",
            allow_private_endpoint=allow_private_endpoint,
        )

    def _build_request(self, prompt: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = f"{self.base_url}/messages"
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
        }
        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        return url, headers, payload

    def _extract_reply(self, body: dict[str, Any]) -> tuple[str, int, int]:
        blocks = body.get("content") or []
        parts: list[str] = []
        for blk in blocks:
            if isinstance(blk, dict) and blk.get("type") == "text":
                parts.append(str(blk.get("text") or ""))
        usage = body.get("usage") or {}
        prompt_tokens = int(usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("output_tokens") or 0)
        return "\n".join(parts), prompt_tokens, completion_tokens
