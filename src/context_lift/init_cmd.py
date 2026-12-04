# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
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
import pathlib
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


def run_init(
    directory: str | pathlib.Path = ".",
    *,
    db: str | None = None,
    sql_dir: str | pathlib.Path | None = None,
    force: bool = False,
) -> InitResult:
    """Bootstrap a contextlift project in `directory`."""
    root = pathlib.Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)

    detected_db = db or _detect_local_db(root)
    detected_dbt = (root / "dbt_project.yml").is_file()
    spec_rel = _detect_spec_dir(root)
    spec_dir = root / spec_rel
    (spec_dir / "rules").mkdir(parents=True, exist_ok=True)
    (spec_dir / "schema").mkdir(parents=True, exist_ok=True)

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
    if detected_dbt:
        try:
            from .semantic import read_dbt

            dbt_model = read_dbt(root)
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

    cfg_path = root / "contextlift.yaml"
    if not cfg_path.exists() or force:
        db_line = f"db: {detected_db}\n" if detected_db else "# db: duckdb://warehouse.duckdb\n"
        cfg_text = (
            "# contextlift project configuration (CLI flags always override)\n"
            f"{db_line}"
            f"spec: {spec_rel}/\n"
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
        )
        atomic_write_text(cfg_path, cfg_text)

    lint_cmd = (
        f"contextlift lint --spec {spec_rel}/"
        + (" --dbt ." if detected_dbt else "")
        + (f" --db {detected_db}" if detected_db else "")
    )
    review_cmd = (
        f"contextlift review --sheet review/review.csv --html"
        + (f" --db {detected_db}" if detected_db else "")
        if candidates
        else "contextlift review --candidates candidates.csv --out review/ && contextlift review --sheet review/review.csv --html"
    )
    round_cmd = (
        f"contextlift --workspace .contextlift round --spec {spec_rel}/ --golds golds.csv"
        + (f" --db {detected_db}" if detected_db else "")
    )

    return InitResult(
        project_dir=str(root),
        config_path=str(cfg_path),
        detected_db=detected_db,
        detected_dbt=detected_dbt,
        spec_dir=str(spec_dir),
        candidates_path=candidates_path,
        candidates_count=len(candidates),
        next_commands=(lint_cmd, review_cmd, round_cmd),
    )
