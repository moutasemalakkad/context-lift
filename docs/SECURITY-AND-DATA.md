# Security and data handling

Written for a security reviewer who has not read the source. Every claim names
the function or constant that implements it, so each one can be checked rather
than taken on trust. `tests/test_security_doc.py` fails if a symbol named here
stops existing.

Last reviewed 2026-12-02 against `main`.

## The short answer

| | |
|---|---|
| Does it write to your warehouse? | **No.** Every statement is checked read-only before it runs, in all three backends. |
| Can a query it runs read files off the machine? | **No.** Filesystem-reading functions are refused by name, and DuckDB connections additionally run with `disabled_filesystems='LocalFileSystem'`. Both are tested. |
| Does your data leave your cloud? | **Only to the model service you point it at**, and that is the same service your agent already uses. See "Three channels" below. |
| Does the LLM judge send raw result rows? | **No, not by default.** `judge.py` withholds raw cell values (`allow_rows=False`) unless you opt in explicitly with `--judge-allow-rows`. |
| Does it store your data anywhere? | On your machine, in the workspace directory (with `0o600` permissions on sensitive cache and ledger files, plus `--hash-only-cache` to store only result hashes). Nothing is uploaded. |
| What does it write into Knowledge Catalog? | Hashes, a timestamp, and a model name. No content. |
| Can an AI assistant driving it approve spending? | **Not over stdin or a non-PTY shell.** Confirmations read `/dev/tty`, not stdin. A local agent allowed to allocate a PTY is a documented limit, mitigated by `--budget` ceilings, `CONTEXTLIFT_APPROVAL_SECRET`, and IAM/billing controls. |
| What is the one thing to be careful about? | The workspace directory holds your questions, your SQL, and model answers about your data. Keep it out of git. See "The workspace is sensitive". |

## Three channels, and nothing else

Everything that crosses a boundary goes through one of these. There is no
telemetry, no phone-home, no analytics, and no update check.

**1. Your warehouse.** `SELECT` statements, run with your credentials.
`read_only_violation` (`executor.py`) is called before every execution in
`SQLiteExecutor`, `DuckDBExecutor`, and `BigQueryExecutor`. It strips comments,
masks string literals, then rejects anything that is not a single statement
starting with `SELECT` or `WITH`, anything holding a write keyword, and
anything calling out of the engine (`EXTERNAL_QUERY` is refused by name,
because the `DELETE` inside `EXTERNAL_QUERY('conn', 'DELETE FROM t')` is a
string here and a statement on the other database).

Literals are masked FIRST for a reason found in the field: a real gold
containing `WHERE outcome = "Investigation complete; no suspect identified"`
was rejected because the semicolon inside the quotes read as a second
statement.

**A query that reads the FILESYSTEM is refused too, and this needed a second
control.** DuckDB ships filesystem readers as ordinary table functions, so
`SELECT content FROM read_text('/etc/passwd')` starts with `SELECT`, names no
write keyword, and passed every check above. Against
`duckdb.connect(db, read_only=True)` it returns the file. `read_only=True`
protects the database *file* from writes and says nothing about reads
elsewhere on disk, which is not what the name suggests.

That matters here more than in most tools, because the SQL was written by a
**model**, from a prompt built out of business context that people author and
that `mine` also reads out of a query log. A sentence in that context is an
untrusted input with a filesystem behind it, and the answer lands in a CSV
somebody reads.

Two controls now, because either alone is insufficient:

- `read_only_violation` refuses `read_text`, `read_csv`, `read_parquet`,
  `read_blob`, `read_json`, `parquet_scan`, and the rest by name. A regex over
  SQL text will always miss a spelling, so this is not the control; it is the
  message, giving a person a reason instead of an engine error.
- `SET disabled_filesystems='LocalFileSystem'` on every read-only DuckDB
  connection. This one is authoritative: the engine refuses however the query
  is spelled. Verified that ordinary queries against attached tables still
  work.

`glob` is deliberately **not** in the name list. In DuckDB `glob('/etc/*')`
lists the filesystem; in SQLite `glob(X, Y)` is the function form of the GLOB
pattern operator and `SELECT glob('a*','abc')` returns 1. The text check is
shared by all three backends, so blocking the name would refuse valid SQLite
queries to close a DuckDB hole. The engine setting handles it where it is
real.

