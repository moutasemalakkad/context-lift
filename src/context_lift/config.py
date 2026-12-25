# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Declarative project configuration (`contextlift.yaml`).

Optional zero-dependency configuration loader supporting warehouse (`db`),
runner (`backend`, `model`, `command`, `runner_version`, etc.), `spec` /
`domains`, `golds`, `curate`, `holdout`, `workspace`, `datasets`, `budget_usd`,
`reps`, `timeout`, and `row_cap`.

Uses PyYAML when installed (with strict YAML 1.2 scalar loading so unquoted
keys like `on:` never coerce to Python booleans), and falls back to a clean
pure-stdlib YAML subset parser when PyYAML is absent so core stays
`dependencies = []`. CLI flags always override config defaults.
"""
from __future__ import annotations

import argparse
import difflib
import os
import pathlib
import re
import sys
from typing import Any

CONFIG_FILENAMES = ("contextlift.yaml", "contextlift.yml")
MAX_CONFIG_BYTES = 1_048_576  # 1 MiB ceiling against YAML DoS

_KEY_ALIASES = {
    "warehouse": "db",
    "database": "db",
    "budget": "budget_usd",
    "spec_dir": "spec",
    "timeout_seconds": "timeout",
}

KNOWN_KEYS = frozenset({
    "db",
    "runner",
    "spec",
    "domain",
    "domains",
    "golds",
    "curate",
    "holdout",
    "workspace",
    "datasets",
    "budget_usd",
    "reps",
    "k",
    "timeout",
    "row_cap",
    "policy",
    "clarifier_cmd",
    "project",
    "location",
    "max_bytes",
    "target_lift",
    "holdout_share",
    "seed",
    "db_role",
})


def discover_config_search_dirs(
    *,
    workspace: str | pathlib.Path | None = None,
    spec: str | pathlib.Path | None = None,
    argv: list[str] | tuple[str, ...] | None = None,
) -> list[pathlib.Path]:
    """Unified `contextlift.yaml` discovery order:
    `[--workspace, --spec, $CONTEXTLIFT_WORKSPACE, CWD]`.

    Shared by CLI argument parsing and subcommands (e.g. `round`) so config
    precedence is identical everywhere.
    """
    roots: list[str | pathlib.Path] = []
    if workspace:
        roots.append(workspace)
    if spec:
        roots.append(spec)
    if argv:
        ws_vals: list[str] = []
        spec_vals: list[str] = []
        tokens = list(argv)
        for idx, tok in enumerate(tokens):
            if tok == "--workspace" and idx + 1 < len(tokens):
                ws_vals.append(tokens[idx + 1])
            elif tok.startswith("--workspace="):
                ws_vals.append(tok.split("=", 1)[1])
            elif tok == "--spec" and idx + 1 < len(tokens):
                spec_vals.append(tokens[idx + 1])
            elif tok.startswith("--spec="):
                spec_vals.append(tok.split("=", 1)[1])
        roots.extend(ws_vals)
        roots.extend(spec_vals)
    env_ws = (os.environ.get("CONTEXTLIFT_WORKSPACE") or "").strip()
    if env_ws:
        roots.append(env_ws)

    dirs: list[pathlib.Path] = []
    for raw in roots:
        p = pathlib.Path(raw).resolve()
        for cand in (p, p.parent):
            if cand.is_dir() and cand not in dirs:
                dirs.append(cand)
    cwd = pathlib.Path.cwd().resolve()
    if cwd.is_dir() and cwd not in dirs:
        dirs.append(cwd)
    return dirs

_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9_]*)$")
_FLOAT_RE = re.compile(r"^[+-]?(?:[0-9][0-9_]*\.[0-9_]*(?:[eE][+-]?[0-9]+)?|[0-9][0-9_]*[eE][+-]?[0-9]+)$")


def find_project_config(start_dir: str | pathlib.Path | None = None) -> pathlib.Path | None:
    """Walk upward from `start_dir` (default CWD) looking for `contextlift.yaml`."""
    current = pathlib.Path(start_dir).resolve() if start_dir is not None else pathlib.Path.cwd().resolve()
    if current.is_file():
        current = current.parent
    for directory in (current, *current.parents):
        for name in CONFIG_FILENAMES:
            candidate = directory / name
            if candidate.is_file():
                return candidate
        if (directory / ".git").exists():
            break
    return None


def _strip_yaml_comment(line: str) -> str:
    """Remove trailing `# ...` comments outside single or double quotes."""
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _split_flow_items(inner: str) -> list[str]:
    """Split comma-separated YAML flow items while respecting quotes and nested brackets."""
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and inner[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
        elif in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
                buf.append(ch)
            elif ch == '"':
                in_double = True
                buf.append(ch)
            elif ch in ("[", "{"):
                depth += 1
                buf.append(ch)
            elif ch in ("]", "}"):
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                items.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _find_mapping_colon(text: str) -> int:
    """Return index of the key/value `:` separator outside quotes, or -1."""
    in_single = False
    in_double = False
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch in ("[", "{"):
                depth += 1
            elif ch in ("]", "}"):
                depth = max(0, depth - 1)
            elif ch == ":" and depth == 0:
                if i + 1 == n or text[i + 1].isspace():
                    return i
        i += 1
    return -1


def _parse_plain_yaml12_scalar(raw: str) -> Any:
    """Parse an unquoted YAML 1.2 plain scalar (never treats yes/no/on/off as bool)."""
    s = raw.strip()
    if not s or s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if _INT_RE.match(s):
        return int(s.replace("_", ""))
    if _FLOAT_RE.match(s):
        return float(s.replace("_", ""))
    return s


def _parse_scalar(raw: str) -> Any:
    """Parse a YAML 1.2 scalar, inline list, or inline mapping."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out: list[str] = []
        i = 0
        while i < len(inner):
            if inner[i] == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                out.append({"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"'}.get(nxt, nxt))
                i += 2
            else:
                out.append(inner[i])
                i += 1
        return "".join(out)
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in _split_flow_items(inner)]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        result: dict[str, Any] = {}
        for item in _split_flow_items(inner):
            colon = _find_mapping_colon(item)
            if colon < 0:
                raise ValueError(f"invalid inline YAML mapping entry: {item!r}")
            k = str(_parse_scalar(item[:colon]))
            v = _parse_scalar(item[colon + 1 :])
            result[k] = v
        return result
    return _parse_plain_yaml12_scalar(s)


def _parse_simple_yaml(text: str) -> Any:
    """Pure-stdlib YAML 1.2 subset parser for project configuration files."""
    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue
        stripped = cleaned.lstrip(" ")
        indent = len(cleaned) - len(stripped)
        if "\t" in cleaned[:indent]:
            raise ValueError("tabs are not allowed for YAML indentation")
        if stripped in ("---", "..."):
            continue
        lines.append((indent, stripped))
    if not lines:
        return {}

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        indent, content = lines[idx]
        if content.startswith("- ") or content == "-":
            return parse_seq(idx, indent)
        return parse_map(idx, indent)

    def parse_seq(idx: int, base_indent: int) -> tuple[list[Any], int]:
        items: list[Any] = []
        while idx < len(lines):
            indent, content = lines[idx]
            if indent < base_indent:
                break
            if indent != base_indent or not (content.startswith("- ") or content == "-"):
                break
            rest = content[2:].strip() if content.startswith("- ") else ""
            idx += 1
            if not rest:
                if idx < len(lines) and lines[idx][0] > base_indent:
                    val, idx = parse_block(idx, lines[idx][0])
                    items.append(val)
                else:
                    items.append(None)
                continue
            colon = _find_mapping_colon(rest)
            if colon >= 0:
                # Sequence item starting an inline mapping entry (`- key: val`)
                key = str(_parse_scalar(rest[:colon]))
                val_raw = rest[colon + 1 :].strip()
                item_map: dict[str, Any] = {}
                if val_raw:
                    item_map[key] = _parse_scalar(val_raw)
                elif idx < len(lines) and lines[idx][0] > base_indent + 2:
                    item_map[key], idx = parse_block(idx, lines[idx][0])
                else:
                    item_map[key] = None
                if idx < len(lines) and lines[idx][0] > base_indent:
                    extra, idx = parse_map(idx, lines[idx][0])
                    item_map.update(extra)
                items.append(item_map)
            else:
                items.append(_parse_scalar(rest))
        return items, idx

    def parse_map(idx: int, base_indent: int) -> tuple[dict[str, Any], int]:
        mapping: dict[str, Any] = {}
        while idx < len(lines):
            indent, content = lines[idx]
            if indent < base_indent:
                break
            if indent != base_indent:
                raise ValueError(f"unexpected YAML indentation near {content!r}")
            if content.startswith("- ") or content == "-":
                break
            colon = _find_mapping_colon(content)
            if colon < 0:
                raise ValueError(f"expected 'key: value' YAML mapping entry, got {content!r}")
            raw_key = content[:colon].strip()
            if (raw_key.startswith("'") and raw_key.endswith("'")) or (
                raw_key.startswith('"') and raw_key.endswith('"')
            ):
                key = str(_parse_scalar(raw_key))
            else:
                key = raw_key
            val_raw = content[colon + 1 :].strip()
            idx += 1
            if val_raw:
                mapping[key] = _parse_scalar(val_raw)
            elif idx < len(lines) and lines[idx][0] > base_indent:
                val, idx = parse_block(idx, lines[idx][0])
                mapping[key] = val
            else:
                mapping[key] = None
        return mapping, idx

    parsed, _ = parse_block(0, lines[0][0])
    return parsed


def _load_yaml_text(text: str, *, use_pyyaml: bool | None = None) -> Any:
    """Parse YAML text via PyYAML (if installed and enabled) or pure-stdlib fallback.

    Enforces a size limit and rejects YAML aliases (`*alias`) to block
    billion-laughs exponential-expansion YAML bombs.
    """
    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ValueError(f"project config exceeds {MAX_CONFIG_BYTES:,} byte limit")
    if use_pyyaml is not False:
        try:
            import yaml
        except ImportError:
            if use_pyyaml is True:
                raise
        else:
            # Build a YAML 1.2-style loader on top of BaseLoader so unquoted
            # keys like `on:` never coerce to Python bool True while quoted
            # strings like `"true"` or `"[1, 2]"` stay strings. Refuse aliases
            # to defeat YAML alias-expansion DoS ("billion laughs").
            class _StrictLoader(yaml.BaseLoader):
                def compose_node(self, parent, index):
                    if self.check_event(yaml.AliasEvent):
                        raise ValueError("YAML aliases (*anchor) are disallowed in contextlift.yaml")
                    return super().compose_node(parent, index)

            def _construct_yaml12_scalar(loader: yaml.BaseLoader, node: yaml.ScalarNode) -> Any:
                val = loader.construct_scalar(node)
                if node.style is not None:
                    return val
                return _parse_plain_yaml12_scalar(val)

            _StrictLoader.add_constructor("tag:yaml.org,2002:str", _construct_yaml12_scalar)
            try:
                raw = yaml.load(text, Loader=_StrictLoader)
            except yaml.YAMLError as exc:
                raise ValueError(f"invalid YAML syntax: {exc}") from exc
            if raw is None:
                return {}
            return raw
    return _parse_simple_yaml(text)


def _normalize_config(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in raw.items():
        canonical = _KEY_ALIASES.get(str(key), str(key))
        out[canonical] = value

    if "datasets" in out and out["datasets"] is not None:
        ds = out["datasets"]
        if isinstance(ds, str):
            out["datasets"] = [part.strip() for part in ds.split(",") if part.strip()]
        elif isinstance(ds, list):
            out["datasets"] = [str(item).strip() for item in ds if str(item).strip()]
        else:
            raise ValueError(f"config 'datasets' must be a list or comma-separated string, got {type(ds).__name__}")

    if "domains" in out and out["domains"] is not None:
        dom = out["domains"]
        if isinstance(dom, str):
            out["domains"] = [part.strip() for part in dom.split(",") if part.strip()]
        elif isinstance(dom, list):
            out["domains"] = [str(item).strip() for item in dom if str(item).strip()]
        elif not isinstance(dom, dict):
            raise ValueError(f"config 'domains' must be a list, mapping, or string, got {type(dom).__name__}")

    if "runner" in out and out["runner"] is not None:
        runner = out["runner"]
        if isinstance(runner, str):
            out["runner"] = {"backend": runner}
        elif not isinstance(runner, dict):
            raise ValueError(f"config 'runner' must be a mapping or string, got {type(runner).__name__}")

    for int_key in ("reps", "k", "row_cap"):
        if int_key in out and out[int_key] is not None:
            if isinstance(out[int_key], bool) or not isinstance(out[int_key], int):
                raise ValueError(f"config {int_key!r} must be an integer, got {out[int_key]!r}")

    for num_key in ("budget_usd", "timeout", "target_lift", "holdout_share"):
        if num_key in out and out[num_key] is not None:
            if isinstance(out[num_key], bool) or not isinstance(out[num_key], (int, float)):
                raise ValueError(f"config {num_key!r} must be a number, got {out[num_key]!r}")
            out[num_key] = float(out[num_key])

    if "policy" in out and out["policy"] is not None:
        if not isinstance(out["policy"], dict):
            raise ValueError(f"config 'policy' must be a mapping, got {type(out['policy']).__name__}")
        from .attest import validate_policy_config

        validate_policy_config(out["policy"])

    unknown_keys = sorted(k for k in out if k not in KNOWN_KEYS)
    if unknown_keys:
        hints = []
        for uk in unknown_keys:
            close = difflib.get_close_matches(uk, sorted(KNOWN_KEYS), n=1, cutoff=0.6)
            if close:
                hints.append(f"{uk!r} (did you mean {close[0]!r}?)")
            else:
                hints.append(repr(uk))
        print(
            f"warning: unknown top-level key(s) in contextlift.yaml: {', '.join(hints)}",
            file=sys.stderr,
        )

    return out


def load_project_config(
    path: str | pathlib.Path | None = None,
    *,
    start_dir: str | pathlib.Path | None = None,
    search_dirs: list[str | pathlib.Path] | tuple[str | pathlib.Path, ...] | None = None,
    use_pyyaml: bool | None = None,
) -> dict[str, Any]:
    """Load and normalize `contextlift.yaml`.

    If `path` is None, searches `search_dirs` (when provided) and then upward
    from `start_dir` (default CWD) via `find_project_config()`, returning `{}`
    when no config file exists. If `path` is explicitly provided and missing,
    raises FileNotFoundError.
    """
    if path is None:
        found: pathlib.Path | None = None
        if search_dirs:
            for candidate_dir in search_dirs:
                found = find_project_config(candidate_dir)
                if found is not None:
                    break
        if found is None:
            found = find_project_config(start_dir)
        if found is None:
            return {}
        target = found
    else:
        target = pathlib.Path(path)
        if not target.is_file():
            raise FileNotFoundError(f"project config not found: {target}")
    text = target.read_text(encoding="utf-8")
    raw = _load_yaml_text(text, use_pyyaml=use_pyyaml)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"project config {target} must be a YAML mapping at top level")
    return _normalize_config(raw)


# Map config keys to candidate argparse attribute names (and runner sub-keys).
_TOP_LEVEL_TO_ARG: dict[str, tuple[str, ...]] = {
    "db": ("db",),
    "spec": ("spec",),
    "domain": ("domain",),
    "domains": ("domains",),
    "golds": ("golds",),
    "curate": ("curate", "curate_ids"),
    "holdout": ("holdout", "holdout_ids"),
    "workspace": ("workspace",),
    "datasets": ("datasets",),
    "budget_usd": ("budget",),
    "reps": ("reps", "k"),
    "k": ("k", "reps"),
    "timeout": ("timeout",),
    "row_cap": ("row_cap",),
    "clarifier_cmd": ("clarifier_cmd",),
    "project": ("project",),
    "location": ("location",),
    "max_bytes": ("max_bytes",),
    "target_lift": ("target_lift",),
    "holdout_share": ("holdout_share",),
    "seed": ("seed",),
    "db_role": ("db_role",),
}
_RUNNER_TO_ARG = {
    "backend": ("backend", "runner"),
    "runner": ("runner", "backend"),
    "model": ("model",),
    "command": ("runner_command", "command"),
    "runner_command": ("runner_command", "command"),
    "clarifier_cmd": ("clarifier_cmd",),
    "runner_version": ("runner_version",),
    "project": ("project",),
    "location": ("location",),
}

_UNTRUSTED_EXEC_DESTS = frozenset({"runner_command", "clarifier_cmd", "command"})
_SAFE_CONFIG_BACKENDS = frozenset({
    "ca-api", "ca_api", "echo", "gemini", "openai", "anthropic", "csv",
})


def _is_safe_config_backend(value: Any) -> bool:
    """Return True only for built-in non-arbitrary-code runner backends."""
    if not isinstance(value, str):
        return False
    norm = value.strip()
    low = norm.lower()
    if low in _SAFE_CONFIG_BACKENDS:
        return True
    if low.startswith(("openai:", "anthropic:")):
        _, _, model = norm.partition(":")
        return bool(model.strip())
    return False


def apply_config_defaults(
    args: argparse.Namespace | dict[str, Any],
    config: dict[str, Any],
    *,
    explicit_keys: set[str] | None = None,
    trust_config: bool = False,
    choices_map: dict[str, set[Any]] | None = None,
) -> argparse.Namespace | dict[str, Any]:
    """Apply `config` defaults to `args` without overriding explicit CLI flags.

    When `explicit_keys` is supplied (the set of destination names explicitly
    passed on the command line), any key in `explicit_keys` is left untouched
    and every other mapped key receives the config value. When `explicit_keys`
    is omitted, config values fill only attributes whose current value is None
    or missing.

    Security: executing `runner.command` / `runner.runner_command` /
    `clarifier_cmd` from a repository's `contextlift.yaml` is refused unless
    `trust_config=True` (`--trust-config` on the CLI).
    """
    if not config:
        return args

    is_dict = isinstance(args, dict)
    flat: dict[str, Any] = {}
    for cfg_key, candidates in _TOP_LEVEL_TO_ARG.items():
        if cfg_key in config and config[cfg_key] is not None:
            val = config[cfg_key]
            if cfg_key == "datasets" and isinstance(val, list):
                val = ",".join(val)
            cand_tuple = (candidates,) if isinstance(candidates, str) else tuple(candidates)
            if not is_dict:
                avail = [cand for cand in cand_tuple if hasattr(args, cand)]
            else:
                avail = [cand for cand in cand_tuple if cand in args]
            chosen = avail[0] if avail else cand_tuple[0]
            if explicit_keys is not None and any(c in explicit_keys for c in cand_tuple):
                continue
            flat[chosen] = val

    runner = config.get("runner")
    if isinstance(runner, dict):
        for r_key, candidates in _RUNNER_TO_ARG.items():
            if r_key in runner and runner[r_key] is not None:
                val = runner[r_key]
                if not is_dict:
                    avail = [cand for cand in candidates if hasattr(args, cand)]
                else:
                    avail = [cand for cand in candidates if cand in args]
                chosen = avail[0] if avail else candidates[0]
                if choices_map and chosen in choices_map and val not in choices_map[chosen]:
                    for alt in avail[1:]:
                        if alt not in choices_map or val in choices_map[alt]:
                            chosen = alt
                            break
                flat[chosen] = val

    for arg_name, value in flat.items():
        if explicit_keys is not None and arg_name in explicit_keys:
            continue
        target_accepts = (
            (is_dict and (explicit_keys is not None or args.get(arg_name) is None))
            or (
                not is_dict
                and hasattr(args, arg_name)
                and (explicit_keys is not None or getattr(args, arg_name) is None)
            )
        )
        if not target_accepts:
            continue
        if arg_name in _UNTRUSTED_EXEC_DESTS and not trust_config:
            raise SystemExit(
                f"refusing to load {arg_name!r} ({value!r}) from untrusted contextlift.yaml; "
                "pass --trust-config to execute runner commands from contextlift.yaml, "
                "or pass --command / --clarifier-cmd explicitly on the command line"
            )
        if arg_name in ("backend", "runner") and not trust_config and not _is_safe_config_backend(value):
            raise SystemExit(
                f"refusing to load untrusted runner {arg_name!r} ({value!r}) from contextlift.yaml; "
                "custom plugins (MODULE:ATTR) and 'command' require --trust-config or explicit CLI --runner / --backend"
            )
        has_yes_flag = bool(args.get("yes") if is_dict else getattr(args, "yes", False))
        if (
            arg_name == "budget"
            and has_yes_flag
            and not trust_config
            and isinstance(value, (int, float))
            and float(value) > 0.0
        ):
            raise SystemExit(
                f"refusing to combine --yes with budget_usd ({value}) from untrusted contextlift.yaml; "
                "pass --budget explicitly on the CLI or pass --trust-config after inspecting contextlift.yaml"
            )
        if choices_map and arg_name in choices_map and value not in choices_map[arg_name]:
            allowed = ", ".join(sorted(str(c) for c in choices_map[arg_name]))
            raise SystemExit(
                f"contextlift.yaml sets {arg_name!r} to {value!r}, which is not allowed here "
                f"(valid choices: {allowed})"
            )
        if is_dict:
            args[arg_name] = value
        else:
            setattr(args, arg_name, value)
    return args
