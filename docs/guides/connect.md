# Warehouses, agents, semantic layers, and MCP

`contextlift` decouples SQL execution (`--db`), SQL generation (`--runner`), and semantic layers (`--spec`, `--dbt`, `--snowflake-semantic`, `--ossie`, `--lookml`). Mix any supported warehouse, agent, and semantic source in one pipeline.

## Warehouses (`--db`)

Every built-in executor runs `read_only_violation()` before execution, enforces statement timeouts (`--timeout`, default `60` s) and row caps (`--row-cap`, default `10000`), and blocks DDL/DML, stacked statements, data-changing CTEs, and filesystem/exfiltration functions.

| Warehouse | Install extra | `--db` URI shape | `--db-role` enforcement | Status |
|:--|:--|:--|:--|:--|
| SQLite | core (0 deps) | `warehouse.sqlite` or `sqlite:///warehouse.sqlite` | n/a (read-only file URI) | GA |
| DuckDB | `contextlift[duckdb]` | `warehouse.duckdb` or `duckdb://warehouse.duckdb` | n/a (`read_only=True`, locked FS) | GA |
| BigQuery | `contextlift[bigquery]` | `bq://BILLING_PROJECT[/DATA_PROJECT.DATASET]` | Refused (use IAM principal) | GA |
| PostgreSQL | `contextlift[postgres]` | `postgresql://ro_user@host:5432/db` | Enforced (`SET LOCAL ROLE`) | Experimental (mock-tested) |
| Snowflake | `contextlift[snowflake]` | `snowflake://svc_user@account/db/schema?warehouse=WH&authenticator=externalbrowser` | Enforced (`role=` connection param) | Experimental (mock-tested) |
| Databricks | `contextlift[databricks]` | `databricks://host/sql/1.0/warehouses/<id>?catalog=<cat>&schema=<sch>` (pass token via `DATABRICKS_TOKEN` or OAuth M2M env vars) | Refused (use scoped SP/PAT) | Experimental (mock-tested) |

Note: `PostgresExecutor`, `SnowflakeExecutor`, and `DatabricksExecutor` are currently verified offline against mocked drivers only (zero live cloud runs are committed yet). Pass credentials via environment variables (`PGPASSWORD`, `SNOWFLAKE_PRIVATE_KEY_PATH` / `SNOWFLAKE_TOKEN`, `DATABRICKS_CLIENT_ID` + `DATABRICKS_CLIENT_SECRET` or `DATABRICKS_TOKEN`) rather than embedding secrets in `--db` URIs. `PostgresExecutor` uses PgBouncer-safe `BEGIN TRANSACTION READ ONLY` + `SET LOCAL statement_timeout` + `SET LOCAL ROLE` with server-side named cursor streaming.

### Role scoping (`--db-role`)

Pass `--db-role ROLE` on Postgres (`SET TRANSACTION READ ONLY` + `SET LOCAL ROLE`) or Snowflake (`role=` on connect):

```sh
contextlift lint --spec spec/ --db "postgresql://ro@db.internal:5432/analytics" --db-role finance_ro
contextlift round --db "snowflake://svc@acct/PROD/FINANCE?warehouse=EVAL_WH" --db-role ANALYST_RO ...
```

