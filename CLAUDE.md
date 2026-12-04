# CLAUDE.md

Developer instructions for working in the `context-lift` repository.

## Fast commands

```bash
make install                  # create .venv via uv + install editable [dev]
make test                     # offline test suite, no cloud or API keys
make check-wheel              # build wheel and verify stdlib-only `demo` + 3 follow-ups
uv run --no-project pytest tests/test_compare.py -q
```

When running manual `uv pip install`, pass `--python .venv/bin/python` so an ambient `VIRTUAL_ENV` from another checkout cannot redirect the install.

## Architecture and invariants

- **Pure stdlib core**: `dependencies = []` and `[build-system] requires = ["hatchling"]` in `pyproject.toml`. All warehouse drivers (`duckdb`, `postgres`, `snowflake`, `databricks`, `bigquery`), YAML (`yaml`), LookML (`lookml`), and cloud SDKs (`gemini`, `catalog`, `ca`) stay lazy-imported behind optional extras.
- **Package layout (`src/context_lift/`)**: `cli.py` is a thin entrypoint delegating to `commands/` (`parser.py`, `eval_cmds.py`, `curate_cmds.py`, `catalog_cmds.py`, `workspace_cmds.py`, `tools_cmds.py`). Core stages live in `executor.py`, `compare.py`, `metrics.py`, `gate.py`, `lint.py`, `round.py`, `ablate.py`, `bundle.py`, `steward_review.py`, `attest.py`, `compiler.py`, `mcp_server.py`, and `runners/`.
- **Structural protocols**: `Executor` (`execute(sql) -> ExecResult`) and `Runner` (`cost_sheet(...)`, `answer(...) -> Prediction`) are `typing.Protocol` interfaces. Every executor must call `read_only_violation(sql)` fail-closed before executing untrusted predicted SQL.
- **Comparator contract**: Multiset comparison by default (ordered when gold uses `ORDER BY`), column-order independent unless `column_order_matters=True`, float-tolerant, NULL-safe. The optional LLM judge is one-sided (`MISMATCH` only) and defaults to `allow_rows=False`.
- **Numbers are computed, not typed**: Published figures live in `docs/assets/results.json` and are pinned by `tests/test_readme_numbers.py` and `tests/test_results_chart.py` to committed runs in `examples/` and `docs/evidence/`.
- **Sync and security hygiene**: After editing `.claude/skills/contextlift/SKILL.md`, run `python3 scripts/sync_host_guides.py`. Never commit `_personal/`, customer strings, or LLM attribution (`Co-Authored-By`).

## Three human-only Red Zones

1. **Gold truth**: humans decide which SQL answers a question.
2. **Business definitions**: humans approve rules and semantic definitions before install.
3. **Holdout unseal and promotion**: humans approve second holdout reads and production promotion.

## Tests

Mirror modules in `tests/test_<module>.py` using arrange, act, assert with literal offline data. Optional-extra tests must skip loudly naming the missing extra.
