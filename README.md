<!-- mcp-name: io.github.moutasemalakkad/contextlift -->
<p align="center"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wordmark-dark.svg">
  <img alt="contextlift" src="docs/assets/wordmark-light.svg" width="400">
</picture></p>

<h3 align="center">CI for the context your SQL agent reads.</h3>
<p align="center">Rules, dbt metrics, semantic views, LookML: every change gets a verdict before it merges.<br>
<a href="docs/quickstart.md">Quickstart</a> &nbsp;&middot;&nbsp; <a href="https://moutasemalakkad.github.io/context-lift/">Docs &amp; live demos</a> &nbsp;&middot;&nbsp; <a href="docs/how-it-works.md">How it decides</a> &nbsp;&middot;&nbsp; <a href="#try-it-and-install">Install</a></p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/verdicts-dark.svg">
  <img alt="Three context changes, three verdicts. Definitions written by people: +23.1 points, REAL GAIN (39-Q 1-run BIRD walkthrough; follow-up +18.5 across 11 DBs). BI metadata scraped from LookML: +2.0 points, NOT PROVEN (102 Qs). Perfect retrieval instead of the full 22 KB: -8.6 points on Toxicology, REAL LOSS (Holm p=0.087 across 3 DBs; -2.2 pooled across 450 Qs, NOT PROVEN)." src="docs/assets/verdicts-light.svg" width="100%">
</picture>

<p align="center"><b>Some context helps. Some does nothing. Some makes your agent worse.</b><br>
<sub>Loop: init &amp; lint ($0) -&gt; build, approve &amp; lock golds -&gt; paired SQL proof &amp; PR gate -&gt; serve via MCP or compile.<br>
Chart scope: +23.1 (39-Q 1-run BIRD walkthrough, CI +1.2 to +43.6; follow-up +18.5 across 11 DBs, unanimous 15/3 p=0.0075, majority p=0.0044) &middot; +2.0 LookML (102 Qs, NOT PROVEN) &middot; -8.6 Toxicology subset (Holm p=0.087 across 3 DBs; -2.2 pooled across 450 Qs, NOT PROVEN).</sub></p>

## Try it and install
```sh
uvx contextlift demo                    # 5-sec offline demo: no key, no cloud, real SQL + stats
pip install contextlift                 # core (zero dependencies: SQLite, lint, stats, MCP)
pip install "contextlift[duckdb,yaml]"  # extras: [bigquery] [postgres] [snowflake] [databricks] [lookml]
```

## 1 &nbsp; Set up &amp; lint your context
`2 minutes` &nbsp; `$0` &nbsp; `no test questions needed`

In your data/dbt repo (or any folder), initialize against your database (`--dbt` is optional):
```sh
contextlift init --db warehouse.duckdb --dbt .  # creates contextlift.yaml, spec/schema/, spec/rules/00-definitions.md
```
Add a business rule in `spec/rules/00-definitions.md` (or point at existing dbt, Snowflake Semantic Views, Apache Ossie, or LookML):
```text
- "Active ARR" -> SUM(subscriptions.mrr_usd) * 12 WHERE subscriptions.status = 'ACTIVE'
```
Run `lint` to catch cross-layer conflicts and invalid column values against your live database before any model call:
```console
$ contextlift lint --spec spec/ --dbt . --db warehouse.duckdb   # or --ossie, --snowflake-semantic, --lookml

  [REFUSE] invalid enum literal: 00-definitions:1
  [REFUSE] cross-layer metric conflict: Active ARR (dbt vs spec)

2 refusal(s). Fix these before paying for a round: each check catches a zero-cost drift or literal defect.
```
Your rule says `'ACTIVE'`, the database holds `'active'`, and dbt counts trials as Active ARR while your rule does not. Zero LLM calls. Fix the literal and reconcile the duplicate metric (keep one authoritative layer or match expression text across layers; see [Warehouses &amp; agents](docs/guides/connect.md)), then re-run `lint` until it exits `0`.

## 2 &nbsp; Build, approve &amp; lock your test questions (`golds.csv`)
`starter set` &nbsp; `mine from logs or failures`

| Starting from... | Command |
|---|---|
| Saved `.sql` queries | `contextlift init --db warehouse.duckdb --sql-dir queries/` *(adds `review/review.csv`; keeps config)* |
| Failed production chats | `contextlift ingest-failures --input failures.jsonl --out review/review.csv` *(PII-redacted)* |
| BigQuery query history | `contextlift log --db bq://PROJECT --days 90 --out log.csv && contextlift mine --db bq://PROJECT --queries log.csv --datasets finance --out candidates.csv --write-questions` |
| Your own starter CSV | Write `golds.csv` with `id,question,gold_sql` (~30 Qs for a quick pilot, ~60+ for smaller shifts) |