SQLite needs no equivalent: `ATTACH DATABASE` does not begin with `SELECT`, so
the first-keyword check already refuses it, and `readfile()` is a shell
function that the Python module does not expose.

**2. The model service.** Table names, column names, column descriptions, your
written rules, glossary terms, worked examples, join relationships, and the
question text. Assembled by `build_inline_context` (`runners/ca_api.py`).

Be clear about what this implies: **the agent executes queries against your
warehouse and sees result rows in order to answer.** That happens inside the
Conversational Analytics service, under your project and your credentials, and
it is what the agent you are evaluating already does. This tool keeps only the
`generatedSql` from the reply. It does not request, store, or score result
rows from the agent; it re-runs the SQL itself to score it.

**Optional LLM judge raw-row egress (`judge.py`).** When you opt into the
one-sided equivalence judge (`judge`, `build_judge_prompt`), raw query result
rows can contain customer PII or confidential values. By default,
`allow_rows=False` withholds all raw cell values and sends only the question,
gold and predicted SQL, row counts, and column name/type metadata. Raw sample
rows are sent to the judge model only when you explicitly pass
`--judge-allow-rows` (`allow_rows=True`). The judge prompt marks missing
requested columns as `NOT_EQUIVALENT` rather than excusing them, and judge
calls enforce `budget_usd` through thread-safe pre-call cost reservation in
`backends.py` (which reserves worst-case per-call cost under a lock before
starting an RPC and reconciles actual usage in `finally`).

**External command runners (`backends.py`).** When using `--backend command`,
`command_backend` splits the command string with `shlex.split` and invokes
`subprocess.run(..., shell=False)` (never `shell=True`), so shell
metacharacters cannot inject commands.

**3. `contextlift share`, and only when you run it.** The single sanctioned
export. See below.

## Credentials

Never read from a file this tool writes, never written to one, never printed,
and never included in a run manifest. It uses whatever your environment
already provides: Application Default Credentials, or a Cloud Run metadata
server.

`CONTEXTLIFT_FORBIDDEN_PROJECTS` takes a comma-separated list of project-id
prefixes. `refuse_forbidden_project` (`backends.py`) stops before anything is
billed to a match. `contextlift doctor` prints whether it is set, and says
plainly that an unset list refuses nothing.

## What an AI assistant driving this can and cannot do

This is the part most reviewers have not had to think about yet, and it is
worth reading twice.

A host agent (such as Claude Code or Gemini CLI) can run these commands. Two
confirmation gates sit in front of irreversible or billable actions:

- **Spending.** `confirm_paid` (`confirm.py`) shows the cost, then requires
  the word `RUN` typed exactly. It reads through `ask_tty`, which opens
  `/dev/tty` rather than calling `input()`, so `echo RUN | contextlift ...`
  cannot spend money. No terminal means no. Paid calls also validate
  `--budget` strictly: zero, negative, `NaN`, and infinite values are refused.
  Explicit `$0.00` free or offline replay paths (`free=True` or
  `offline_replay=True` with `estimated_usd == 0.0`) proceed without requiring
  `/dev/tty` or `--yes --budget`.
- **Opening the reserved questions a second time.** `confirm_holdout_read`
  behaves the same way and requires typing the workspace name exactly.

**The `/dev/tty` threat model, stated honestly.** `ask_tty` opens `/dev/tty`
with separate read-only (`O_RDONLY`) and write-only (`O_WRONLY`) file
descriptors so it works reliably on both Linux and macOS (avoiding the Linux
`r+` non-seekable `ESPIPE` failure). That design stops piped stdin and
non-interactive shells that have no controlling terminal (cron jobs, standard
CI runners, and non-PTY agent subshells). However, `/dev/tty` is **not** a
kernel-enforced boundary against a local process that has permission to
allocate a pseudoterminal (for example via `pty.openpty()` or `script(1)`): a
local agent that can spawn a PTY can attach a synthetic controlling terminal
and write `RUN` into it. Treat `/dev/tty` as a barrier against accidental
piped or auto-approved execution, and enforce hard spend limits with
`--budget`, project IAM/billing quotas, and the CI approval token below.

