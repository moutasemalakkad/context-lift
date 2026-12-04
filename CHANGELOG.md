# Changelog

Notable changes, newest first. Format follows [Keep a Changelog][kac]; this
project uses [semantic versioning][semver].

**This file starts at the first public release and is not backfilled.** The
work before that release happened in a private repository, and a changelog
written backwards from commits nobody outside could read would be fiction:
invented entries, invented dates, invented reasons. What came before is in the
git history and in `docs/research/CASE_STUDY.md`, which records the measurements
themselves rather than a story about them.

## [Unreleased]

## [0.3.2] - 2026-12-04

Windows portability and GitHub Marketplace patch release on PyPI: <https://pypi.org/project/contextlift/0.3.2/>

### Fixed

- **Windows UTF-8 bundle and workspace I/O**: passed explicit `encoding="utf-8"`
  across `bundle.py`, `workspace_cmds.py`, and `push.py` so HTML/JSON verdict
  bundles never fall back to Windows `cp1252`.
- **Windows `msvcrt` file lock contention and metadata reads**: moved Windows
  `FileLock` byte-range locks to a high sentinel offset (`1 << 30`) so mandatory
  locks serialize processes without blocking JSON metadata reads at byte 0, and
  translated non-blocking `PermissionError` / `EACCES` / `EAGAIN` / `EDEADLK`
  into `BlockingIOError`.
- **Windows SQLite demo URIs**: formatted Windows `contextlift demo` SQLite URIs
  with forward slashes and Windows-safe quoting so printed follow-up commands
  execute cleanly and pass `tests/test_demo.py` on Windows.
- **GitHub Marketplace `action.yml` metadata**: shortened the root
  `description` field in `action.yml` under the 125-character GitHub Marketplace
  limit (117 characters) with a permanent regression check.

## [0.3.1] - 2026-12-04

Hardening, verdict integrity, and lean-docs release on PyPI: <https://pypi.org/project/contextlift/0.3.1/>

### Security and Integrity

- **Fail-closed attestations and certification**: separated local SHA-256
  integrity checks from signed HMAC certification (`attest.py`, `mcp_server.py`,
  `compiler.py`), required real statistical passing verdicts and non-forced
  holdout reads before certifying, and rejected unsigned or tampered bundles
  under `--require-signature`.
- **Untrusted config and subprocess isolation**: refused `runner.command`,
  `clarifier_cmd`, and non-builtin `runner.backend` plugin imports from
  `contextlift.yaml` unless `--trust-config` is passed, while allowing built-in
  `openai:*` and `anthropic:*` runner specs; scrubbed sensitive environment
  variables before spawning subprocess runners.
- **SSRF and warehouse SQL guardrails**: hardened OpenAI-compatible and
  Anthropic HTTP runners against redirect bypasses, non-canonical IPs,
  CGNAT/IMDS ranges, and DNS resolution failures; expanded Postgres, Snowflake,
  and Databricks read-only SQL denylists (blocking parenthesized, `xml.`, and
  double-quoted Databricks file reads) and enforced `--db-role` scoping.
- **MCP framing, secret redaction, and PII scrubbing**: capped stdio MCP frame
  sizes at 10 MiB with fail-closed stream termination; unified URI credential
  redaction (`password`, `sslpassword`, `private_key_file_pwd`, Databricks
  tokens) across `attest.py` and `workspace.py`; redacted abbreviated secret
  flags, `db_input_record`, and recorded `confirmations` in manifests; masked
  `secret_scan` hits case-insensitively before truncating snippets; preserved
  Luhn PAN redaction when followed by trailing CVV or expiry values.

### Fixed

- **Honest verdicts and merge policy enforcement**: sorted workspace rounds
  strictly by recency (`started_at`, `run_id`) so newer `INVALID`, `OVERFIT`,
  or `REAL LOSS` rounds are never shadowed by older passing rounds; suppressed
  positive `"a real gain:"` prose on `INVALID` and `OVERFIT` verdicts in
  `verdict.html`; enforced exit code 2 on post-run `INVALID` verdicts and
  declarative `policy:` failures; restored the default `6.9` resolvable-lift
  floor when neither `--target` nor `--target-lift` is supplied.
- **Business Steward review and compiler fidelity**: enforced fail-closed
  `sql_sha256` verification on steward approval imports and persisted full
  hashes in `review.csv`; restricted Steward anti-join wording to actual
  `LEFT JOIN ... ON` key columns; compiled metric exclusions into
  `FILTER (WHERE NOT (...))` and preserved SCD-2 join expressions across
  `snowflake-yaml` and `ossie`.
