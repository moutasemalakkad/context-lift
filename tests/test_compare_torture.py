# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Torture tests for the hardened SQL execution comparator.

Covers DE-01 (O(k^k) hang elimination), DE-02 (positional duplicate columns),
DE-03 / DE-12 / DE-13 (type-preserving canonicalization, exact INT64/HUGEINT,
numeric tolerance without zero-collapse, BLOB case, TIMESTAMPTZ UTC, nested
STRUCT/ARRAY), DE-05 (outermost-only ORDER BY / LIMIT SQL scanning), and
DE-06 (tie-aware ORDER BY ... LIMIT comparison).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from context_lift.compare import (
    ResultSet,
    compare,
    extract_outer_clauses,
    has_limit,
    has_order_by,
    is_subset,
    normalize_value,
    row_to_positional_tuple,
    row_to_tuple,
)
from context_lift.gate import _is_degenerate

NO_ORDER = "SELECT a FROM t"
LATENCY_BUDGET_S = 0.05  # 50 ms budget for k=30 wide-column torture cases


def _timed_compare(*args: Any, **kwargs: Any) -> tuple[str, float]:
    start = time.perf_counter()
    verdict = compare(*args, **kwargs)
    elapsed = time.perf_counter() - start
    return verdict, elapsed


# ===========================================================================
# DE-01: O(k^k) Hang Elimination (k=30 identical / all-NULL columns < 50ms)
# ===========================================================================

def test_de01_k30_all_null_strict_match_fast():
    gold = [tuple([None] * 30) for _ in range(5)]
    pred = [tuple([None] * 30) for _ in range(5)]
    verdict, elapsed = _timed_compare(gold, pred, NO_ORDER)
    assert verdict == "MATCH"
    assert elapsed < LATENCY_BUDGET_S


def test_de01_k30_all_null_strict_mismatch_fast():
    # 30 all-NULL columns plus 2 crossed columns with identical column multisets
    # {0: 1, 1: 1}: the old itertools.product tried 30^30 tuples before failing.
    gold = [
        tuple([None] * 30 + [0, 0]),
        tuple([None] * 30 + [1, 1]),
    ]
    pred = [
        tuple([None] * 30 + [0, 1]),
        tuple([None] * 30 + [1, 0]),
    ]
    verdict, elapsed = _timed_compare(gold, pred, NO_ORDER)
    assert verdict == "MISMATCH"
    assert elapsed < LATENCY_BUDGET_S


def test_de01_k30_identical_non_null_strict_match_and_mismatch_fast():
    # Rotated match: 30 identical [0, 1] columns plus 2 distinct columns rotated
    gold = [
        tuple([0] * 30 + ["x", 10]),
        tuple([1] * 30 + ["y", 20]),
    ]
    pred_rot = [
        tuple([10] + [0] * 30 + ["x"]),
        tuple([20] + [1] * 30 + ["y"]),
    ]
    verdict, elapsed = _timed_compare(gold, pred_rot, NO_ORDER)
    assert verdict == "MATCH"
    assert elapsed < LATENCY_BUDGET_S

    # Mismatch: 29 [0, 1] columns + 1 inverted [1, 0] column (same column multisets!)
    gold_id = [tuple([0] * 30), tuple([1] * 30)]
    pred_bad = [tuple([0] * 29 + [1]), tuple([1] * 29 + [0])]
    verdict, elapsed = _timed_compare(gold_id, pred_bad, NO_ORDER)
    assert verdict == "MISMATCH"
    assert elapsed < LATENCY_BUDGET_S


def test_de01_k30_all_null_tolerate_extra_match_and_mismatch_fast():
    # Extra columns prepended so identity prefix fails and search must run
    gold = [
        tuple([None] * 30 + ["alpha", 1]),
        tuple([None] * 30 + ["beta", 2]),
    ]
    pred_match = [
        tuple(["extra1", "extra2"] + [None] * 30 + [1, "alpha", "extra3"]),
        tuple(["extra1", "extra2"] + [None] * 30 + [2, "beta", "extra3"]),
    ]
    verdict, elapsed = _timed_compare(gold, pred_match, NO_ORDER, extra_columns="tolerate")
    assert verdict == "MATCH_EXTRA_COLUMNS"
    assert elapsed < LATENCY_BUDGET_S

    # Mismatch under tolerate: 30 all-NULL + 2 crossed columns + 5 extra columns
    gold_m = [
        tuple([None] * 30 + [0, 0]),
        tuple([None] * 30 + [1, 1]),
    ]
    pred_m = [
        tuple([99, 98] + [None] * 30 + [0, 1, 97, 96, 95]),
        tuple([99, 98] + [None] * 30 + [1, 0, 97, 96, 95]),
    ]
    verdict, elapsed = _timed_compare(gold_m, pred_m, NO_ORDER, extra_columns="tolerate")
    assert verdict == "MISMATCH"
    assert elapsed < LATENCY_BUDGET_S