**Out-of-band CI approval tokens (`confirm.py`).** Non-interactive CI
pipelines that want verified approval without relying solely on `--yes` can
configure `CONTEXTLIFT_APPROVAL_SECRET` (for constant-time HMAC-SHA256
verification bound to `paid:<budget>` or `holdout:<workspace>` via
`make_approval_token` and `verify_approval_token`) or
`CONTEXTLIFT_APPROVAL_EXPECTED`, and supply the matching value in
`CONTEXTLIFT_APPROVAL_TOKEN`. Unverified tokens without a configured secret or
expected value are refused, tokens are never written to manifests, and when
verification is configured `--yes` or `--force` alone cannot bypass it.

**The `--yes` bypass, stated plainly.** `--yes` skips the typed confirmation
when no CI approval secret is configured. It cannot be used alone: the command
refuses `--yes` without a valid positive finite `--budget`, with "a yes with
no ceiling is a blank cheque", so an approved run always carries a hard
ceiling. A run that went ahead on `--yes` (or a CI token) is recorded as
`waived` in the run manifest **with the argv**, because six months later
nobody remembers which runs a person confirmed at a keyboard.

`verdict.html`, the report page, contains **no `<script>` tag and no event
handler**. It opens from `file://` and executes nothing. Checked by counting
matches for `<script`, `onclick`, `javascript:`, `onerror`, and `onload` in
`bundle.py`: zero.

## What is written into Knowledge Catalog

Only when you run `contextlift catalog-push`. This section was wrong in its
first draft (it listed six fields when eleven are written), and the correction
is kept visible because under-reporting what leaves is the one error a
document like this must not make.

**Why there is an allowlist at all**, in the code's own words: "any
catalogViewer can read this aspect and an agent can read it through MCP". A
field written here is not private to the person who ran the round.

Every field the code sets today (`Provenance`, `provenance.py`):

```
round_id            a label you choose, or push-YYYY-MM-DD
measured_at         a UTC timestamp
runner              which runner produced the answers, e.g. CA_API
model_alias         e.g. gemini-2.5-flash
arm_control_hash    a hash
arm_treatment_hash  a hash
overview_hash       a hash of the description already stored on the table
queries_hash        a hash of the question set
k_repeats           an integer, how many times each question was asked
served_state        one of a fixed set, e.g. NOT_CHECKED
gates               per gate: its name and its outcome
```

No questions, no SQL, no rows.

**Three controls on that payload**, and the third is the one worth knowing:

- `ALLOWED_KEYS` is an allowlist of 19 names. `payload()` drops anything not
  on it and anything empty.
- `MAX_STRING` is 80 characters. Anything longer is treated as prose, "and
  prose is how a question or a SQL fragment gets into a record any
  catalogViewer can read".
- `check_payload` **refuses** rather than truncating, and names the field:
  "a payload that needed truncating was built by code that does not
  understand its own inputs, and the next one will be wrong in a way nobody
  notices". `check_payload` recursively inspects nested dicts, lists, tuples,
  sets, and dictionary keys, and `gate_rows` refuses gate names over 80
  characters instead of truncating them. A gate's detail sentence stays home
  so only the name and outcome travel.

**What the allowlist permits but nothing sets today.** `ALLOWED_KEYS` also
names `table_lift_pp`, `table_ci_low_pp`, `table_ci_high_pp`, `regressions`,
`recall_misses`, `terms_hash`, `question_set_hash`, and `schema_hash`. The
`Provenance` dataclass does not carry them, so no accuracy figure is written
at present, but the allowlist is what bounds a future version, so read it
rather than this paragraph if the answer matters to you.

The write is read back and compared; a mismatch is reported per table rather
than assumed to have worked. `contextlift catalog-rollback` reverses it.

## The workspace is sensitive. Keep it out of git.

`--workspace DIR` records every run: the argv, hashes of the inputs, copies of
the outputs, and **stdout**. On a real estate that stdout holds your
questions, your SQL, your table names, and a model's answers about your data.
This is deliberate (it is what makes a result auditable six months on), and it
means the directory deserves the same care as a data extract.

