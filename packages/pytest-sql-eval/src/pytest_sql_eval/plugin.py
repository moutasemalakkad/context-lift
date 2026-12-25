# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""pytest11 plugin for execution-accurate SQL agent evaluation."""
from __future__ import annotations

from dataclasses import dataclass
import csv
import pathlib
from typing import Any

import pytest

from context_lift.backends_db import executor_dialect, make_executor
from context_lift.compare import DEFAULT_ABS_TOL, DEFAULT_REL_TOL, compare
from context_lift.csv_safe import strip_csv_guard_row
from context_lift.executor import DEFAULT_ROW_CAP, Executor, read_only_violation
from context_lift.gate import gate_one
from context_lift.harness import (
    GOLD_EMPTY,
    GOLD_ERROR,
    PRED_ERROR,
    PRED_ROW_CAP_EXCEEDED,
    ROW_CAP_HIT,
    VERDICT_MEANINGS,
)

from .executor import DBAPIExecutor
from .reporting import (
    PairedSummary,
    RecordedCase,
    build_paired_summary,
    format_paired_summary,
    load_baseline,
    save_baseline,
)

MATCH_VERDICTS = frozenset({"MATCH", "MATCH_EXTRA_COLUMNS"})
_RECORDER_KEY = pytest.StashKey["_SessionRecorder"]()


@dataclass(frozen=True)
class GoldCase:
    """One row loaded from a golds CSV via `@pytest.mark.sql_golds(...)`."""

    id: str
    question: str
    sql: str
    source: str = ""


@dataclass(frozen=True)
class SqlEvalResult:
    """Structured outcome of comparing one predicted SQL query against a gold SQL query."""

    verdict: str
    ok: bool | None
    detail: str
    gold_rows: int = 0
    pred_rows: int = 0
    gold_defects: tuple[str, ...] = ()
    gold_warnings: tuple[str, ...] = ()


class _SessionRecorder:
    def __init__(self) -> None:
        self.cases: list[RecordedCase] = []
        self.per_node_count: dict[str, int] = {}
        self.paired_summary: PairedSummary | None = None
        self.saved_baseline_path: str | None = None

    def record(
        self,
        nodeid: str,
        *,
        verdict: str,
        ok: bool | None,
        detail: str,
        gold_defects: tuple[str, ...],
    ) -> str:
        idx = self.per_node_count.get(nodeid, 0) + 1
        self.per_node_count[nodeid] = idx
        key = nodeid if idx == 1 else f"{nodeid}#{idx}"
        self.cases.append(
            RecordedCase(
                nodeid=key,
                verdict=verdict,
                ok=ok,
                detail=detail,
                gold_defects=gold_defects,
            )
        )
        return key


def _load_golds_csv(path: pathlib.Path) -> list[GoldCase]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        cols = set(reader.fieldnames or [])
        if "gold_sql" not in cols and "sql" not in cols:
            raise pytest.UsageError(
                f"sql_golds CSV {path} must contain a 'gold_sql' (or 'sql') column; got {sorted(cols)}"
            )
        cases: list[GoldCase] = []
        for idx, raw_row in enumerate(reader, start=1):
            row = strip_csv_guard_row(dict(raw_row))
            sql = (row.get("gold_sql") or row.get("sql") or "").strip()
            if not sql:
                continue
            gid = (row.get("id") or f"gold_{idx:03d}").strip()
            question = (row.get("question") or "").strip()
            source = (row.get("source") or "").strip()
            cases.append(GoldCase(id=gid, question=question, sql=sql, source=source))
    return cases


def _resolve_golds_path(raw_path: str | pathlib.Path, metafunc: pytest.Metafunc) -> pathlib.Path:
    cand = pathlib.Path(raw_path)
    if cand.is_absolute():
        return cand
    test_dir = pathlib.Path(str(metafunc.definition.path)).parent
    if (test_dir / cand).is_file():
        return test_dir / cand
    root_dir = pathlib.Path(str(metafunc.config.rootpath))
    if (root_dir / cand).is_file():
        return root_dir / cand
    return test_dir / cand