def test_de01_k30_column_order_matters_strict_and_tolerate_fast():
    gold = [tuple([None] * 30 + [1, 2])]
    pred_same = [tuple([None] * 30 + [1, 2])]
    pred_swap = [tuple([None] * 30 + [2, 1])]

    v1, t1 = _timed_compare(gold, pred_same, NO_ORDER, column_order_matters=True)
    assert v1 == "MATCH" and t1 < LATENCY_BUDGET_S

    v2, t2 = _timed_compare(gold, pred_swap, NO_ORDER, column_order_matters=True)
    assert v2 == "MISMATCH" and t2 < LATENCY_BUDGET_S

    # Tolerate + column_order_matters: valid increasing projection vs inverted order
    pred_tol_ok = [tuple(["e0"] + [None] * 15 + ["e1"] + [None] * 15 + [1, "e2", 2])]
    v3, t3 = _timed_compare(
        gold, pred_tol_ok, NO_ORDER, column_order_matters=True, extra_columns="tolerate"
    )
    assert v3 == "MATCH_EXTRA_COLUMNS" and t3 < LATENCY_BUDGET_S

    pred_tol_bad = [tuple(["e0"] + [None] * 30 + [2, "e1", 1])]
    v4, t4 = _timed_compare(
        gold, pred_tol_bad, NO_ORDER, column_order_matters=True, extra_columns="tolerate"
    )
    assert v4 == "MISMATCH" and t4 < LATENCY_BUDGET_S


def test_de01_k30_identical_float_columns_tolerance_fast():
    # 30 identical approximate float columns with jitter, rotated with an extra column
    gold = [
        tuple([1.5] * 30 + ["a"]),
        tuple([2.5] * 30 + ["b"]),
    ]
    pred_match = [
        tuple(["a"] + [1.500001] * 30),
        tuple(["b"] + [2.500001] * 30),
    ]
    v1, t1 = _timed_compare(gold, pred_match, NO_ORDER)
    assert v1 == "MATCH" and t1 < LATENCY_BUDGET_S

    pred_mismatch = [
        tuple(["a"] + [1.5] * 29 + [1.9]),
        tuple(["b"] + [2.5] * 29 + [2.9]),
    ]
    v2, t2 = _timed_compare(gold, pred_mismatch, NO_ORDER)
    assert v2 == "MISMATCH" and t2 < LATENCY_BUDGET_S

    pred_tol = [
        tuple(["extra"] + [1.500001] * 30 + ["a"]),
        tuple(["extra"] + [2.500001] * 30 + ["b"]),
    ]
    v3, t3 = _timed_compare(
        gold, pred_tol, NO_ORDER, column_order_matters=True, extra_columns="tolerate"
    )
    assert v3 == "MATCH_EXTRA_COLUMNS" and t3 < LATENCY_BUDGET_S


def test_de01_k30_all_null_with_outer_order_by_fast():
    sql = "SELECT * FROM t ORDER BY k"
    gold = [tuple([None] * 30 + [1]), tuple([None] * 30 + [2])]
    pred_ok = [tuple([1] + [None] * 30), tuple([2] + [None] * 30)]
    pred_bad = [tuple([2] + [None] * 30), tuple([1] + [None] * 30)]

    v1, t1 = _timed_compare(gold, pred_ok, sql)
    assert v1 == "MATCH" and t1 < LATENCY_BUDGET_S

    v2, t2 = _timed_compare(gold, pred_bad, sql)
    assert v2 == "MISMATCH" and t2 < LATENCY_BUDGET_S


def test_de01_k30_identity_matrix_distinct_vectors_same_multiset_fast():
    # Every column has the exact same value multiset {0: 29, 1: 1}, yet all 30
    # column vectors are distinct.
    k = 30
    gold = [tuple(1 if r == c else 0 for c in range(k)) for r in range(k)]
    # Rotate columns by 7 positions and reverse rows
    pred_match = [
        tuple(gold[k - 1 - r][(c + 7) % k] for c in range(k))
        for r in range(k)
    ]
    v1, t1 = _timed_compare(gold, pred_match, NO_ORDER)
    assert v1 == "MATCH" and t1 < LATENCY_BUDGET_S

    # Perturb two rows so col 0 and col 1 share their 1 in row 0
    pred_bad = [list(row) for row in gold]
    pred_bad[0][1] = 1
    pred_bad[1][1] = 0
    v2, t2 = _timed_compare(gold, [tuple(r) for r in pred_bad], NO_ORDER)
    assert v2 == "MISMATCH" and t2 < LATENCY_BUDGET_S


