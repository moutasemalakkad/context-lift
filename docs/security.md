# Security and data handling

Written for a security reviewer who has not read the source. Every claim names the function or constant that implements it, and `tests/test_security_doc.py` fails if any cited symbol stops existing.

## Summary

| Question | Answer |
|:--|:--|
| Does `contextlift` write to your warehouse? | **No.** Every SQL statement runs through `read_only_violation` before execution across all executors. |
| Can predicted SQL read local files off disk? | **No.** Filesystem reader functions are refused by name, and `DuckDBExecutor` enforces `disabled_filesystems='LocalFileSystem'` plus `lock_configuration=true`. |
| Does data leave your network? | **Only to the warehouse and model endpoint you configure.** There is zero telemetry, analytics, or phone-home. |
| Does the optional LLM judge send raw result rows? | **No, not by default.** `judge.py` sets `allow_rows=False` unless you opt in explicitly with `--judge-allow-rows`. |
| Where are artifacts stored? | Locally under `--workspace` (with `0o600` permissions on caches and ledgers, plus `--hash-only-cache` to keep raw rows off disk). |
| What is written into Knowledge Catalog? | Allowlisted hashes, timestamp, runner/model metadata, and gate outcomes only. No questions, SQL, or rows. |
| Does `serve-mcp` open a network port? | **No.** `CertifiedContextMCPServer` communicates strictly over local stdio JSON-RPC 2.0. |

## Three data channels

1. **Your warehouse (`executor.py`).** `read_only_violation` runs before every query in `SQLiteExecutor`, `DuckDBExecutor`, `BigQueryExecutor`, `PostgresExecutor`, `SnowflakeExecutor`, and `DatabricksExecutor`. It strips comments, masks string literals first (so semicolons inside quoted values do not false-trigger), and rejects anything other than a single `SELECT` or `WITH` statement, any write keyword (including inside data-changing CTEs like `WITH t AS (DELETE ...)`), and external escape functions (`EXTERNAL_QUERY`, `COPY`, `PUT`, `GET`, `CALL`, and DuckDB filesystem functions such as `read_text`, `read_csv`, `read_parquet`, `read_blob`, `read_json`). `DuckDBExecutor` additionally opens `read_only=True`, sets `disabled_filesystems='LocalFileSystem'`, and locks configuration. Pass `--db-role` to enforce read-only role scoping (`SET LOCAL ROLE` on Postgres, `role=` on Snowflake, caller role metadata on Databricks and BigQuery).
2. **Your model service (`runners/`).** Sends table/column descriptions, authored rules, terms, worked examples, joins, and question text (for Google Cloud Conversational Analytics, assembled by `build_inline_context` in `runners/ca_api.py`).
   - **SSRF guard (`_validate_base_url` in `runners/openai_compat.py`)**: blocks cloud metadata (`169.254.0.0/16`, `metadata.google.internal`), IPv6 link-local (`fe80::/10`), `0.0.0.0`, and non-loopback RFC1918 private IPs by default while allowing loopback (`localhost`, `127.0.0.1`, `::1`) for local Ollama/vLLM. Pass `--allow-private-endpoint` only for trusted internal VPC proxies.
   - **Command runners (`backends.py`)**: `--backend command` / `--runner command` splits argv with `shlex.split` and invokes `subprocess.run(..., shell=False)` (never `shell=True`).
   - **LLM judge (`judge.py`)**: defaults to `allow_rows=False` (sending only SQL, row counts, and column types/names). Raw sample rows are sent only with `--judge-allow-rows`.
3. **Explicit export (`contextlift share`).** Allowlist-first export in `share.py` followed by Unicode NFC case-folded leak scanning (`find_leaks`) that refuses the export if any customer identifier appears.

## Spend controls and confirmation gates

- **Forbidden projects**: `CONTEXTLIFT_FORBIDDEN_PROJECTS` (checked by `refuse_forbidden_project` in `backends.py`) blocks billing against matching project prefixes before any call runs.
- **Interactive confirmation**: `confirm_paid` and `confirm_holdout_read` (`confirm.py`) prompt via `ask_tty`, which opens `/dev/tty` directly (separate `O_RDONLY`/`O_WRONLY` descriptors) so piped stdin (`echo RUN | contextlift ...`) and non-PTY shells cannot approve paid runs or second holdout reads. Zero, negative, `NaN`, and infinite `--budget` values are refused; explicit `$0.00` offline replays run without prompts.
- **CI approval tokens**: non-interactive pipelines can set `CONTEXTLIFT_APPROVAL_SECRET` (HMAC-SHA256 bound to `paid:<budget>` or `holdout:<workspace>`) or `CONTEXTLIFT_APPROVAL_EXPECTED` paired with `CONTEXTLIFT_APPROVAL_TOKEN`. When configured, `--yes` alone cannot bypass verification, and tokens are never written to manifests.
- **Static report safety**: `verdict.html` (`bundle.py`) contains zero `<script>` tags and zero inline event handlers (`onclick`, `javascript:`, `onerror`, `onload`).