class SqlEval:
    """Per-test handle injected by the `sql_eval` pytest fixture."""

    def __init__(
        self,
        executor: Executor,
        *,
        nodeid: str,
        recorder: _SessionRecorder,
        audit_golds: bool = False,
    ) -> None:
        self.executor = executor
        self.dialect = executor_dialect(executor)
        self.nodeid = nodeid
        self._recorder = recorder
        self._audit_golds = audit_golds

    def match(
        self,
        pred_sql: str,
        *,
        gold_sql: str,
        question: str = "",
        extra_columns: str = "reject",
        column_order_matters: bool = False,
        rel_tol: float = DEFAULT_REL_TOL,
        abs_tol: float = DEFAULT_ABS_TOL,
        audit_gold: bool | None = None,
    ) -> SqlEvalResult:
        """Execute gold and predicted SQL read-only and compare result sets."""
        do_audit = self._audit_golds if audit_gold is None else audit_gold
        gold_defects: tuple[str, ...] = ()
        gold_warnings: tuple[str, ...] = ()
        gold_cache: dict[str, Any] = {}
        if do_audit:
            finding = gate_one(
                self.nodeid,
                gold_sql,
                self.executor,
                gold_cache=gold_cache,
                question=question,
            )
            gold_defects = finding.defects
            gold_warnings = finding.warnings

        # Fail closed on non-read-only SQL before touching the warehouse.
        gold_ro_err = read_only_violation(gold_sql or "", dialect=self.dialect)
        if gold_ro_err is not None:
            res = SqlEvalResult(
                verdict=GOLD_ERROR,
                ok=None,
                detail=f"gold SQL rejected: {gold_ro_err}",
                gold_defects=gold_defects,
                gold_warnings=gold_warnings,
            )
            self._recorder.record(
                self.nodeid, verdict=res.verdict, ok=res.ok, detail=res.detail, gold_defects=gold_defects
            )
            return res

        pred_ro_err = read_only_violation(pred_sql or "", dialect=self.dialect)
        if pred_ro_err is not None:
            res = SqlEvalResult(
                verdict=PRED_ERROR,
                ok=False,
                detail=f"prediction SQL rejected: {pred_ro_err}",
                gold_defects=gold_defects,
                gold_warnings=gold_warnings,
            )
            self._recorder.record(
                self.nodeid, verdict=res.verdict, ok=res.ok, detail=res.detail, gold_defects=gold_defects
            )
            return res

        gold_exec = gold_cache.get(gold_sql)
        if gold_exec is None:
            gold_exec = self.executor.execute(gold_sql)
        if not gold_exec.ok:
            res = SqlEvalResult(
                verdict=GOLD_ERROR,
                ok=None,
                detail=gold_exec.error or "gold query failed",
                gold_defects=gold_defects,
                gold_warnings=gold_warnings,
            )
            self._recorder.record(
                self.nodeid, verdict=res.verdict, ok=res.ok, detail=res.detail, gold_defects=gold_defects
            )
            return res

        if gold_exec.truncated:
            res = SqlEvalResult(
                verdict=ROW_CAP_HIT,
                ok=None,
                detail="gold query hit the executor row cap",
                gold_rows=len(gold_exec.rows),
                gold_defects=gold_defects,
                gold_warnings=gold_warnings,
            )
            self._recorder.record(
                self.nodeid, verdict=res.verdict, ok=res.ok, detail=res.detail, gold_defects=gold_defects
            )
            return res

        # Exclude 0-row golds unconditionally regardless of prediction so empty
        # gold rows never create outcome-dependent missingness across arms.
        if not gold_exec.rows:
            res = SqlEvalResult(
                verdict=GOLD_EMPTY,
                ok=None,
                detail=VERDICT_MEANINGS.get(GOLD_EMPTY, "answer key returned no rows"),
                gold_rows=0,
                pred_rows=0,
                gold_defects=gold_defects,
                gold_warnings=gold_warnings,
            )
            self._recorder.record(
                self.nodeid, verdict=res.verdict, ok=res.ok, detail=res.detail, gold_defects=gold_defects
            )
            return res

        pred_exec = self.executor.execute(pred_sql)
        if not pred_exec.ok:
            res = SqlEvalResult(
                verdict=PRED_ERROR,
                ok=False,
                detail=pred_exec.error or "prediction query failed",
                gold_rows=len(gold_exec.rows),
                gold_defects=gold_defects,
                gold_warnings=gold_warnings,
            )
            self._recorder.record(
                self.nodeid, verdict=res.verdict, ok=res.ok, detail=res.detail, gold_defects=gold_defects
            )
            return res

        if pred_exec.truncated:
            res = SqlEvalResult(
                verdict=PRED_ROW_CAP_EXCEEDED,
                ok=False,
                detail="prediction query exceeded the executor row cap while gold did not",
                gold_rows=len(gold_exec.rows),
                pred_rows=len(pred_exec.rows),
                gold_defects=gold_defects,
                gold_warnings=gold_warnings,
            )
            self._recorder.record(
                self.nodeid, verdict=res.verdict, ok=res.ok, detail=res.detail, gold_defects=gold_defects
            )
            return res

        verdict = compare(
            gold_exec,
            pred_exec,
            gold_sql,
            column_order_matters=column_order_matters,
            extra_columns=extra_columns,
            rel_tol=rel_tol,
            abs_tol=abs_tol,
        )
        ok: bool | None = None if verdict == "EMPTY_BOTH" else (verdict in MATCH_VERDICTS)
        meaning = VERDICT_MEANINGS.get(verdict, "")
        res = SqlEvalResult(
            verdict=verdict,
            ok=ok,
            detail=meaning,
            gold_rows=len(gold_exec.rows),
            pred_rows=len(pred_exec.rows),
            gold_defects=gold_defects,
            gold_warnings=gold_warnings,
        )
        self._recorder.record(
            self.nodeid, verdict=res.verdict, ok=res.ok, detail=res.detail, gold_defects=gold_defects
        )
        return res

    def assert_match(
        self,
        pred_sql: str,
        *,
        gold_sql: str,
        question: str = "",
        extra_columns: str = "reject",
        column_order_matters: bool = False,
        rel_tol: float = DEFAULT_REL_TOL,
        abs_tol: float = DEFAULT_ABS_TOL,
        audit_gold: bool | None = None,
    ) -> SqlEvalResult:
        """Assert that `pred_sql` returns the same result set as `gold_sql`."""
        res = self.match(
            pred_sql,
            gold_sql=gold_sql,
            question=question,
            extra_columns=extra_columns,
            column_order_matters=column_order_matters,
            rel_tol=rel_tol,
            abs_tol=abs_tol,
            audit_gold=audit_gold,
        )
        if res.ok is True:
            return res
        meaning = VERDICT_MEANINGS.get(res.verdict, "")
        headline = f"sql-eval: {res.verdict}" + (f" ({meaning})" if meaning else "")
        audit_line = (
            f"flagged ({', '.join(res.gold_defects)})"
            if res.gold_defects
            else ("clean" if (self._audit_golds if audit_gold is None else audit_gold) else "not run (pass --sql-audit-golds)")
        )
        parts = [
            headline,
            f"  gold        {res.gold_rows} rows    prediction  {res.pred_rows} rows",
            f"  gold audit  {audit_line}",
        ]
        if res.detail and res.detail != meaning:
            parts.append(f"  detail      {res.detail}")
        raise AssertionError("\n".join(parts))