- **Telemetry, PR summary, and OTLP unwrapping**: preserved per-question
  `latency_ms` in reports; fixed McNemar `b`/`c` count mapping (`c` = fixed,
  `b` = broke) in both `pr-summary` and `export-otel`; unwrapped string-encoded
  workspace JSON envelopes and preserved `policy` blocks so `Merge policy:`
  renders on both `round.json` and `verdict.json`.

### Changed

- **Lean docs, packaging, attribution, and CI gates**: trimmed 32 legacy and
  generated files down to 9 focused user-facing docs and lean AI host guides,
  keeping sdist under 1.5 MB with `Metadata-Version: 2.4`; fixed `server.json`
  (`--with pyyaml>=6`), `Dockerfile`, `action.yml`, reusable
  `contextlift-pr-gate.yml`, and Windows/macOS portability; standardized
  2-line SPDX headers across `src/context_lift/`, added `Homepage` to `NOTICE`,
  added subtle repository attribution links to generated artifacts, and added
  cross-platform, stdlib-wheel, and package checks to CI and release workflows.

## [0.3.0] - 2026-12-04

Context CI release on PyPI: <https://pypi.org/project/contextlift/0.3.0/>

### Added

- **Multi-warehouse fail-closed executors (beta)**: `PostgresExecutor`,
  `SnowflakeExecutor`, and `DatabricksExecutor` behind optional extras
  (`[postgres]`, `[snowflake]`, `[databricks]`), all enforcing `read_only_violation`,
  timeout bounds, row caps, and `--db-role` caller role scoping across `lint`,
  `gate`, `score`, `round`, `ablate`, `climb`, `triage`, and `ingest-failures`.
- **Zero-dependency HTTP runners and Pareto telemetry**: pure-stdlib
  `openai:<model>` (including OpenAI-compatible `--base-url` servers such as
  Ollama and vLLM) and `anthropic:<model>` runners with SSRF metadata/private-IP
  blocking (`--allow-private-endpoint` opt-in), multi-turn clarification
  (`--max-turns`, `--clarifier-cmd`), and Pareto efficiency deltas in `ablate`,
  `bundle`, and `pr-summary`.
- **Multi-layer semantic readers and Cross-Layer Conflict Radar**: `dbt`
  (`schema.yml`, MetricFlow YAML, `target/manifest.json`), Snowflake Semantic
  Views, Apache Ossie, and LookML readers wired into zero-LLM `lint` cross-layer
  metric and enum contradiction checks.
- **GitHub Action, pre-commit hooks, merge policy, attestations, and OTel**:
  composite `action.yml`, reusable `.github/workflows/contextlift-pr-gate.yml`,
  `.pre-commit-hooks.yaml` (`contextlift-lint`, `contextlift-gate`,
  `contextlift-scan`), declarative `policy:` merge gates in `contextlift.yaml`,
  hash-chained HMAC-SHA256 `attestation.json` (`verify-attestation`,
  `seal_metadata`), and zero-SDK OpenTelemetry JSON export (`export-otel`).
- **Control-plane and bootstrap verbs**: `init` (auto-detecting local
  DuckDB/SQLite, `--dbt`, and `--sql-dir` with read-only schema introspection
  into starter `spec/schema/*.json`), `ingest-failures` (PII-redacted JSONL to
  Steward `review.csv`), bidirectional `compile` (`ossie`, `snowflake-yaml`,
  `dbt-yaml` with honest statistical certification vs HMAC integrity headers),
  zero-dependency local stdio `serve-mcp` (6 tools including live spec-hash and
  arm-binding verification via `get_attestation_status`), and curate-only
  `suggest`.
- **Brand visuals, poster README, rebuilt docs, and multi-page Docs Site**:
  frameless animated `wordmark-{dark,light}.svg` and `verdicts-{dark,light}.svg`
  (SVG 1.1 `<path pathLength="1">` compatible), pure-stdlib Hatchling PyPI README
  image rewriter (`scripts/hatch_pypi_readme.py`), 11 focused user-facing docs
  pages (archiving long-form monographs in `docs/research/`), and a pure-stdlib
  multi-page GitHub Pages Docs Site (`scripts/build_site.py`).

## [0.2.1] - 2026-12-03

Polish release on PyPI: <https://pypi.org/project/contextlift/0.2.1/>

### Fixed

- `DuckDBExecutor` reuses a thread-local cursor over a lazily initialized,
  per-path serialized read-only sandbox connection, speeding up single-worker
  execution by more than 20x and eliminating concurrent same-file `LocalFileSystem`
  initialization races on DuckDB 2.0.1 while keeping fail-closed lockdown and
  timeout eviction intact.
