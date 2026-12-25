# Security and data handling

Written for a security reviewer who has not read the source. Every claim names the function or constant that implements it, and `tests/test_security_doc.py` fails if any cited symbol stops existing.

## Summary

| Question | Answer |
|:--|:--|
| Does `contextlift` write to your warehouse? | **No.** Every SQL statement runs through `read_only_violation` before execution across all executors. |
| Can predicted SQL read local files off disk? | **No.** Filesystem reader functions are refused by name, and `DuckDBExecutor` enforces `disabled_filesystems='LocalFileSystem'` plus `lock_configuration=true`. |
| Does data leave your network? | **Only to the warehouse and model endpoint you configure.** Zero telemetry, analytics, or phone-home. |
| Does the optional LLM judge send raw result rows? | **No, not by default.** `judge.py` sets `allow_rows=False` unless `--judge-allow-rows` is passed. |
| Can a repo's `contextlift.yaml` run shell commands? | **No, not by default.** `runner.command` and `clarifier_cmd` from config files are refused without `--trust-config`, and subprocess environments strip secrets unless forwarded with `--pass-env`. |
| Does `serve-mcp` open a network port? | **No.** `CertifiedContextMCPServer` communicates strictly over local stdio JSON-RPC 2.0 with a 10 MiB payload ceiling. |

## Three data channels

1. **Your warehouse (`executor.py`).** `read_only_violation` runs before every query in `SQLiteExecutor`, `DuckDBExecutor`, `BigQueryExecutor`, `PostgresExecutor`, `SnowflakeExecutor`, and `DatabricksExecutor`. It strips comments, masks string literals first, and rejects non-SELECT statements, write keywords (including data-changing CTEs like `WITH t AS (DELETE ...)`), and exfiltration functions (`EXTERNAL_QUERY`, `COPY`, `PUT`, `GET`, `CALL`, Postgres `query_to_xml`/`pg_ls_dir`/`pg_settings`/`SHOW ALL`, Snowflake `@stage`/`get_presigned_url`, Databricks `java_method`/`secret`/`text.`/`binaryfile.`/`ai_*`, and DuckDB `read_text`/`read_csv`/`read_parquet`/`read_blob`/`read_json`). `DuckDBExecutor` connects `read_only=True`, sets `disabled_filesystems='LocalFileSystem'`, and locks configuration. `--db-role` is enforced on Postgres (`SET LOCAL ROLE`) and Snowflake (`role=`) and fails closed on BigQuery and Databricks.
2. **Your model service (`runners/`).** Sends table/column descriptions, authored rules, terms, worked examples, joins, and question text (for Google Cloud Conversational Analytics, assembled by `build_inline_context` in `runners/ca_api.py`).
   - **SSRF guard (`_validate_base_url` in `runners/openai_compat.py`)**: blocks HTTP 3xx redirects, cloud metadata (`169.254.0.0/16`, `metadata.google.internal`), IPv6 link-local (`fe80::/10`), `0.0.0.0`, non-canonical IP literals, and non-loopback RFC1918 private IPs (including DNS-resolved private IPs) by default while allowing loopback (`localhost`, `127.0.0.1`, `::1`). Pass `--allow-private-endpoint` only for trusted internal VPC proxies.
   - **Command runners (`runners/command.py`, `backends.py`)**: split argv with `shlex.split`, execute with `shell=False`, scrub API/cloud/signing env secrets via `safe_subprocess_env()` unless explicitly listed in `--pass-env`, and refuse commands loaded from `contextlift.yaml` unless `--trust-config` is passed.
   - **LLM judge (`judge.py`)**: defaults to `allow_rows=False`; raw sample rows are sent only with `--judge-allow-rows`.
3. **Explicit export (`contextlift share`).** Allowlist-first export in `share.py` followed by Unicode NFC case-folded leak scanning (`find_leaks`) that refuses the export if any customer identifier survives.

## Spend controls, attestations, and workspace hygiene

- **Forbidden projects**: `CONTEXTLIFT_FORBIDDEN_PROJECTS` (checked by `refuse_forbidden_project` in `backends.py`) blocks billing against matching project prefixes before any call runs.
- **Interactive confirmation**: `confirm_paid` and `confirm_holdout_read` (`confirm.py`) prompt via `ask_tty` directly on `/dev/tty` so piped stdin cannot approve paid runs or second holdout reads. Zero, negative, `NaN`, and infinite `--budget` values are refused. Non-interactive CI can use `CONTEXTLIFT_APPROVAL_SECRET` (HMAC-SHA256) or `CONTEXTLIFT_APPROVAL_EXPECTED` + `CONTEXTLIFT_APPROVAL_TOKEN`.
- **Fail-closed attestations, key rotation, and freshness (`attest.py`, `mcp_server.py`, `compiler.py`)**: `attestation.json` provides deterministic hash chaining and symmetric HMAC-SHA256 integrity seals (not asymmetric PKI). Key rotation is supported via `--key-id` when signing and `CONTEXTLIFT_VERIFY_KEYS="k2=...,k1=..."` when verifying; optional freshness enforcement uses `--max-age-seconds`. Verification fails closed when a key is configured for an unsigned file or missing for a signed file; certification (`certified: true`) requires a verified HMAC signature, unmodified `spec/`, `REAL GAIN`, and passing `policy:`.
- **TLS CA bundles and network posture**: direct HTTP runners (`runners/openai_compat.py`) require `https://` for non-loopback hosts by default, ignore ambient proxy environment variables unless opted in, and honor corporate root CAs via `SSL_CERT_FILE` or `REQUESTS_CA_BUNDLE`.
- **Workspace hygiene**: `protect_runs_from_git` (`workspace.py`) writes `*` to `runs/.gitignore`; fresh workspaces receive `WORKSPACE_GITIGNORE`, and `git_exposure_warning` warns when an existing repo `.gitignore` leaves `index.json` or `contextlift.json` exposed. Caches, manifests, JUnit/SARIF reports, and the atomic `FileLock` `holdout_ledger.json` are written atomically with `0o600` permissions; `--hash-only-cache` hashes both SQL keys and result rows.
- **PII redaction, CSV safety, secret scan, static HTML**: `ingest-failures` and Steward preview rendering scrub emails, SSNs, phones, Luhn-valid cards, JWTs, and bearer/API tokens; CSV exports apply NFKC-aware and Unicode-format-aware (`\ufeff`, zero-width) `csv_safe_cell`; `contextlift scan` (`secret_scan.py`, using NUL-delimited `git ls-files -z`) supports `--format sarif` and built-in secret patterns by default even without a custom pattern file; `verdict.html` (`bundle.py`) contains zero `<script>` tags and zero inline event handlers (`onclick`, `javascript:`, `onerror`, `onload`); Steward `--import-decisions` refuses rows whose `gold_sql` SHA-256 changed since approval.