# ---------------------------------------------------------------------------
# pytest hooks (strictly 5 CLI options)
# ---------------------------------------------------------------------------


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("sql-eval", "Execution-accurate SQL agent testing (contextlift)")
    group.addoption(
        "--sql-db",
        action="store",
        default=None,
        metavar="DB",
        help="local SQLite/DuckDB file or URI (ignored when sql_eval_connection fixture is defined)",
    )
    group.addoption(
        "--sql-save-baseline",
        action="store",
        default=None,
        metavar="FILE",
        help="save per-test SQL verdicts to FILE for future paired regression comparison",
    )
    group.addoption(
        "--sql-compare",
        action="store",
        default=None,
        metavar="FILE",
        help="compare this run against a saved baseline JSON and print regressions + McNemar verdict",
    )
    group.addoption(
        "--sql-max-regressions",
        action="store",
        type=int,
        default=None,
        metavar="N",
        help="fail the test session when paired regressions against --sql-compare exceed N",
    )
    group.addoption(
        "--sql-audit-golds",
        action="store_true",
        default=False,
        help="audit each gold_sql with contextlift's 17-class gate (LIMIT_NO_ORDER, ZERO_ROWS, TEXT_NUMERIC_SORT, etc.)",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "sql_golds(path): parametrize a test with one GoldCase per row in a contextlift golds CSV",
    )
    compare_path = config.getoption("--sql-compare")
    max_reg = config.getoption("--sql-max-regressions")
    save_path = config.getoption("--sql-save-baseline")

    if max_reg is not None:
        if max_reg < 0:
            raise pytest.UsageError(
                f"--sql-max-regressions must be a non-negative integer, got {max_reg}"
            )
        if not compare_path:
            raise pytest.UsageError(
                "--sql-max-regressions requires --sql-compare FILE"
            )
    if compare_path:
        p = pathlib.Path(compare_path)
        if not p.is_file():
            raise pytest.UsageError(f"--sql-compare baseline file not found: {p}")
        try:
            load_baseline(p)
        except (OSError, ValueError) as exc:
            raise pytest.UsageError(f"invalid --sql-compare baseline {p}: {exc}") from exc

    if hasattr(config, "workerinput") and (compare_path or save_path or max_reg is not None):
        import warnings
        warnings.warn(
            "pytest-sql-eval baseline save/compare is single-process only; "
            "run without pytest-xdist (-n 0) for accurate paired session summaries.",
            UserWarning,
            stacklevel=2,
        )

    config.stash[_RECORDER_KEY] = _SessionRecorder()


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "gold" not in metafunc.fixturenames:
        return
    marker = metafunc.definition.get_closest_marker("sql_golds")
    if marker is None or not marker.args:
        return
    golds_path = _resolve_golds_path(marker.args[0], metafunc)
    if not golds_path.is_file():
        raise pytest.UsageError(f"@pytest.mark.sql_golds file not found: {golds_path}")
    cases = _load_golds_csv(golds_path)
    metafunc.parametrize("gold", cases, ids=[c.id for c in cases])