Protections on workspace files:

- `runs/` carries its own `.gitignore` holding `*`, written by
  `protect_runs_from_git` (`workspace.py`). Self-protecting, the same pattern
  uv and pip use for `.venv`.
- A **fresh** workspace also gets a root `.gitignore` (`WORKSPACE_GITIGNORE`)
  listing `runs/`, `arms/`, `cache/`, `*.sqlite`, `*.db`, `.chat_history`,
  `index.json`, and `contextlift.json`.
- **Owner-only file permissions (`0o600`) and `--hash-only-cache`.** Sensitive
  workspace artifacts (such as gold caches, checkpoints, and the workspace
  holdout ledger `holdout_ledger.json`) are written with `0o600` owner-only
  permissions on POSIX systems. When you do not want raw query result rows
  cached on disk, `--hash-only-cache` stores only canonical result hashes so
  gold answers can still be compared without retaining raw rows.
- **Atomic workspace holdout ledger (`ledger.py`).** `holdout_ledger.json` is
  enabled by default for workspaces (`workspace_ledger_path`), updated
  atomically via temp file + `fsync` + `os.replace` under `fcntl.flock`, and
  only records reads once holdout predictions are actually scored (not during
  pre-flight checks with zero scored rows).
- **Spreadsheet CSV formula neutralization (`csv_safe.py`).** Spreadsheet-facing
  CSV exports (`review.csv`, `history.csv`, `query_log.csv`, `run.csv`) apply
  `csv_safe_cell` / `csv_safe_row` to prefix cells starting with `=`, `+`,
  `-`, `@`, `\t`, `\r`, or `\n` (including after leading whitespace) with a
  single quote `'` so untrusted query logs, questions, or notes cannot execute
  formulas when opened in Excel or Calc. `strip_csv_guard` reverses that
  single guard quote on re-import without altering ordinary quoted text or
  raw SQL columns.

**The gitignore gap, and why it is a warning rather than a fix.** That root
`.gitignore` is only written when none exists, and your own repository already
has one. So `contextlift --workspace .` inside a project leaves `index.json`
and `contextlift.json` committable. `git_exposure_warning` detects this and
prints the exact lines to add. It does not write them, because the workspace
root may be your repository and this tool has no business putting ignore rules
there. `index.json` is rebuilt from every run manifest and so carries full
command lines; `contextlift.json` carries the workspace directory's name.

## `contextlift share` and `contextlift scan`: exports and leak checks

Two controls protect exports in `share.py`, in this order:

**An allowlist, not a blocklist.** The payload is assembled by naming every
field that may leave. Nothing is removed, because removal only protects
against the fields somebody thought of, and the field added next month is the
one that leaks. A key not named does not travel, whatever it holds.

**Then a scan of what was built**, because an allowlisted field can still
carry a name. `find_leaks` serializes with `ensure_ascii=False` and runs
Unicode NFC case-folded substring and token matching so non-ASCII customer
names, embedded substrings, and leaked segments of qualified table identifiers
are caught and the whole export is refused.

**Repository secret scanning (`secret_scan.py`).** `contextlift scan` (and
`scripts/scan_for_secrets.py`, which delegates to `secret_scan.py`) checks
staged changes, commit ranges (`--since REF`), full history (`--all` /
`make scan ALL=1`), or every tracked file (`--tree`) against patterns in
`_personal/secret_patterns.txt`. Tree scanning uses NUL-delimited
`git ls-files -z` so tracked files whose paths contain spaces or non-ASCII
characters are scanned cleanly rather than skipped.

## Limits. What this does not do

Listed because a security document that claims no limits has not been written
honestly.

- **It does not sandbox the model service.** If your policy forbids table and
  column names reaching a model, that decision is about your agent, not about
  this tool, and this tool cannot evaluate an agent it may not talk to.
- **It does not encrypt the workspace.** It applies `0o600` permissions on
  sensitive cache and ledger files and supports `--hash-only-cache`, and
  relies on your filesystem and disk encryption beyond that.
- **`/dev/tty` does not stop a local agent that can allocate a PTY.** It
  blocks piped stdin and non-PTY subshells, but a local process allowed to
  spawn a pseudoterminal can supply `RUN`. Use `--budget`,
  `CONTEXTLIFT_APPROVAL_SECRET`, and IAM/billing controls for hard bounds.