## Limits. What this does not do

- **It does not sandbox the model service.** Table names, column descriptions, rules, and questions reach the model endpoint you configure; evaluating an agent requires talking to it.
- **It does not encrypt the workspace at rest.** It applies `0o600` permissions and offers `--hash-only-cache`, relying on your OS disk encryption beyond that.
- **`/dev/tty` does not stop a local process that can allocate a PTY.** It stops piped stdin and non-PTY subshells, but a local agent allowed to spawn a PTY can write `RUN`. Enforce hard limits with `--budget`, `CONTEXTLIFT_APPROVAL_SECRET`, and cloud billing quotas.
- **`--yes` is a real bypass.** It requires a positive finite `--budget` and is recorded as `waived` with argv in the manifest, and it remains a bypass unless `CONTEXTLIFT_APPROVAL_SECRET` is configured.
- **The read-only rail is a text check, not a database privilege.** Pair `read_only_violation` with a least-privilege read-only `--db-role` and database user.
- **Experimental cloud connectors (`PostgresExecutor`, `SnowflakeExecutor`, `DatabricksExecutor`).** Verified offline with fail-closed SQL rails and mocked drivers (not yet verified against live cloud accounts); pair with a read-only database role in production.
- **No third-party audit.** Nobody outside this project has completed an independent formal security audit.

## Appendix: Google Cloud Dataplex provenance and IAM

### Knowledge Catalog provenance allowlist (`provenance.py`)

When running `contextlift catalog-push`, the provenance aspect is readable by any `catalogViewer` and by agents through `MCP`. Every field written by `Provenance` today:

`arm_control_hash`, `arm_treatment_hash`, `gates`, `k_repeats`, `measured_at`, `model_alias`, `overview_hash`, `queries_hash`, `round_id`, `runner`, `served_state`.

- `ALLOWED_KEYS` allows exactly `19` keys and drops anything else, including reserved future keys `table_lift_pp`, `table_ci_low_pp`, `table_ci_high_pp`, `regressions`, `recall_misses`, `terms_hash`, `question_set_hash`, and `schema_hash`.
- `MAX_STRING` is `80` characters; `check_payload` recursively refuses oversized values rather than truncating.

### IAM, per command (Google Cloud)

Derived from client calls. **Not yet verified against a live estate for every row**: rows marked `verified` ran on a real project; rows marked `derived` come from code inspection. Run `contextlift doctor --explain` to decode live refusals (including VPC Service Controls perimeter blocks).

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

### Least-privilege warehouse setup (Postgres, Snowflake, Databricks)

Always pair `read_only_violation` with a read-only database principal:

- **PostgreSQL**: grant schema usage and read-only table access, plus role membership if using `--db-role` (`SET LOCAL ROLE`):
  `GRANT USAGE ON SCHEMA analytics TO eval_ro; GRANT SELECT ON ALL TABLES IN SCHEMA analytics TO eval_ro; GRANT eval_ro TO ci_login;`
- **Snowflake**: grant warehouse, database, schema usage, and table select to a dedicated read-only role (`--db-role EVAL_RO`), authenticated via key-pair (`SNOWFLAKE_PRIVATE_KEY_PATH`) or OAuth (`SNOWFLAKE_TOKEN`):
  `GRANT USAGE ON WAREHOUSE EVAL_WH TO ROLE EVAL_RO; GRANT USAGE ON DATABASE PROD TO ROLE EVAL_RO; GRANT USAGE ON SCHEMA PROD.ANALYTICS TO ROLE EVAL_RO; GRANT SELECT ON ALL TABLES IN SCHEMA PROD.ANALYTICS TO ROLE EVAL_RO;`
- **Databricks Unity Catalog**: grant read-only catalog, schema, and table access to a scoped service principal (`DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET`) or PAT (`DATABRICKS_TOKEN`):
  `GRANT USE CATALOG ON CATALOG prod TO eval_sp; GRANT USE SCHEMA ON SCHEMA prod.analytics TO eval_sp; GRANT SELECT ON SCHEMA prod.analytics TO eval_sp;`