def test_de01_interleaved_identical_columns_column_order_matters_tolerate():
    gold = [(1, 9, 1), (2, 9, 2)]
    pred_ok = [(1, 9, 5, 1), (2, 9, 5, 2)]
    pred_bad = [(1, 1, 9, 5), (2, 2, 9, 5)]
    assert compare(gold, pred_ok, NO_ORDER, column_order_matters=True, extra_columns="tolerate") == "MATCH_EXTRA_COLUMNS"
    assert compare(gold, pred_bad, NO_ORDER, column_order_matters=True, extra_columns="tolerate") == "MISMATCH"


# ===========================================================================
# DE-02: Positional Duplicate-Column Preservation
# ===========================================================================

def test_de02_positional_duplicate_columns_preserved():
    # SELECT a, a FROM t
    gold = [(1, 1), (2, 2)]
    assert compare(gold, [(1, 1), (2, 2)], "SELECT a, a FROM t") == "MATCH"
    assert compare(gold, [(1, 9), (2, 8)], "SELECT a, a FROM t") == "MISMATCH"
    assert compare(gold, [(1,), (2,)], "SELECT a, a FROM t") == "MISMATCH"


def test_de02_positional_duplicate_aliases_not_overwritten():
    # SELECT x AS id, y AS id FROM t: dict representation would collapse both
    # columns into {"id": y}, losing x completely.
    gold = [(10, 20), (30, 40)]
    pred_same = [(10, 20), (30, 40)]
    pred_wrong_first = [(999, 20), (999, 40)]
    sql = "SELECT x AS id, y AS id FROM t"

    assert compare(
        gold, pred_same, sql, gold_columns=("id", "id"), pred_columns=("id", "id")
    ) == "MATCH"
    assert compare(
        gold, pred_wrong_first, sql, gold_columns=("id", "id"), pred_columns=("id", "id")
    ) == "MISMATCH"


def test_de02_result_set_and_duck_typed_exec_result_wrapper():
    @dataclass(frozen=True)
    class _MockExecResult:
        rows: list[dict]
        columns: tuple[str, ...]
        positional_rows: tuple[tuple[Any, ...], ...]

    gold = ResultSet(columns=("id", "id"), rows=((10, 20), (30, 40)))
    pred_ok = _MockExecResult(
        rows=[{"id": 20}, {"id": 40}],  # degraded dict view
        columns=("id", "id"),
        positional_rows=((10, 20), (30, 40)),
    )
    pred_bad = _MockExecResult(
        rows=[{"id": 20}, {"id": 40}],
        columns=("id", "id"),
        positional_rows=((99, 20), (99, 40)),
    )
    assert compare(gold, pred_ok, "SELECT x AS id, y AS id FROM t") == "MATCH"
    assert compare(gold, pred_bad, "SELECT x AS id, y AS id FROM t") == "MISMATCH"


def test_de02_positional_helpers_and_tolerate():
    assert row_to_tuple((2, 1)) == ("1", "2")
    assert row_to_positional_tuple((2, 1)) == ("2", "1")
    assert is_subset([(1, 1)], [(1, 1), (2, 2)]) is True
    assert is_subset([(1, 2)], [(1, 1), (2, 2)]) is False
    assert compare(
        [(10, 20)],
        [(99, 10, 20)],
        "SELECT x AS id, y AS id FROM t",
        extra_columns="tolerate",
        gold_columns=("id", "id"),
        pred_columns=("extra", "id", "id"),
    ) == "MATCH_EXTRA_COLUMNS"
    with pytest.raises(TypeError):
        row_to_positional_tuple("not-a-row")


# ===========================================================================
# DE-03, DE-12, DE-13: Type-Preserving Canonical Normalization & Tolerance
# ===========================================================================

@pytest.mark.parametrize("left,right", [
    ("00100", 100),
    ("1", 1),
    ("1E2", 100),
    ("0", 0),
    ("3.14", 3.14),
    ("-5", -5),
    ("00100", "100"),
    ("1E2", "100"),
    ("NAN", float("nan")),
    ("nan", float("nan")),
    ("INF", float("inf")),
    ("-INF", float("-inf")),
    ("TRUE", True),
    ("true", True),
    ("FALSE", False),
    (True, 1),
    (False, 0),
    (True, 1.0),
    (False, 0.0),
    (True, Decimal("1")),
    (False, Decimal("0")),
])
def test_de03_no_string_to_number_or_bool_coercion(left, right):
    assert normalize_value(left) != normalize_value(right)
    assert compare([{"v": left}], [{"v": right}], NO_ORDER) == "MISMATCH"


def test_de03_int64_above_2_pow_53_exact_precision():
    a = 9007199254740992  # 2**53
    b = 9007199254740993  # 2**53 + 1 (loses LSB in IEEE-754 float64)
    assert normalize_value(a) != normalize_value(b)
    assert compare([{"id": a}], [{"id": b}], NO_ORDER) == "MISMATCH"
    assert compare([{"id": b}], [{"id": b}], NO_ORDER) == "MATCH"
    assert compare([{"id": b}], [{"id": Decimal("9007199254740993")}], NO_ORDER) == "MATCH"
    assert compare([{"id": b}], [{"id": Decimal("9007199254740992")}], NO_ORDER) == "MISMATCH"