@pytest.fixture(scope="session")
def sql_eval_connection() -> Any:
    """Override in conftest.py to supply any DB-API 2.0 connection (or Executor)."""
    return None


def _is_executor(obj: Any) -> bool:
    """Return True if obj is a contextlift Executor rather than a DB-API or SQLAlchemy connection.

    DB-API 2.0 connections (sqlite3, duckdb, psycopg, snowflake, databricks)
    expose ``.cursor()``; several (sqlite3, duckdb) and SQLAlchemy connections
    also expose ``.execute()``, which fools structural ``isinstance(obj, Executor)``
    protocol checks.
    """
    if isinstance(obj, DBAPIExecutor):
        return True
    mod = type(obj).__module__.lower()
    if mod.startswith("sqlalchemy"):
        return False
    if callable(getattr(obj, "exec_driver_sql", None)):
        return False
    if callable(getattr(obj, "cursor", None)):
        return False
    return callable(getattr(obj, "execute", None))


@pytest.fixture(scope="session")
def _sql_eval_executor(request: pytest.FixtureRequest, sql_eval_connection: Any):
    if sql_eval_connection is not None:
        if _is_executor(sql_eval_connection):
            yield sql_eval_connection
            return
        if (
            callable(getattr(sql_eval_connection, "cursor", None))
            or callable(getattr(sql_eval_connection, "exec_driver_sql", None))
        ):
            yield DBAPIExecutor(sql_eval_connection, row_cap=DEFAULT_ROW_CAP)
            return
        raise pytest.UsageError(
            "sql_eval_connection must return a DB-API 2.0 connection (with .cursor()), "
            "a SQLAlchemy connection (with .exec_driver_sql()), or a contextlift Executor"
        )

    db_spec = request.config.getoption("--sql-db")
    if not db_spec:
        raise pytest.UsageError(
            "sql_eval needs a database: pass --sql-db warehouse.duckdb (or .sqlite) "
            "or override the `sql_eval_connection` fixture in conftest.py"
        )
    executor = make_executor(db_spec, row_cap=DEFAULT_ROW_CAP)
    try:
        yield executor
    finally:
        close = getattr(executor, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture
def sql_eval(request: pytest.FixtureRequest, _sql_eval_executor: Executor) -> SqlEval:
    recorder = request.config.stash[_RECORDER_KEY]
    audit = bool(request.config.getoption("--sql-audit-golds"))
    return SqlEval(
        _sql_eval_executor,
        nodeid=request.node.nodeid,
        recorder=recorder,
        audit_golds=audit,
    )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    recorder = session.config.stash.get(_RECORDER_KEY, None)
    if recorder is None or not recorder.cases:
        return

    save_path = session.config.getoption("--sql-save-baseline")
    if save_path:
        saved = save_baseline(save_path, recorder.cases)
        recorder.saved_baseline_path = str(saved)

    compare_path = session.config.getoption("--sql-compare")
    max_reg = session.config.getoption("--sql-max-regressions")
    if compare_path:
        base_cases = load_baseline(compare_path)
        summary = build_paired_summary(
            base_cases,
            recorder.cases,
            baseline_path=str(compare_path),
            max_regressions=max_reg,
        )
        recorder.paired_summary = summary
        if summary.policy_failed and session.exitstatus == 0:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(
    terminalreporter: Any,
    exitstatus: int,
    config: pytest.Config,
) -> None:
    recorder = config.stash.get(_RECORDER_KEY, None)
    if recorder is None or not recorder.cases:
        return

    if recorder.paired_summary is not None:
        terminalreporter.write_sep(
            "=", f"sql-eval: paired against {recorder.paired_summary.baseline_path}"
        )
        for line in format_paired_summary(recorder.paired_summary):
            terminalreporter.write_line(line)
    else:
        flagged = [(c.nodeid, c.gold_defects) for c in recorder.cases if c.gold_defects]
        if flagged or recorder.saved_baseline_path:
            terminalreporter.write_sep("=", "sql-eval")
            if recorder.saved_baseline_path:
                terminalreporter.write_line(
                    f"  saved baseline: {len(recorder.cases)} case(s) -> {recorder.saved_baseline_path}"
                )
            if flagged:
                parts = [
                    f"{'+'.join(defs)} {cid.split('::')[-1]}"
                    for cid, defs in flagged[:4]
                ]
                more = f" (+{len(flagged) - 4} more)" if len(flagged) > 4 else ""
                terminalreporter.write_line(
                    f"  answer key  : {len(flagged)} gold(s) flagged before scoring   "
                    + "   ".join(parts) + more
                )
