# Security

## Supported versions

| Version | Supported |
|:--|:--|
| `0.4.x` (`contextlift`) | Yes |
| `0.1.x` (`pytest-sql-eval`) | Yes |
| `< 0.4.0` | No (upgrade to `0.4.x`) |

## Reporting

Report privately through GitHub's **Report a vulnerability** button on the
Security tab of this repository. That opens a private advisory only the
maintainers can read.

Please do not open a public issue for a vulnerability. If the button is
unavailable to you, open a normal issue saying only *"security report, please
contact me"* with no details, and someone will find a private channel.

Expect a first reply within a week. Coordinated disclosure is preferred: please
allow 90 days for a fix and release before public disclosure. This is a small
project; there is no paid on-call and pretending otherwise would set an
expectation it cannot meet.

## What is in scope

This tool runs SQL written by a language model against a warehouse you point
it at. Most of its security surface is about keeping that contained.

**The read-only rail (`executor.py`, `pytest-sql-eval`).** `read_only_violation`
lexes each statement with dialect-aware rules (stripping comments and string
literals before keyword matching, including Postgres `$$` dollar quotes and
nested block comments, Snowflake `//` comments, and Databricks raw strings) and
refuses any statement that writes or changes schema: `INSERT`, `UPDATE`,
`DELETE`, `DROP`, `ALTER`, `CREATE`, `MERGE`, `GRANT`, `REVOKE`, `ATTACH`,
`DETACH`, `VACUUM`, `PRAGMA`, and `TRUNCATE`/`REPLACE` when used as statements
rather than as functions. Keywords are refused anywhere outside strings and
comments, including data-changing CTEs such as `WITH t AS (DELETE ...)`, stacked
statements, and `SHOW ALL` on Postgres. **A way past this rail is a
vulnerability.**

**Calls that leave the engine or read local files.** `EXTERNAL_QUERY`, `COPY`,
`PUT`, `GET`, `CALL`, `AI.*`, remote `ML.*`, DuckDB `read_*`/`query`/`getenv`,
Postgres `pg_ls_dir`/`query_to_xml`, Snowflake `@stage`/`get_presigned_url`, and
Databricks `java_method`/`secret` file-read paths are refused. A way to make the
tool issue one of these is a vulnerability.

**Attestation integrity, `compile`, and `serve-mcp`.** `attest.py` seals
evaluation verdicts with canonical JSON hashing and HMAC-SHA256 signatures
(`CONTEXTLIFT_SIGN_KEY`, keyring rotation via `CONTEXTLIFT_VERIFY_KEYS`, and
optional freshness via `--max-age-seconds`). `serve-mcp` communicates strictly
over stdio JSON-RPC 2.0 with payload caps and fails closed under
`--require-signature` / `--require-certified`. A way to forge an attestation,
bypass signature or spec-hash checks, or trigger unsafe file/command execution
via MCP or `contextlift.yaml` (`--trust-config`) is a vulnerability.

**SSRF and subprocess isolation.** Direct HTTP runners (`runners/openai_compat.py`)
block HTTP redirects, cloud metadata hosts, link-local addresses, and private
IPs by default. Command runners scrub API and signing secrets from subprocess
environments unless forwarded with `--pass-env`. A bypass of `_validate_base_url`
or secret scrubbing is a vulnerability.

**`share`'s allowlist.** `share` exists to hand someone a run without handing
them your data. A field reaching a shared artifact that the allowlist does not
name is a vulnerability.

**`scan`.** `contextlift scan` / `make scan` refuses commits or tracked files
carrying secrets or customer strings. A pattern that should match and does not
is a defect worth reporting privately, because the failure is silent by
construction.

**Credential handling.** The tool should never print a token, an API key, a
database password, or a full credential path into stdout, stderr, manifests,
JUnit XML, SARIF, or attestations. If you can make it do so, that is a report.

## What is out of scope

- The warehouse's own permissions. Point the tool at a role that can only read
  what you are willing to have read; the read-only rail is a second line, not
  the first.
- Cost. A query that scans more than you expected is a billing surprise, not a
  vulnerability. `round --cost` and `gate --estimate-only` exist for that.
- A model writing wrong SQL. That is the thing this tool measures.
- Denial of service against your own warehouse by running a large gold set.

## Handling your data

Nothing is sent anywhere except the model endpoint and the warehouse you
configure. There is no telemetry, no usage beacon and no crash reporter.

Evidence files under `docs/evidence/` are committed on purpose and are scrubbed
of project identifiers before they are written; a test asserts no committed
evidence file names a project or a customer.