def test_de03_hugeint_and_bignumeric_exact_precision():
    h1 = (1 << 127) - 1
    h2 = (1 << 127) - 2
    assert normalize_value(h1) != normalize_value(h2)
    assert compare([{"v": h1}], [{"v": h2}], NO_ORDER) == "MISMATCH"
    assert compare([{"v": h1}], [{"v": Decimal(str(h1))}], NO_ORDER) == "MATCH"

    # 76-digit BigQuery BIGNUMERIC exceeding default 28-digit Decimal context
    d1 = Decimal("1" + "0" * 74 + "1")
    d2 = Decimal("1" + "0" * 74 + "2")
    assert normalize_value(d1) != normalize_value(d2)
    assert compare([{"v": d1}], [{"v": d2}], NO_ORDER) == "MISMATCH"


def test_de03_large_integers_never_blurred_by_relative_tolerance():
    # Relative difference is 1e-6 (< default rel_tol 1e-5), yet exact integers
    # must still mismatch.
    assert compare([{"c": 1_000_000}], [{"c": 1_000_001}], NO_ORDER) == "MISMATCH"
    assert compare(
        [{"c": Decimal("1000000.00")}], [{"c": Decimal("1000001.00")}], NO_ORDER
    ) == "MISMATCH"


def test_de03_tiny_nonzero_does_not_collapse_to_zero_or_trigger_degenerate():
    for tiny in (0.00004, Decimal("0.00004"), 1e-8, 1e-10):
        assert normalize_value(tiny) != normalize_value(0)
        assert compare([{"r": tiny}], [{"r": 0}], NO_ORDER) == "MISMATCH"
        assert _is_degenerate([{"r": tiny}]) is False

    # Actual zeros and NULL remain trivial for gate._is_degenerate
    assert _is_degenerate([{"r": 0}]) is True
    assert _is_degenerate([{"r": 0.0}]) is True
    assert _is_degenerate([{"r": Decimal("0.00")}]) is True
    assert _is_degenerate([{"r": None}]) is True
    # Comparator keeps string "0" distinct from numeric 0 even when gate flags trivial zero
    assert compare([{"r": "0"}], [{"r": 0}], NO_ORDER) == "MISMATCH"


def test_de03_numeric_equivalence_and_configurable_tolerance():
    assert compare([{"v": 1}], [{"v": 1.0}], NO_ORDER) == "MATCH"
    assert compare([{"v": 1}], [{"v": Decimal("1.00")}], NO_ORDER) == "MATCH"
    assert compare([{"v": 1.0}], [{"v": Decimal("1.00")}], NO_ORDER) == "MATCH"
    assert compare([{"v": 0}], [{"v": -0.0}], NO_ORDER) == "MATCH"
    assert compare([{"v": Decimal("-0.00")}], [{"v": 0}], NO_ORDER) == "MATCH"
    assert compare([{"v": 0.1 + 0.2}], [{"v": 0.3}], NO_ORDER) == "MATCH"
    assert compare([{"v": 0.1 + 0.2}], [{"v": Decimal("0.30")}], NO_ORDER) == "MATCH"
    assert compare([{"v": 0.00004}], [{"v": Decimal("0.000040")}], NO_ORDER) == "MATCH"
    assert compare([{"v": 0.00004}], [{"v": 0.0000400002}], NO_ORDER) == "MATCH"

    # Boundary-straddling floats (3.3333499 vs 3.3333501 would split under round(..., 4))
    assert compare([{"v": 3.3333499}], [{"v": 3.3333501}], NO_ORDER) == "MATCH"

    # Configurable tolerance
    assert compare([{"v": 3.333341}], [{"v": 3.333344}], NO_ORDER, rel_tol=0.0, abs_tol=0.0) == "MISMATCH"
    assert compare([{"v": 100.0}], [{"v": 100.5}], NO_ORDER, rel_tol=1e-2) == "MATCH"


def test_de03_nan_and_inf_semantics():
    assert compare([{"v": float("nan")}], [{"v": float("nan")}], NO_ORDER) == "MATCH"
    assert compare([{"v": float("nan")}], [{"v": Decimal("NaN")}], NO_ORDER) == "MATCH"
    assert compare([{"v": float("nan")}], [{"v": Decimal("sNaN")}], NO_ORDER) == "MATCH"
    assert compare([{"v": float("inf")}], [{"v": Decimal("Infinity")}], NO_ORDER) == "MATCH"
    assert compare([{"v": float("-inf")}], [{"v": Decimal("-Infinity")}], NO_ORDER) == "MATCH"
    assert compare([{"v": float("inf")}], [{"v": float("-inf")}], NO_ORDER) == "MISMATCH"


