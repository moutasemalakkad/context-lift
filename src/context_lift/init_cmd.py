# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Smart zero-friction `contextlift init` bootstrapper.

Detects local DuckDB/SQLite databases, dbt projects (`dbt_project.yml`), or
existing `spec/` / `context/` directories, generates a clean starter
`contextlift.yaml` (with a declarative merge policy block), bootstraps starter
candidates from dbt SQL/tests or a local `--sql-dir`, and prints the exact
3-step loop (`lint` -> `review --html` -> `round`).
"""
from __future__ import annotations

import csv
import io
import json
import pathlib
import re
import shlex
from dataclasses import dataclass

from .csv_safe import csv_safe_row
from .io_atomic import atomic_write_text
from .review import COLUMN_ORDER


@dataclass(frozen=True)
class InitResult:
    project_dir: str
    config_path: str
    detected_db: str | None
    detected_dbt: bool
    spec_dir: str
    candidates_path: str | None
    candidates_count: int
    next_commands: tuple[str, ...]
    schemas_written: int = 0


def _detect_local_db(root: pathlib.Path) -> str | None:
    for pattern, prefix in (
        ("*.duckdb", "duckdb://"),
        ("*.ddb", "duckdb://"),
        ("*.sqlite", "sqlite:///"),
        ("*.sqlite3", "sqlite:///"),
        ("*.db", "sqlite:///"),
    ):
        matches = sorted(p for p in root.glob(pattern) if p.is_file())
        if matches:
            return f"{prefix}{matches[0].name}"
    return None


def _detect_spec_dir(root: pathlib.Path) -> str:
    for candidate in ("spec", "context", "semantic"):
        if (root / candidate).is_dir():
            return candidate
    return "spec"


def _collect_sql_dir_candidates(sql_dir: pathlib.Path) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for idx, spath in enumerate(sorted(sql_dir.rglob("*.sql")), start=1):
        raw = spath.read_text(encoding="utf-8").strip()
        if not raw:
            continue
        title = spath.stem.replace("_", " ").replace("-", " ").strip().capitalize()
        found.append((f"sql{idx:03d}", f"What does {title} return?", raw))
    return found


def _introspect_local_schemas(
    root: pathlib.Path,
    db_spec: str | None,
    schema_dir: pathlib.Path,
) -> int:
    """Best-effort read-only schema introspection for local SQLite or DuckDB files.

    Writes starter `spec/schema/<table>.json` files only when `schema/` has no
    schema files yet. Fails quietly when the DB is remote, unreachable, or its
    optional driver extra is not installed.
    """
    if not db_spec:
        return 0
    existing = [
        p for p in schema_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".json", ".yaml", ".yml")
    ] if schema_dir.is_dir() else []
    if existing:
        return 0

    from .backends_db import describe_tables, make_executor, parse_db_spec

    parsed = parse_db_spec(db_spec)
    if parsed.kind not in ("sqlite", "duckdb"):
        return 0

    if parsed.kind == "duckdb":
        raw = parsed.spec[len("duckdb://"):] if parsed.spec.startswith("duckdb://") else parsed.spec
        while raw.startswith("//"):
            raw = raw[1:]
    else:
        raw = parsed.spec

    if not raw or raw == ":memory:":
        return 0

    candidate = pathlib.Path(raw)
    if not candidate.is_absolute():
        if (root / candidate).is_file():
            candidate = (root / candidate).resolve()
        elif candidate.is_file():
            candidate = candidate.resolve()
        else:
            return 0
    elif not candidate.is_file():
        return 0

    resolved_uri = f"duckdb://{candidate}" if parsed.kind == "duckdb" else str(candidate)
    executor = None
    try:
        executor = make_executor(resolved_uri, timeout_seconds=10.0)
        tables = describe_tables(executor)
    except Exception:  # noqa: BLE001 - best-effort bootstrap
        return 0
    finally:
        if executor is not None and hasattr(executor, "close"):
            try:
                executor.close()
            except Exception:  # noqa: BLE001
                pass

    written = 0
    bare_counts: dict[str, int] = {}
    for tbl in tables:
        bare_counts[tbl.name] = bare_counts.get(tbl.name, 0) + 1

    for tbl in tables:
        if tbl.name.startswith("sqlite_"):
            continue
        if (
            parsed.kind == "duckdb"
            and tbl.dataset
            and tbl.dataset.lower() != "main"
        ) or (tbl.dataset and bare_counts.get(tbl.name, 0) > 1):
            stem = f"{tbl.dataset}.{tbl.name}"
        else:
            stem = tbl.name
        if not stem or "/" in stem or "\\" in stem or ".." in stem or re.search(r"\s", stem):
            continue
        cols = {
            c.name: {
                "description": c.description or "",
                **({"data_type": c.data_type} if c.data_type else {}),
            }
            for c in tbl.columns
        }
        payload = {
            "description": tbl.description or "",
            "columns": cols,
        }
        atomic_write_text(schema_dir / f"{stem}.json", json.dumps(payload, indent=2) + "\n")
        written += 1
    return written


def run_init(
    directory: str | pathlib.Path = ".",
    *,
    db: str | None = None,
    dbt: str | pathlib.Path | None = None,
    sql_dir: str | pathlib.Path | None = None,
    force: bool = False,
) -> InitResult:
    """Bootstrap a contextlift project in `directory`."""
    root = pathlib.Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)

    detected_db = db or _detect_local_db(root)
    dbt_target: pathlib.Path | None = None
    dbt_cli_arg = "."
    if dbt is not None:
        cand = pathlib.Path(dbt)
        if not cand.is_absolute() and not cand.exists() and (root / cand).exists():
            cand = root / cand
        if not cand.exists():
            raise SystemExit(f"--dbt path does not exist: {dbt}")
        detected_dbt = True
        dbt_target = cand
        dbt_cli_arg = str(dbt)
    else:
        detected_dbt = (root / "dbt_project.yml").is_file()
        dbt_target = root if detected_dbt else None

    spec_rel = _detect_spec_dir(root)
    spec_dir = root / spec_rel
    (spec_dir / "rules").mkdir(parents=True, exist_ok=True)
    (spec_dir / "schema").mkdir(parents=True, exist_ok=True)

    schemas_written = _introspect_local_schemas(root, detected_db, spec_dir / "schema")

    starter_rule = spec_dir / "rules" / "00-definitions.md"
    if not starter_rule.exists():
        atomic_write_text(
            starter_rule,
            "# Core business definitions\n\n"
            '# Add one bullet per business rule, naming the physical table and filter:\n'
            '# - "Net revenue" -> On `orders` (`status NOT IN (\'CANCELLED\', \'RETURNED\')`): `SUM(amount)`.\n',
        )

    # Bootstrap candidates from dbt project and/or --sql-dir
    candidates: list[tuple[str, str, str]] = []
    if detected_dbt and dbt_target is not None:
        try:
            from .semantic import read_dbt

            dbt_model = read_dbt(dbt_target)
            for idx, (q, sql) in enumerate(dbt_model.verified_queries, start=1):
                candidates.append((f"dbt{idx:03d}", q, sql))
            for idx, (q, _metric) in enumerate(dbt_model.to_candidates()[:10], start=1):
                candidates.append((f"dbtc{idx:03d}", q, ""))
        except Exception:  # noqa: BLE001 - best-effort bootstrap
            pass

    if sql_dir is not None:
        sdir = pathlib.Path(sql_dir)
        if not sdir.is_dir():
            raise SystemExit(f"--sql-dir is not a directory: {sdir}")
        candidates.extend(_collect_sql_dir_candidates(sdir))

    candidates_path: str | None = None
    review_sheet = root / "review" / "review.csv"
    if candidates:
        cand_csv = root / "candidates.csv"
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=list(COLUMN_ORDER))
        w.writeheader()
        for qid, q, sql in candidates:
            row = {c: "" for c in COLUMN_ORDER}
            row["id"] = qid
            row["question"] = q
            row["gold_sql"] = sql
            row["source"] = "init_bootstrap"
            w.writerow(csv_safe_row(row, skip_columns=("gold_sql",)))
        atomic_write_text(cand_csv, buf.getvalue())
        atomic_write_text(review_sheet, buf.getvalue())
        candidates_path = str(cand_csv)

    from .workspace import redact_uri_secrets

    safe_db = redact_uri_secrets(detected_db) if detected_db else None
    db_credentials_redacted = bool(detected_db and safe_db != detected_db)

    def _yaml_scalar(value: str) -> str:
        # Quote values containing whitespace or YAML-significant tokens while
        # keeping ordinary URIs (`sqlite:///...`, `duckdb://...`) unquoted.
        if (
            not value
            or re.search(r"[\s{}\[\],\"'`\\]|:\s|:$|(?:^|\s)#", value)
            or value[0] in "&*?|>!%@-+"
        ):
            return json.dumps(value)
        return value

    cfg_path = root / "contextlift.yaml"
    if not cfg_path.exists() or force:
        if safe_db:
            db_val = _yaml_scalar(safe_db)
            db_line = f"db: {db_val}\n"
            if db_credentials_redacted:
                db_line = (
                    "# Credentials were stripped from --db; supply password/token via environment "
                    "variables (e.g. PGPASSWORD, SNOWFLAKE_PASSWORD, DATABRICKS_TOKEN).\n"
                    f"db: {db_val}\n"
                )
        else:
            db_line = "# db: duckdb://warehouse.duckdb\n"
        spec_val = _yaml_scalar(f"{spec_rel}/")
        cfg_text = (
            "# contextlift project configuration (CLI flags always override)\n"
            f"{db_line}"
            f"spec: {spec_val}\n"
            "golds: golds.csv\n"
            "workspace: .contextlift\n"
            "timeout: 60\n"
            "reps: 3\n"
            "policy:\n"
            "  min_lift: 0.0\n"
            "  max_regressions: 0\n"
            "  require_holdout: true\n"
            "  require_lint_clean: true\n"
            "  require_leak_clean: true\n"
            "  allowed_verdicts:\n"
            "    - REAL GAIN\n"
        )
        atomic_write_text(cfg_path, cfg_text)

    q_spec = shlex.quote(f"{spec_rel}/")
    q_dbt = shlex.quote(dbt_cli_arg) if detected_dbt else ""
    q_db = shlex.quote(safe_db) if safe_db else ""
    lint_cmd = (
        f"contextlift lint --spec {q_spec}"
        + (f" --dbt {q_dbt}" if detected_dbt else "")
        + (f" --db {q_db}" if safe_db else "")
    )
    review_cmd = (
        "contextlift review --sheet review/review.csv --html"
        + (f" --db {q_db}" if safe_db else "")
        if candidates
        else "contextlift review --candidates candidates.csv --out review/ && contextlift review --sheet review/review.csv --html"
    )
    round_cmd = (
        f"contextlift --workspace .contextlift round --spec {q_spec} --golds golds.csv"
        + (f" --db {q_db}" if safe_db else "")
    )

    return InitResult(
        project_dir=str(root),
        config_path=str(cfg_path),
        detected_db=safe_db,
        detected_dbt=detected_dbt,
        spec_dir=str(spec_dir),
        candidates_path=candidates_path,
        candidates_count=len(candidates),
        next_commands=(lint_cmd, review_cmd, round_cmd),
        schemas_written=schemas_written,
    )