## Knowledge Catalog provenance allowlist (`provenance.py`)

When running `contextlift catalog-push`, the provenance aspect is readable by any `catalogViewer` and by agents through `MCP`. Every field written by `Provenance` today:

`arm_control_hash`, `arm_treatment_hash`, `gates`, `k_repeats`, `measured_at`, `model_alias`, `overview_hash`, `queries_hash`, `round_id`, `runner`, `served_state`.

Three controls bound that payload:

- `ALLOWED_KEYS` allows exactly `19` keys and drops anything else. It also permits `table_lift_pp`, `table_ci_low_pp`, `table_ci_high_pp`, `regressions`, `recall_misses`, `terms_hash`, `question_set_hash`, and `schema_hash` (none of which are set by `Provenance` today, but the allowlist is the real future bound).
- `MAX_STRING` is `80` characters to keep free-form prose, SQL, and questions out of catalog aspects.
- `check_payload` recursively inspects nested mappings/lists and refuses oversized values rather than truncating.

## Workspace hygiene, PII redaction, and secret scanning

- `protect_runs_from_git` (`workspace.py`) writes `*` to `runs/.gitignore`; fresh workspaces get a root `.gitignore` (`WORKSPACE_GITIGNORE`), and `git_exposure_warning` warns when an existing repo `.gitignore` leaves `index.json` or `contextlift.json` exposed.
- Sensitive caches (`cache/golds.json`), checkpoints, and the atomic `fcntl.flock` holdout ledger (`holdout_ledger.json`) are created with POSIX `0o600` permissions. Pass `--hash-only-cache` to store canonical result SHA-256 digests instead of raw query rows.
- `ingest-failures` scrubs emails, SSNs, phone numbers, card numbers, and bearer tokens before writing `review.csv`.
- Spreadsheet CSV exports apply `csv_safe_cell` (`csv_safe.py`) to neutralize Excel/Calc formula prefixes (`=`, `+`, `-`, `@`, `\t`, `\r`, `\n`).
- `contextlift scan` (`secret_scan.py`) scans staged diffs, commit ranges, full history, or all tracked files (via NUL-delimited `git ls-files -z` so paths with spaces or Unicode are never skipped).
- `attestation.json` (`attest.py`) provides deterministic hash chaining and symmetric HMAC-SHA256 integrity seals (with CI `signer` and `ci_run_url` metadata when run in GitHub Actions), not asymmetric PKI or hardware-backed signing.

## Limits. What this does not do

- **It does not sandbox the model service.** Table names, column descriptions, rules, and questions reach the model endpoint you configure; evaluating an agent requires talking to it.
- **It does not encrypt the workspace at rest.** It applies `0o600` permissions and offers `--hash-only-cache`, relying on your OS disk encryption beyond that.
- **`/dev/tty` does not stop a local process that can allocate a PTY.** It stops piped stdin and non-PTY subshells, but a local agent allowed to spawn a PTY can write `RUN`. Enforce hard limits with `--budget`, `CONTEXTLIFT_APPROVAL_SECRET`, and cloud billing quotas.
- **`--yes` is a real bypass.** It requires a positive finite `--budget` and is recorded as `waived` with argv in the manifest, and it remains a bypass unless `CONTEXTLIFT_APPROVAL_SECRET` is configured.
- **The read-only rail is a text check, not a database privilege.** Pair `read_only_violation` with a least-privilege read-only `--db-role` and database user.
- **Beta cloud connectors (`PostgresExecutor`, `SnowflakeExecutor`, `DatabricksExecutor`).** Verified offline with fail-closed SQL rails and mocked drivers; pair with a read-only database role in production.
- **No third-party audit.** Nobody outside this project has completed an independent formal security audit.

## IAM, per command (Google Cloud)

Derived from the client calls each command makes. **Not yet verified against a live estate for every row**: rows marked `verified` ran on a real project; rows marked `derived` come from code inspection. Run `contextlift doctor --explain` to decode live refusals (including VPC Service Controls perimeter blocks).

| Command | Required roles | Status |
|:--|:--|:--|
| `demo`, `doctor` | None | verified |
| `gate`, `score`, `round` on `bq://` | `roles/bigquery.jobUser` (billing), `roles/bigquery.dataViewer` (datasets) | verified |
| `log` | `roles/bigquery.resourceViewer` | verified |
| `round` (`ca-api`) | `roles/geminidataanalytics.dataAgentUser` + BigQuery roles above | verified |
| `catalog-pull`, `catalog-list` | `roles/dataplex.catalogViewer` | verified |
| `catalog-push`, `catalog-rollback` | `roles/dataplex.catalogEditor`, `roles/dataplex.aspectTypeOwner` (once) | derived |
| `sentinel` | `catalog-push` + `ca-api` roles | derived |
| `eval-room` | `roles/bigquery.dataEditor` on the evaluation project only | derived |