def test_de12_blob_bytes_case_preservation_and_no_str_collision():
    assert compare([{"b": b"abc"}], [{"b": b"ABC"}], NO_ORDER) == "MISMATCH"
    assert compare([{"b": b"abc"}], [{"b": "b'abc'"}], NO_ORDER) == "MISMATCH"
    assert compare([{"b": b"abc"}], [{"b": "abc"}], NO_ORDER) == "MISMATCH"
    assert compare([{"b": b"abc"}], [{"b": bytearray(b"abc")}], NO_ORDER) == "MATCH"
    assert compare([{"b": b"abc"}], [{"b": memoryview(b"abc")}], NO_ORDER) == "MATCH"
    # Non-UTF-8 raw binary
    assert compare([{"b": b"\x00\xff\x80"}], [{"b": b"\x00\xff\x80"}], NO_ORDER) == "MATCH"
    assert compare([{"b": b"\x00\xff\x80"}], [{"b": b"\x00\xff\x81"}], NO_ORDER) == "MISMATCH"


def test_de12_timestamptz_utc_normalization_and_temporal_types():
    utc = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    est = datetime(2024, 12, 31, 19, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
    ist = datetime(2025, 1, 1, 5, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    other = datetime(2025, 1, 1, 0, 0, 1, tzinfo=timezone.utc)

    assert compare([{"ts": utc}], [{"ts": est}], NO_ORDER) == "MATCH"
    assert compare([{"ts": utc}], [{"ts": ist}], NO_ORDER) == "MATCH"
    assert compare([{"ts": utc}], [{"ts": other}], NO_ORDER) == "MISMATCH"

    # Fractional seconds
    utc_us = datetime(2025, 1, 1, 0, 0, 0, 500000, tzinfo=timezone.utc)
    est_us = datetime(2024, 12, 31, 19, 0, 0, 500000, tzinfo=timezone(timedelta(hours=-5)))
    assert compare([{"ts": utc_us}], [{"ts": est_us}], NO_ORDER) == "MATCH"

    # Naive datetime, date, and time stay distinct from aware timestamps and strings
    naive = datetime(2025, 1, 1, 0, 0, 0)
    d = date(2025, 1, 1)
    t = dt_time(12, 30, 0)
    assert compare([{"v": naive}], [{"v": datetime(2025, 1, 1, 0, 0, 0)}], NO_ORDER) == "MATCH"
    assert compare([{"v": naive}], [{"v": utc}], NO_ORDER) == "MISMATCH"
    assert compare([{"v": d}], [{"v": date(2025, 1, 1)}], NO_ORDER) == "MATCH"
    assert compare([{"v": d}], [{"v": naive}], NO_ORDER) == "MISMATCH"
    assert compare([{"v": d}], [{"v": "2025-01-01"}], NO_ORDER) == "MISMATCH"
    assert compare([{"v": t}], [{"v": dt_time(12, 30, 0)}], NO_ORDER) == "MATCH"
    assert compare([{"v": timedelta(hours=1)}], [{"v": timedelta(minutes=60)}], NO_ORDER) == "MATCH"


def test_de13_nested_struct_and_array_canonicalization():
    # STRUCT: key order ignored, values recursively canonicalized
    gold_struct = {"b": 2, "a": 1.0, "c": {"y": " Ann ", "x": 0.1 + 0.2}}
    pred_struct = {"c": {"x": Decimal("0.30"), "y": "ann"}, "a": Decimal("1.00"), "b": 2}
    assert compare([{"s": gold_struct}], [{"s": pred_struct}], NO_ORDER) == "MATCH"

    # Tolerance inside nested STRUCT + ARRAY
    assert compare(
        [{"s": {"metrics": [3.333341, float("nan")]}}],
        [{"s": {"metrics": (3.333344, Decimal("NaN"))}}],
        NO_ORDER,
    ) == "MATCH"

    # STRUCT never collides with JSON string
    assert compare([{"s": {"a": 1}}], [{"s": '{"a": 1}'}], NO_ORDER) == "MISMATCH"

    # ARRAY order matters
    assert compare([{"a": [1, 2]}], [{"a": [2, 1]}], NO_ORDER) == "MISMATCH"
    assert compare([{"a": [1, b"Ab"]}], [{"a": (Decimal("1.0"), b"Ab")}], NO_ORDER) == "MATCH"
    assert compare([{"a": [1, b"Ab"]}], [{"a": [1, b"ab"]}], NO_ORDER) == "MISMATCH"


def test_de03_null_distinct_from_falsy_and_empty_values():
    for other in (0, False, "", b"", [], {}, "NULL", float("nan")):
        assert normalize_value(None) != normalize_value(other)
        assert compare([{"v": None}], [{"v": other}], NO_ORDER) == "MISMATCH"


def test_de03_mixed_int_and_float_bag_matching_with_tolerance():
    # Mixed exact INT and approx FLT cells in one column bag where sorted
    # pairing hits INT vs INT (1000000 != 1000001) while crossed pairing matches
    # via tolerance.
    gold = [{"v": 1_000_000}, {"v": 1_000_001.5}]
    pred = [{"v": 1_000_001}, {"v": 1_000_001.6}]
    assert compare(gold, pred, NO_ORDER, rel_tol=1e-5) == "MATCH"

    # Multi-column approximate float bag matching via bipartite matching
    gold_2d = [
        {"k": "a", "x": 1.000001, "y": 2.000001},
        {"k": "a", "x": 1.000002, "y": 3.000001},
    ]
    pred_2d = [
        {"k": "a", "x": 1.000001, "y": 3.000002},
        {"k": "a", "x": 1.000003, "y": 2.000002},
    ]
    assert compare(gold_2d, pred_2d, NO_ORDER) == "MATCH"


# ===========================================================================
# DE-05: Outermost-Only ORDER BY and LIMIT SQL Scanner
# ===========================================================================

@pytest.mark.parametrize("sql", [
    "SELECT name, ROW_NUMBER() OVER (PARTITION BY dept ORDER BY salary DESC) AS rn FROM emp",
    "SELECT dept, STRING_AGG(name, ',' ORDER BY name DESC) FROM emp GROUP BY dept",
    "SELECT dept, ARRAY_AGG(x ORDER BY y DESC LIMIT 5) FROM emp GROUP BY dept",
    "SELECT dept, GROUP_CONCAT(name ORDER BY id) FROM emp GROUP BY dept",
    "SELECT dept, LISTAGG(name, ',') WITHIN GROUP (ORDER BY name) FROM emp GROUP BY dept",
    "WITH ranked AS (SELECT id, score FROM t ORDER BY score DESC LIMIT 10) SELECT AVG(score) FROM ranked",
    "SELECT n FROM (SELECT n FROM t ORDER BY n DESC LIMIT 5) sub",
    "SELECT (SELECT MAX(x) FROM t2 ORDER BY y LIMIT 1) AS m FROM t1",
    "SELECT a FROM t WHERE id IN (SELECT id FROM t2 ORDER BY score DESC LIMIT 5)",
    "SELECT name, score FROM emp QUALIFY ROW_NUMBER() OVER (PARTITION BY dept ORDER BY score DESC) = 1",
    "SELECT name, SUM(x) OVER w FROM t WINDOW w AS (PARTITION BY a ORDER BY b)",
    "(SELECT a FROM t1 ORDER BY a LIMIT 5) UNION ALL (SELECT a FROM t2 ORDER BY a LIMIT 5)",
    "SELECT 'ORDER BY x LIMIT 5' AS note FROM t -- ORDER BY y LIMIT 1",
    "SELECT x FROM t # ORDER BY x LIMIT 5",
    "SELECT /* ORDER BY a /* nested ORDER BY b */ LIMIT 2 */ x FROM t",
    "SELECT $$ORDER BY x LIMIT 5$$ FROM t",
    "SELECT $tag$ORDER BY x LIMIT 5$tag$ FROM t",
    "SELECT E'don\\'t ORDER BY x LIMIT 5' FROM t",
    "SELECT r'ORDER BY x LIMIT 5' FROM t",
    "SELECT '''ORDER BY x LIMIT 5''' FROM t",
    'SELECT """ORDER BY x LIMIT 5""" FROM t',
    'SELECT "ORDER BY", [LIMIT] FROM t',
    "SELECT `order`, `limit` FROM t",
])
def test_de05_non_outer_order_by_and_limit_ignored(sql):
    assert has_order_by(sql) is False
    assert has_limit(sql) is False
    # Reversed rows MUST match because the outer query has no ORDER BY
    assert compare([{"x": 1}, {"x": 2}], [{"x": 2}, {"x": 1}], sql) == "MATCH"


@pytest.mark.parametrize("sql,expected_limit", [
    ("SELECT n FROM t ORDER BY n", None),
    ("SELECT n FROM t ORDER BY n DESC LIMIT 5", 5),
    ("SELECT n FROM t ORDER BY n ASC LIMIT 10 OFFSET 20", 10),
    ("SELECT n FROM t ORDER BY n LIMIT 10, 5", 5),
    ("SELECT n FROM t ORDER BY n FETCH FIRST 7 ROWS ONLY", 7),
    ("SELECT n FROM t ORDER BY n LIMIT ALL", None),
    ("WITH c AS (SELECT n FROM t ORDER BY n LIMIT 1) SELECT n FROM c ORDER BY n DESC LIMIT 3", 3),
    ("SELECT n FROM t QUALIFY ROW_NUMBER() OVER (ORDER BY x) = 1 ORDER BY n LIMIT 4", 4),
    ("(SELECT n FROM t1 ORDER BY n LIMIT 5) UNION ALL (SELECT n FROM t2) ORDER BY n LIMIT 6", 6),
    ("FROM t SELECT n ORDER BY n DESC LIMIT 2", 2),
    ("(SELECT n FROM t ORDER BY n LIMIT 8)", 8),
])
def test_de05_outer_order_by_and_limit_detected(sql, expected_limit):
    clauses = extract_outer_clauses(sql)
    assert clauses.has_order_by is True
    assert has_order_by(sql) is True
    assert clauses.has_limit is (expected_limit is not None)
    assert has_limit(sql) is (expected_limit is not None)
    assert clauses.limit == expected_limit
    # Reversed rows MUST mismatch because outer ORDER BY is active
    assert compare([{"n": 1}, {"n": 2}], [{"n": 2}, {"n": 1}], sql) == "MISMATCH"


# ===========================================================================
# DE-06: Tie-Aware ORDER BY ... LIMIT N Comparison
# ===========================================================================

def test_de06_intra_tie_swap_within_group_matches():
    sql = "SELECT name, score FROM players ORDER BY score DESC LIMIT 5"
    gold = [
        {"name": "alice", "score": 100},
        {"name": "bob", "score": 90},
        {"name": "carol", "score": 90},
        {"name": "dave", "score": 80},
        {"name": "eve", "score": 70},
    ]
    pred_tie_swap = [
        {"name": "alice", "score": 100},
        {"name": "carol", "score": 90},
        {"name": "bob", "score": 90},
        {"name": "dave", "score": 80},
        {"name": "eve", "score": 70},
    ]
    assert compare(gold, pred_tie_swap, sql) == "MATCH"


def test_de06_boundary_tie_swap_at_limit_matches():
    sql = "SELECT name, score FROM players ORDER BY score DESC LIMIT 3"
    gold = [
        {"name": "alice", "score": 100},
        {"name": "bob", "score": 90},
        {"name": "carol", "score": 90},
    ]
    pred_boundary_swap = [
        {"name": "alice", "score": 100},
        {"name": "carol", "score": 90},
        {"name": "bob", "score": 90},
    ]
    assert compare(gold, pred_boundary_swap, sql) == "MATCH"


def test_de06_out_of_order_and_wrong_direction_rejected():
    sql = "SELECT name, score FROM players ORDER BY score DESC LIMIT 4"
    gold = [
        {"name": "alice", "score": 100},
        {"name": "bob", "score": 90},
        {"name": "carol", "score": 90},
        {"name": "dave", "score": 80},
    ]
    # dave (80) placed before bob (90) -> genuinely out of order
    pred_wrong_order = [
        {"name": "alice", "score": 100},
        {"name": "dave", "score": 80},
        {"name": "bob", "score": 90},
        {"name": "carol", "score": 90},
    ]
    assert compare(gold, pred_wrong_order, sql) == "MISMATCH"

    # Reversed direction (ASC instead of DESC)
    assert compare(gold, list(reversed(gold)), sql) == "MISMATCH"

    # Wrong multiplicity inside tie group
    pred_dup_wrong = [
        {"name": "alice", "score": 100},
        {"name": "bob", "score": 90},
        {"name": "bob", "score": 90},
        {"name": "dave", "score": 80},
    ]
    assert compare(gold, pred_dup_wrong, sql) == "MISMATCH"


def test_de06_multi_key_order_by_and_explicit_tiebreaker():
    gold = [
        {"dept": "eng", "name": "alice", "salary": 150},
        {"dept": "eng", "name": "bob", "salary": 150},
        {"dept": "eng", "name": "carol", "salary": 120},
    ]
    pred_swap_tied = [
        {"dept": "eng", "name": "bob", "salary": 150},
        {"dept": "eng", "name": "alice", "salary": 150},
        {"dept": "eng", "name": "carol", "salary": 120},
    ]
    # Tied on (dept, salary) -> swap accepted
    sql_no_tb = "SELECT dept, name, salary FROM emp ORDER BY dept ASC, salary DESC LIMIT 3"
    assert compare(gold, pred_swap_tied, sql_no_tb) == "MATCH"

    # Explicit tiebreaker on name -> swap MUST be rejected!
    sql_with_tb = (
        "SELECT dept, name, salary FROM emp "
        "ORDER BY dept ASC, salary DESC, name ASC LIMIT 3"
    )
    assert compare(gold, pred_swap_tied, sql_with_tb) == "MISMATCH"

    # Swapping across different salary rejected even without name tiebreaker
    pred_wrong_sal = [
        {"dept": "eng", "name": "alice", "salary": 150},
        {"dept": "eng", "name": "carol", "salary": 120},
        {"dept": "eng", "name": "bob", "salary": 150},
    ]
    assert compare(gold, pred_wrong_sal, sql_no_tb) == "MISMATCH"


@pytest.mark.parametrize("sql", [
    "SELECT name, SUM(amt) FROM orders GROUP BY name ORDER BY 2 DESC LIMIT 3",
    "SELECT name, SUM(amt) AS total FROM orders GROUP BY name ORDER BY total DESC LIMIT 3",
    "SELECT name, SUM(amt) total FROM orders GROUP BY name ORDER BY total DESC LIMIT 3",
    "SELECT name, SUM(amt) FROM orders GROUP BY name ORDER BY SUM(amt) DESC LIMIT 3",
    "SELECT name, score FROM players ORDER BY players.score DESC NULLS LAST LIMIT 3",
])
def test_de06_ordinal_alias_and_expression_sort_keys(sql):
    # Positional rows without column names still resolve from SELECT list!
    gold = [("alice", 100), ("bob", 90), ("carol", 90)]
    pred_tie = [("alice", 100), ("carol", 90), ("bob", 90)]
    pred_bad = [("bob", 90), ("alice", 100), ("carol", 90)]
    assert compare(gold, pred_tie, sql) == "MATCH"
    assert compare(gold, pred_bad, sql) == "MISMATCH"


def test_de06_select_star_resolves_via_columns_and_supports_permutation_and_extra():
    sql = "SELECT * FROM players ORDER BY score DESC LIMIT 3"
    gold = [("alice", 100), ("bob", 90), ("carol", 90)]
    pred_rot_tie = [(100, "alice"), (90, "carol"), (90, "bob")]
    assert compare(gold, pred_rot_tie, sql, gold_columns=("name", "score")) == "MATCH"

    pred_extra_tie = [(1, "alice", 100), (3, "carol", 90), (2, "bob", 90)]
    assert compare(
        gold,
        pred_extra_tie,
        sql,
        extra_columns="tolerate",
        gold_columns=("name", "score"),
    ) == "MATCH_EXTRA_COLUMNS"


def test_de06_null_and_float_tolerance_ties():
    sql = "SELECT name, avg_score FROM players ORDER BY avg_score DESC LIMIT 3"
    gold_null = [("alice", 100), ("bob", None), ("carol", None)]
    pred_null = [("alice", 100), ("carol", None), ("bob", None)]
    assert compare(gold_null, pred_null, sql) == "MATCH"

    gold_flt = [("alice", 100.0), ("bob", 90.000001), ("carol", 90.000002)]
    pred_flt = [("alice", 100.0), ("carol", 90.000002), ("bob", 90.000001)]
    assert compare(gold_flt, pred_flt, sql) == "MATCH"

    # Clearly distinct float scores must NOT swap
    gold_dist = [("alice", 100.0), ("bob", 90.0), ("carol", 89.0)]
    pred_dist = [("alice", 100.0), ("carol", 89.0), ("bob", 90.0)]
    assert compare(gold_dist, pred_dist, sql) == "MISMATCH"


def test_de06_unprojected_sort_key_stays_strict():
    sql = "SELECT name FROM players ORDER BY score DESC LIMIT 2"
    gold = [{"name": "alice"}, {"name": "bob"}]
    pred_swapped = [{"name": "bob"}, {"name": "alice"}]
    assert compare(gold, pred_swapped, sql) == "MISMATCH"


def test_de05_de06_parenthesized_order_key_inline_comment_and_select_star_replace():
    sql_paren = "SELECT name, score FROM players ORDER /* inline */ BY (score) DESC LIMIT 3"
    gold = [("alice", 100), ("bob", 90), ("carol", 90)]
    pred_tie = [("alice", 100), ("carol", 90), ("bob", 90)]
    pred_bad = [("bob", 90), ("alice", 100), ("carol", 90)]
    assert compare(gold, pred_tie, sql_paren) == "MATCH"
    assert compare(gold, pred_bad, sql_paren) == "MISMATCH"

    sql_replace = "SELECT * REPLACE (score + 1 AS score) FROM players ORDER BY score DESC LIMIT 3"
    assert compare(
        gold, pred_tie, sql_replace, gold_columns=("name", "score")
    ) == "MATCH"


def test_de01_k30_null_plus_rotated_approx_float_fast():
    gold = [tuple([None] * 30 + [3.333341, 1.5]) for _ in range(20)]
    pred = [tuple([3.333344] + [None] * 30 + [1.5]) for _ in range(20)]
    verdict, elapsed = _timed_compare(gold, pred, NO_ORDER)
    assert verdict == "MATCH"
    assert elapsed < LATENCY_BUDGET_S


def test_de03_invalid_tolerance_rejected():
    with pytest.raises(ValueError):
        compare([{"a": 1}], [{"a": 1}], NO_ORDER, rel_tol=-1e-5)
    with pytest.raises(ValueError):
        compare([{"a": 1}], [{"a": 1}], NO_ORDER, abs_tol=float("nan"))
    with pytest.raises(ValueError):
        compare([{"a": 1}], [{"a": 1}], NO_ORDER, rel_tol=float("inf"))