- **`--yes` is a real bypass.** Bounded by `--budget`, recorded as waived with
  the argv, and it is still a bypass unless `CONTEXTLIFT_APPROVAL_SECRET` is
  configured.
- **The read-only rail is a text check, not a database privilege.** It is
  strong and it is tested, but the durable control is a read-only role on the
  credential you hand it. Use both.
- **Query costs are real.** Gold SQL runs on your warehouse. `--max-bytes` and
  `--max-billed-bytes` cap a scan; `--estimate-only` dry-runs every statement
  and runs nothing.
- **Cost estimates for the agent are not yet exact.** The Conversational
  Analytics pricing page bills "data tokens" and does not define one, so
  `round` prints "unknown (no price yet)" rather than a made-up number, and
  tells you to pilot 20 questions and pass `--usd-per-call`.
- **No third-party audit.** Nobody outside this project has reviewed it.
- **Beta cloud connectors (`PostgresExecutor`, `SnowflakeExecutor`, `DatabricksExecutor`).**
  All three run `read_only_violation`, block DDL/DML/exfiltration functions, and
  honor `--db-role`, and are currently marked `beta` (verified offline with
  mocked drivers and fail-closed SQL rails; pair with a read-only database role).
- **SSRF guard on custom HTTP endpoints (`_validate_base_url` in `runners/openai_compat.py`).**
  `OpenAICompatRunner` and `AnthropicRunner` block cloud metadata hosts
  (`169.254.0.0/16`, `metadata.google.internal`), IPv6 link-local (`fe80::/10`),
  `0.0.0.0`, and non-loopback RFC1918 private addresses by default while keeping
  loopback (`localhost`, `127.0.0.1`, `::1`) open for local Ollama/vLLM. Pass
  `--allow-private-endpoint` only for trusted private VPC proxies.
- **`attestation.json` is an HMAC-SHA256 integrity seal (`attest.py`).**
  `build_attestation` and `verify_attestation` provide deterministic hash chaining
  and symmetric HMAC-SHA256 integrity verification (plus optional `signer` and
  `ci_run_url` metadata populated from GitHub Actions environment variables when
  present), not asymmetric PKI or hardware-backed signing.
- **`serve-mcp` is local stdio-only (`mcp_server.py`).**
  `CertifiedContextMCPServer` reads and writes JSON-RPC 2.0 over stdin/stdout only
  and never binds a network socket or exposes an HTTP listener.

## IAM, per command

Derived from the client calls each command makes. **Not yet verified against a
live estate for every row**: the rows marked `verified` were exercised on a
real run; the rest are derived from the code and should be treated as a
starting point rather than a guarantee. `contextlift doctor --explain` decodes
a refusal you actually hit, which is more reliable than this table.

| command | needs | verified |
|---|---|---|
| `demo` | nothing. No key, no cloud, no network | yes |
| `doctor` | nothing. It reports what is missing | yes |
| `gate`, `score`, `round` on `bq://` | `roles/bigquery.jobUser` on the billing project, `roles/bigquery.dataViewer` on every dataset read | yes |
| `log` | `roles/bigquery.resourceViewer` for `INFORMATION_SCHEMA.JOBS` | yes |
| `round` with the CA runner | `roles/geminidataanalytics.dataAgentUser`, plus the BigQuery roles above | yes |
| `catalog-pull`, `catalog-list` | `roles/dataplex.catalogViewer` | yes |
| `catalog-push`, `catalog-rollback` | `roles/dataplex.catalogEditor`, and `roles/dataplex.aspectTypeOwner` to create the aspect type once | derived |
| `sentinel` | as `catalog-push` plus the CA runner roles | derived |
| `eval-room` | `roles/bigquery.dataEditor` on the evaluation project **only** (it creates views there, never in your source project) | derived |

A separate note, learned the hard way: a **VPC Service Controls** perimeter (a
boundary controlling where requests may come from) blocks calls that IAM
allows. The refusal names the perimeter, not the role, and no amount of
role-granting fixes it. `contextlift doctor --explain` says so when it sees one.