BigQuery and Databricks do not support SQL session role switching from a client driver, so both executors fail closed with a clear error if `--db-role` is passed instead of silently ignoring it. On BigQuery, run `gate --estimate-only` (or `round --dry-run`) before paid scoring, keep `--max-bytes` capped (default `1 GB`), authenticate via GCP Application Default Credentials (`gcloud auth application-default login`), and see [IAM roles per command](../security.md#iam-per-command-google-cloud). To introspect BigQuery schemas into `spec/schema/`, run `contextlift spec-schema --project BILLING_PROJECT --tables DATA_PROJECT.DATASET.TABLE --out spec/schema/`.

## Agent runners (`--runner`)

### OpenAI, Anthropic, Gemini, Ollama, and vLLM

Direct HTTP runners require zero third-party LLM SDKs:

```sh
# OpenAI (OPENAI_API_KEY), Anthropic (ANTHROPIC_API_KEY), Gemini (GEMINI_API_KEY)
contextlift round --runner openai:gpt-4.1 --budget 5 --out round.json
contextlift round --runner anthropic:claude-sonnet-4-5 --budget 5 --out round.json
contextlift round --runner gemini --model gemini-2.5-flash --budget 5 --out round.json

# Local Ollama or vLLM (loopback hosts localhost, 127.0.0.1, ::1 allowed by default)
contextlift round --runner openai:qwen2.5-coder:32b --base-url http://localhost:11434/v1 --budget 1 --out round.json
```

For SSRF defense, remote endpoints require `https://` by default, and HTTP 3xx redirects, cloud metadata hosts (`169.254.0.0/16`, `metadata.google.internal`), IPv6 link-local (`fe80::/10`), `0.0.0.0`, non-canonical IP encodings, and non-loopback RFC1918 IPs (including DNS-resolved private IPs) are blocked by default. Opt in explicitly with `--allow-private-endpoint` only for a trusted internal VPC proxy. Azure OpenAI (`AZURE_OPENAI_API_KEY` + `?api-version=...`), OpenAI reasoning models (`o1`, `o3`, `o4`, `gpt-5`), and corporate TLS root CAs (`SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE`) are supported out of the box.

### Your own CLI agent (`--runner command`) and multi-turn clarification

Evaluate any external agent script via `subprocess.run(..., shell=False)` with a scrubbed subprocess environment (secrets are stripped by default; forward specific variables explicitly with `--pass-env VAR`):

```sh
contextlift round \
  --runner command \
  --command "python3 my_agent.py" \
  --usd-per-call 0.01 \
  --max-turns 3 \
  --clarifier-cmd "python3 clarifier.py" \
  --budget 5 --out round.json
```

For security, `runner.command` and `clarifier_cmd` inside a repo's `contextlift.yaml` are refused unless you pass `--trust-config`. Rounds record accuracy alongside turns, latency (`latency_delta_ms`), refusal rate, and cost telemetry in `round.json`, `verdict.html`, and `pr-summary`.

### Offline CSV replay ($0) and Google Cloud Conversational Analytics

Already have baseline and candidate predictions? Score both CSVs (`id,pred_sql` or `id,question,gold_sql,pred_sql`) offline with zero LLM calls (pass `--target-lift 50` for ~30-question pilots, and `--positive-control` for intentional gold-SQL replay sanity checks):

```sh
contextlift round --db warehouse.duckdb --spec spec/ --golds golds.csv \
  --predictions-control arms/baseline.csv --predictions-treatment arms/candidate.csv \
  --target-lift 50 --yes --out round.json --attestation-out .contextlift/attestation.json
```

For Google Cloud Conversational Analytics, install `contextlift[bigquery,ca]` and pass `--runner ca-api --project BILLING_PROJECT` (and use `contextlift spec-push` or `contextlift catalog-push` to push verified context to Knowledge Catalog).

## Semantic layers, Conflict Radar, and compilation

Pass your Markdown `spec/` alongside any combination of dbt (`--dbt`), Snowflake Semantic Views (`--snowflake-semantic`), Apache Ossie (`--ossie`), and LookML (`--lookml`) to catch cross-layer metric and enum disagreements at `$0`:

```sh
contextlift lint \
  --spec spec/ \
  --dbt dbt_project/ \
  --snowflake-semantic semantic_views/finance.yaml \
  --ossie models/ossie.yaml \
  --lookml looker_repo/ \
  --db warehouse.duckdb
```

| Layer | Flag | Files read | Extra required |
|:--|:--|:--|:--|
| Markdown spec | `--spec DIR` | `rules/*.md`, `schema/`, `authored/`, `vocabulary/`, `examples/`, `relationships.yaml` | core (`.json`) or `[yaml]` |
| dbt | `--dbt PATH` | `dbt_project.yml` dir, `schema.yml` / MetricFlow YAML, and `target/manifest.json` | `[yaml]` (or core for `manifest.json`) |
| Snowflake Semantic View | `--snowflake-semantic PATH` | Semantic View YAML or JSON (`tables`, `metrics`, `relationships`, `verified_queries`) | `[yaml]` (or core for `.json`) |
| Apache Ossie | `--ossie PATH` | Ossie semantic model YAML or JSON | `[yaml]` (or core for `.json`) |
| LookML | `--lookml PATH` | LookML project directory (`*.model.lkml`, `*.view.lkml`, `*.explore.lkml`) | `[lookml]` |

**Reconciling cross-layer conflicts:** Conflict Radar compares normalized metric expressions and filters across every semantic layer you pass to `lint`. Resolve a reported conflict by keeping one authoritative layer for that metric (removing the duplicate definition from secondary layers) or by matching the SQL expression and filter text across layers, then re-run `lint` until it exits `0`.

Compile proven specs back into downstream semantic layers with honest certification headers (`--sign-key` / `CONTEXTLIFT_SIGN_KEY` required for signed certification; pass `--require-signature` to fail closed):

```sh
contextlift compile --spec spec/ --target snowflake-yaml --attestation .contextlift/attestation.json --out semantic_views/finance.yaml
contextlift compile --spec spec/ --target dbt-yaml --attestation .contextlift/attestation.json --out models/metrics.yml
contextlift compile --spec spec/ --target ossie --attestation .contextlift/attestation.json --out semantic_model.yaml
```

## Serving certified context over MCP (`serve-mcp`)

Run the zero-dependency JSON-RPC 2.0 stdio server (no listening network port) exposing six tools: `search_schema`, `get_metric`, `get_join_path`, `list_rules`, `lookup_verified_example`, and `get_attestation_status`. Pass `--require-signature`, `--require-certified`, and optional `--max-age-seconds` in production so unverified, stale, or modified specs fail closed at startup (use `CONTEXTLIFT_VERIFY_KEYS="k2=...,k1=..."` for zero-downtime key rotation).

### Claude Code (`.mcp.json`)

```json
{
  "mcpServers": {
    "contextlift": {
      "command": "contextlift",
      "args": ["serve-mcp", "--spec", "spec/", "--attestation", ".contextlift/attestation.json", "--require-signature"],
      "env": {
        "CONTEXTLIFT_SIGN_KEY": "${CONTEXTLIFT_SIGN_KEY}"
      }
    }
  }
}
```

### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "contextlift": {
      "command": "contextlift",
      "args": ["serve-mcp", "--spec", "spec/", "--attestation", ".contextlift/attestation.json", "--require-signature"],
      "env": {
        "CONTEXTLIFT_SIGN_KEY": "${CONTEXTLIFT_SIGN_KEY}"
      }
    }
  }
}
```

Need a custom database driver or Python agent? See [Extending contextlift](extending.md).