- `review --html` Steward contracts extract `JOIN ... ON` constant and SCD-2
  date-as-of join predicates, expand multi-CTE formulas inline without truncating
  steps, preserve arithmetic parentheses inside `*`/`/`, surface inner grouping
  entities on single-CTE counts, format IEEE-754 float tails cleanly in previews,
  show semantic human decision badges on rejections, and fail closed with a clear
  warning when `--domain` matches zero rows.
- `pr-summary` preserves `filename:line` across repeated normalization passes
  (passing `--context` filenames through `attribute --json`), deduplicates
  `Referenced Schema` tokens case-insensitively without prose words, formats
  Conflict Radar SQL comparisons cleanly inside backticks, and eliminates literal
  `domain 'domain'` labels (also fixed in `lint.load_domain_spec`).
- `attribute` stops blaming unrelated metric rules via shared lookup tables or
  `company_code`, stops extracting dotted prose tokens, and matches negative
  phrase polarity (`non-carcinogenic`, `not active`, `exclude ...`).
- `verdict.html` surfaces headline reserved/holdout rate and lift directly on
  Band 1, aligns Band 1 Safety with reserved holdout regressions (`MIXED` or
  `REGRESSION` instead of green `SAFE`), suppresses false standalone-ablate
  warnings on `round`-populated workspaces, omits synthetic `LATEST_GA_MODEL` on
  offline/CSV/DuckDB/SQLite runs, and shows rule filenames with overlap notes.
- `compare` keeps exact `int` IDs and `Decimal` currency cents strict while
  allowing benign IEEE-754 float drift; `gate` handles positional tuple/list rows
  safely alongside dict rows.
- `leakage` flattens single-use CTE wrappers (including `FROM cte JOIN ...`) and
  normalizes single-value `IN (...)` to `=`, keeping 0 prefix false positives.

### Added

- Top-level `contextlift --version` / `-V`, `generate --checkpoint PATH`,
  unambiguous `attribute --without` / `--with` aliases, an interactive TTY warning
  when running without `--budget`, and automatic GitHub Release creation in
  `.github/workflows/release.yml` on `v*` tags.

## [0.2.0] - 2026-12-03

Published on PyPI: <https://pypi.org/project/contextlift/0.2.0/>

### Changed

- The paired lift interval is the score interval (Tango, with a continuity
  correction) instead of the unadjusted Wald interval, which covered well
  under 95% at the sizes this tool sees. Every published interval was
  recomputed from the same counts; no count, p-value or ruling changed.
- With repeated runs, the lift is the question-level mean of per-question
  differences, and its interval, p-value and verdict come from the same
  differences, so they cannot disagree in sign.
- A prediction that exceeds the row cap while the answer key does not is
  graded wrong (`PRED_ROW_CAP_EXCEEDED`); only a capped answer key is
  excluded (`ROW_CAP_HIT`).
- OVERFIT needs a working-set gain: a context that made both halves worse is
  a regression, never a fit. `climb` and `classes` adjust their p-values with
  Holm-Bonferroni.
- Every command accepts `--json`; `--workspace` goes before or after the
  command name; a `contextlift.yaml` supplies defaults; the CLI handlers moved
  into `src/context_lift/commands/`.

### Added

- `round` lints its spec first and refuses on a hard refusal unless
  `--allow-lint-refusals` records a waiver. `lint --db` checks quoted enum
  literals against live values, `--domain` scopes a multi-domain spec repo,
  and the Conflict Radar names contradicting definitions.
- `round` and `ablate` refuse an arm that reproduces the answer key on every
  question, and compare the control arm against an earlier run (the model
  canary, `--canary-baseline`).
- `review --html` writes a Business Steward review pack and
  `review --import-decisions` reads the steward's decisions back as
  person-reviewed rows; `review --agreement` counts only rows a person
  decided.
- `pr-summary` turns a run's saved outputs into one pull-request comment.
- `verdict.html` reads in three bands: a summary without test names, a
  steward view, and folded engineer forensics.
- DuckDB is a first-class database (`duckdb://FILE` or a bare `.duckdb`).

## [0.1.0] - 2026-11-13

First release on PyPI: <https://pypi.org/project/contextlift/>

### Added

- Published to PyPI, so `uvx contextlift demo` runs the whole loop with
  nothing installed and no clone. `make check-wheel` builds the wheel and runs
  that demo from a clean virtual environment outside the checkout, which is
  what the release workflow checks before it publishes anything.
- `project.urls` and trove classifiers in `pyproject.toml`, so the PyPI page
  links back to the repo, the quickstart, the changelog and the issue tracker.

Published by `.github/workflows/release.yml` from tag `v0.1.0`, through PyPI
Trusted Publishing, so no API token exists for this project.

[kac]: https://keepachangelog.com/en/1.1.0/
[semver]: https://semver.org/spec/v2.0.0.html