Have Finance/Ops approve ground truth in an offline HTML pack ([live Steward pack](https://moutasemalakkad.github.io/context-lift/steward_review.html) with plain-English contracts, PII-masked previews, and SHA-256 tamper-bound approvals) or start at `gate` if you already have `golds.csv` ([Building a gold set](docs/guides/questions.md)):
```sh
# Optional Steward review (skip if you already have golds.csv):
contextlift review --sheet review/review.csv --html --db warehouse.duckdb
contextlift review --sheet review/review.csv --import-decisions decisions.json && contextlift review --sheet review/review.csv --out golds.csv
# Audit golds for broken SQL and lock a sealed holdout split:
contextlift gate --db warehouse.duckdb --golds golds.csv --clean-out golds_clean.csv
contextlift split --golds golds_clean.csv   # writes curate/holdout IDs to .contextlift/runs/<ts>-split/outputs/ (auto-read by round)
```

## 3 &nbsp; Prove a change on real SQL &amp; gate PRs
`10 minutes` &nbsp; `your warehouse` &nbsp; `any agent`

Run your questions twice (without context vs. with context), execute both SQL answers read-only, and get a statistical verdict with separate regression counts ([live verdict report](https://moutasemalakkad.github.io/context-lift/verdict.html)):
```sh
export OPENAI_API_KEY="your-key"                              # or drop --runner and pass --predictions-control/--predictions-treatment ($0)
export CONTEXTLIFT_SIGN_KEY="$(openssl rand -hex 32)"         # save in .env or CI secrets to verify in Step 4
contextlift round --db warehouse.duckdb --spec spec/ --golds golds_clean.csv \
  --runner openai:gpt-4.1 --target-lift 50 --budget 5 \
  --out round.json --attestation-out .contextlift/attestation.json  # 50-pt pilot floor (small sets expect UNDERPOWERED); $5 cap
contextlift bundle                                            # writes .contextlift/verdict.html
contextlift pr-summary --report round.json                    # prints the PR comment below
```
<img alt="The pull-request comment: verdict, held-out lift with its interval, questions fixed and broken, Conflict Radar, cost per correct answer, and the rule lines that moved each answer." src="docs/assets/pr-summary.png" width="100%">

Swap in `anthropic:MODEL`, `gemini`, Ollama/vLLM (`--base-url`), your own agent (`--runner command`), or offline prediction CSVs. Enforce merge gates via `policy:` in `contextlift.yaml` (`min_lift`, `max_regressions: 0`, `require_holdout`), export OTLP metrics (`export-otel`), or isolate broken rules (`attribute`, `bisect`, `classes`, holdout-safe `suggest`).

Run `lint` automatically on every PR for $0 (pass `db-path`, `golds-csv`, `runner`, and your model API secret to run `gate` and a CI regression `round` with `--yes`; note CI re-reads are regression checks, not single-use release certifications; see [CI setup](docs/guides/ci.md), or use the `contextlift-lint` pre-commit hook):
```yaml
# .github/workflows/context.yml
on: pull_request
permissions: { contents: read, pull-requests: write }
jobs:
  context:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: moutasemalakkad/context-lift@v0.3.2   # lints, comments on the PR, fails on a refusal
        with: { spec-dir: spec/, dbt-dir: . }
```

## 4 &nbsp; Hand proven context to your agent
`1 command`

Once a round passes, ship that exact verified context (with the same `CONTEXTLIFT_SIGN_KEY` set; `certified` means a signed HMAC-SHA256 `REAL GAIN` under your policy, using a shared key with no built-in accuracy floor, see [Security](docs/security.md)) instead of stale prompts:
- **Claude Code, Cursor, or any MCP client:** serve verified metrics and rules live (refusing unsigned, tampered, or uncertified specs on startup):
  `contextlift serve-mcp --spec spec/ --attestation .contextlift/attestation.json --require-signature --require-certified`
- **Snowflake Cortex, dbt Semantic Layer, or Apache Ossie:** export verified YAML stamped with the round's proof (BigQuery Knowledge Catalog users can push with `spec-push`):
  `contextlift compile --spec spec/ --target snowflake-yaml --attestation .contextlift/attestation.json  # or dbt-yaml, ossie`

<details>
<summary><b>Benchmark evidence &amp; reproducibility</b>: Three results that changed what we build (click to inspect every number behind the chart)</summary>
<br>

**Plain-English guide to these runs:** We tested `contextlift` on public SQL benchmarks - **BIRD** (multi-database text-to-SQL benchmark), **BEAVER** (a 97-table enterprise warehouse), **thelook** (public e-commerce schema), and **Toxicology** (multi-table scientific database). `REAL GAIN` / `REAL LOSS` means the accuracy shift was statistically unlikely by luck (`p < 0.05`); `NOT PROVEN` means the difference could just be noise. Every number below is recomputed from committed run files in CI.

**1. Full 22 KB bundle vs. oracle retrieval (pooled NOT PROVEN; exploratory Toxicology subset).** Giving each question only its own sentence instead of all 22 KB scored -2.2 points across 450 questions (NOT PROVEN) and -8.6 points [-17.0, -0.8] on Toxicology: 7 fixed, 19 broke, nominal p = 0.0290, REAL LOSS (Holm-adjusted p = 0.087 across the 3 databases; raw file prints -7.7% per-answer vs -8.6 per-question). [Run](docs/evidence/blob-vs-selection.txt)

**2. Undescribed BI model (NOT PROVEN, confounded by schema mismatch).** LookML read straight into rules: +2.0 points over 102 questions, p = 0.6875, NOT PROVEN. Looker's public project also says `orders.id` where the warehouse has `orders.order_id`. [Run](examples/thelook/lookml-arm/round-2026-09-12.txt)

**3. Escalation prompt without control (single observation).** Told to answer INSUFFICIENT rather than guess: 2 of 139 questions escalated, 1.4%. The run had no positive control, so it cannot tell a model that will not escalate from a prompt it ignores. [Run](docs/evidence/self-route.txt)

Offline 39-question K=1 walkthrough (not a held-out measurement; see held-out K=3 runs in the table below), recomputed from committed predictions with `make example-bird` (no key, no network):

<!-- headline:example-bird -->
```
paired ablation on 39 questions (execution accuracy)
  without context :  30.8%  [18.6%, 46.4%]
  with context    :  53.8%  [38.6%, 68.4%]
  lift            : +23.1%  [+1.2%, +43.6%]   (the two rates subtracted; 95% interval on the paired difference)

  context fixed   : 12 questions
  context broke   : 3 questions
  McNemar p       : 0.0352   significant at 0.05
  one repetition per arm: a single sample, not a measurement; run each arm again before quoting this

  ruling          : REAL GAIN
```

Every published result:

| Context change | Questions | Lift, points [95% CI] | p | Verdict |
|:--|--:|:--|--:|:--|
| BIRD evidence sentences written by people, 3 databases (K=1, no holdout split) | 39 | **+23.1** [+1.2, +43.6] | 0.0352 | REAL GAIN |
| BIRD evidence sentences, 11 databases (K=3 follow-up; 25.4% selective coverage, oracle table routing) | 65 | **+18.5** [+4.6, +32.7] | 0.0044* | REAL GAIN |
| BEAVER verified-query worked examples, 97-table warehouse | 69 | **+10.1** [+0.2, +21.8] | 0.0391 | REAL GAIN |
| LookML read into rules, no written descriptions | 102 | +2.0 [-4.8, +9.3] | 0.6875 | NOT PROVEN |
| Repairing quoted enum literals against live column values | 450 | +1.3 [-1.1, +3.9] | 0.3075 | NOT PROVEN |
| Oracle selection vs the 22 KB blob, 3 databases | 450 | -2.2 [-5.9, +1.4] | 0.2451 | NOT PROVEN |
| Oracle selection vs the 22 KB blob, Toxicology (exploratory subset, Holm p = 0.087) | 139 | -8.6 [-17.0, -0.8] | 0.0290 | REAL LOSS |

\*On the 11-database BIRD K=3 follow-up, 15 questions fixed and 3 broke unanimously across all 3 reps (exact McNemar p = 0.0075); 0.0044 is the recorded question-clustered majority-vote McNemar p-value. On BEAVER the worked examples came after hand-written rules scored -0.7 on the working set. Intervals are paired score intervals. [results.json](docs/assets/results.json) names the committed file and the test behind every row.

**WITHDRAWN (transparency record):** an earlier worked-examples penalty on thelook was one schema, one model, one run, and a scoring bug: `_cmd_classes` graded 22 stored-answer hits as errors. We keep the raw run in [docs/evidence/classes-thelook-cost.txt](docs/evidence/classes-thelook-cost.txt) and the full postmortem in [docs/how-it-works.md#results](docs/how-it-works.md#results) rather than erasing mistakes.

</details>

**Privacy &amp; safety** &nbsp; Read-only SQL (`--db-role`), zero telemetry, and no warehouse rows leave your environment to model APIs (only schema, rules, and questions; [Security](docs/security.md)).<br>
**Warehouses** &nbsp; DuckDB, SQLite, BigQuery. Postgres, Snowflake and Databricks experimental (mock-tested only; see [Security](docs/security.md)).<br>
**Context** &nbsp; Markdown rules, dbt `schema.yml` and `manifest.json`, Snowflake Semantic Views, Apache Ossie, LookML.<br>
**Agents** &nbsp; OpenAI, Anthropic, Gemini, Ollama or vLLM, your own CLI agent, or offline prediction CSVs.

Core measurement verbs: `demo` `doctor` `gate` `split` `lint` `round` `bundle` `next`. `contextlift --help` lists those eight. `contextlift --help-all` adds setup, review, MCP, and compile commands.

[Quickstart](docs/quickstart.md) &middot; [How it works](docs/how-it-works.md) &middot; [Building a gold set](docs/guides/questions.md) &middot; [CI setup](docs/guides/ci.md) &middot; [Warehouses &amp; agents](docs/guides/connect.md) &middot; [Extending](docs/guides/extending.md) &middot; [CLI reference](docs/reference/cli.md) &middot; [Formats](docs/reference/formats.md) &middot; [Security](docs/security.md) &middot; [Contributing](CONTRIBUTING.md)

<sub>`src/context_lift/` is the package: 8 core verbs, every number on this page pinned by `tests/` to a run in `docs/evidence/` or `examples/`. `make test` runs green from a fresh clone, no credentials. Apache-2.0.</sub>

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24849679.svg)](https://doi.org/10.5281/zenodo.24849679)
