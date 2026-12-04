<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <img alt="contextlift: Context CI for AI SQL agents" src="docs/assets/hero-light.svg" width="860">
</picture>

<br/>

**GitHub-native Context CI for AI SQL agents, dbt semantic layers, and enterprise data warehouses.**<br/>
Test business rules like code against real SQL execution before a context edit ships to production.

[![test](https://img.shields.io/github/actions/workflow/status/moutasemalakkad/context-lift/test.yml?style=flat-square&label=tests)](https://github.com/moutasemalakkad/context-lift/actions/workflows/test.yml)
[![pypi](https://img.shields.io/pypi/v/contextlift?style=flat-square&color=1a7f37)](https://pypi.org/project/contextlift/)
[![license](https://img.shields.io/badge/license-Apache--2.0-0969da?style=flat-square)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-0969da?style=flat-square)](pyproject.toml)
[![deps](https://img.shields.io/badge/core%20deps-0%20stdlib--only-1a7f37?style=flat-square)](pyproject.toml)

[Try in 60s](#try-it-in-60-seconds) · [PR Bot & UI](#see-what-ships-on-every-pr) · [GitHub Action](#ci-pr-gate-in-15-lines) · [Stack](#works-with-your-stack) · [Compare](#how-contextlift-compares) · [Evidence](#three-results-that-changed-what-we-build) · [Quickstart](docs/QUICKSTART.md)

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/results-dark.svg">
  <img alt="Diverging forest plot of six measured contextlift runs with 95% paired intervals: three human-written context runs gain +10.1 to +23.1 points (REAL GAIN), an undescribed BI export measures +2.0 (NOT PROVEN), and oracle selection loses -2.2 overall and -8.6 on Toxicology (REAL LOSS) against the full 22 KB blob." src="docs/assets/results-light.svg" width="880">
</picture>

<i>Six measured runs from committed data. Human-written business context gained +10.1 to +23.1 points.<br/>
Machine-read BI metadata without descriptions measured +2.0 (NOT PROVEN), and oracle selection lost -8.6 points against sending the full 22 KB blob.</i>

</div>

---

## Why Context CI

| Without Context CI | With `contextlift` |
|---|---|
| Business rules, dbt metrics, and LookML views drift silently across teams. | **Cross-Layer Conflict Radar** catches metric and enum contradictions across Markdown, `dbt`, Snowflake Semantic Views, Apache Ossie, and LookML at zero LLM cost. |
| Prompt edits ship on three hand-picked examples and break working dashboards. | **Paired execution evaluation** runs both arms over real SQL, compares row sets under SQL semantics, and separates `REAL GAIN`, `NOT PROVEN`, and regressions on sealed holdouts. |
| Finance and operations stewards cannot audit raw SQL answer keys. | **Offline Steward Review Packs** translate multi-CTE SQL, `JOIN ... ON` filters, and effective-date joins into plain-English contracts beside PII-masked sample rows. |
| Agents consume unverified Markdown blobs with no provenance or rollback trail. | **Signed `attestation.json`**, declarative merge policies, bidirectional compiler (`ossie`, `snowflake-yaml`, `dbt-yaml`), and certified stdio MCP server (`serve-mcp`). |

**What `contextlift` is (and is not).** It is not another text-to-SQL agent and not a semantic layer. It measures the agent and context you already have by executing both SQL statements against your warehouse under fail-closed read-only rails, comparing result sets (column-order independent, multiset unless ordered, float tolerant, NULL-safe), and running a paired McNemar test on held-out questions.

---

## Try it in 60 seconds

Nothing installed, no API key, no network:

```bash
uvx contextlift demo
```

![contextlift demo: offline loop on a seven-row warehouse](docs/assets/demo.gif)

`contextlift demo` builds a seven-row warehouse in `/tmp/contextlift-demo`, runs six questions with and without one business rule, and prints the paired verdict plus three copy-paste follow-up commands. The model answers are canned and the output says so on screen; the SQL execution, paired interval, and safety verdict are the real code. Measured on a fresh clone: the first run takes about 14 seconds while `uv` warms its cache, and every run after takes about 0.17 seconds.

Already have a `dbt` project or rules repo? Run zero-LLM static lint and Cross-Layer Conflict Radar immediately:

```bash
uvx contextlift lint --spec spec/ --dbt . --db duckdb://warehouse.duckdb
```

<details>
<summary><b>Reproduce the public BIRD headline offline (under 1 second)</b></summary>

```bash
git clone https://github.com/moutasemalakkad/context-lift && cd context-lift
make example-bird
```

<!-- headline:example-bird -->
```
paired ablation on 39 questions (execution accuracy)
  without context :  30.8%  [18.6%, 46.4%]
  with context    :  53.8%  [38.6%, 68.4%]
  lift            : +23.1%  [+1.2%, +43.6%]
  context fixed   : 12 questions
  context broke   : 3 questions
  McNemar p       : 0.0352   significant at 0.05
  ruling          : REAL GAIN
```

</details>

---

## See what ships on every PR

Every image below is captured directly from real `contextlift` CLI output against a local Enterprise Finance DuckDB warehouse.

### 1. Pull-Request Gate Bot (`contextlift pr-summary`)

Posts one idempotent GitHub PR comment combining the held-out verdict, strict vs `--extra-columns tolerate` accuracy, Cross-Layer Conflict Radar findings (`dbt` vs `spec`), cost-per-correct Pareto deltas, and `filename:line` weighted AST-attributed rule diffs.

![contextlift pr-summary GitHub pull request comment showing REAL GAIN, Cross-Layer Conflict Radar, Pareto deltas, and AST-attributed rule diffs](docs/assets/pr-summary.png)

### 2. Three-Band Verdict Bundle & Business Steward Review Pack

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>Portable Verdict Bundle (<code>contextlift bundle</code>)</strong><br/>
      Zero-JS strict-CSP <code>verdict.html</code> with Band 1 held-out headline, <code>SAFE</code>/<code>MIXED</code> safety banner, non-leaking reserved regression breakdown, signed <code>attestation.json</code> badge, and folded engineer forensics.<br/><br/>
      <img alt="contextlift bundle three-band verdict.html showing REAL GAIN on held-out questions, MIXED safety banner, and VERIFIED signed attestation badge" src="docs/assets/verdict-bundle.png" width="100%">
    </td>
    <td width="50%" valign="top">
      <strong>Business Steward Review Pack (<code>contextlift review --html --db</code>)</strong><br/>
      Translates multi-CTE SQL, <code>JOIN ... ON</code> exclusions, and FX/fiscal date-basis joins into plain-English contracts beside PII-masked, 2-decimal currency sample outputs so stewards approve definitions without reading SQL.<br/><br/>
      <img alt="contextlift review --html Business Steward review pack showing plain-English FX and fiscal date-join contract, non-inverted exclusions, and PII-masked currency preview" src="docs/assets/steward-review.png" width="100%">
    </td>
  </tr>
</table>

---

## CI PR gate in 15 lines

Drop `.github/workflows/context-gate.yml` into your rules or `dbt` repository using the composite GitHub Action ([`action.yml`](action.yml)) or reusable workflow ([`.github/workflows/contextlift-pr-gate.yml`](.github/workflows/contextlift-pr-gate.yml)):

```yaml
name: context-gate
on: [pull_request]
permissions: { contents: read, pull-requests: write }
jobs:
  context-ci:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: moutasemalakkad/context-lift@v0.3.0
        with:
          spec-dir: spec/
          dbt-dir: .
          db-path: eval/warehouse.duckdb
          golds-csv: eval/golds.csv
          post-comment: "true"
```

Block contradictions locally before `git push` with `.pre-commit-config.yaml` (powered by [`.pre-commit-hooks.yaml`](.pre-commit-hooks.yaml)):

```yaml
repos:
  - repo: https://github.com/moutasemalakkad/context-lift
    rev: v0.3.0
    hooks:
      - id: contextlift-lint
```

---

## Works with your stack

| Layer | Supported out of the box | How you plug it in |
|---|---|---|
| **Warehouses (`--db`)** | DuckDB, SQLite, PostgreSQL (`postgres://`), Snowflake (`snowflake://`), Databricks (`databricks://`), BigQuery (`bq://`) | Core runs stdlib-only on SQLite; fail-closed read-only rails and `--db-role` RLS enforcement across every warehouse via optional extras (`[duckdb]`, `[postgres]`, `[snowflake]`, `[databricks]`, `[bigquery]`) |
| **Agents & LLM runners** | OpenAI / Azure / Ollama / vLLM (`openai:<model>`), Anthropic (`anthropic:<model>`), Gemini, BigQuery CA, Snowflake Cortex, Databricks Genie, Wren, Vanna, or any multi-turn CLI agent | Zero-dep stdlib HTTP runners (`--base-url`, `--budget`, `0o600` key checks), multi-turn clarification loop (`--backend command --max-turns`), or offline CSV/JSON predictions |
| **Semantic & context layers** | Markdown rules, `dbt` (`schema.yml`, MetricFlow, `target/manifest.json`), Snowflake Semantic Views, Apache Ossie, LookML, Google Knowledge Catalog | Lint across layers (`--dbt`, `--snowflake-semantic`, `--ossie`, `--lookml`), compile verified specs bidirectionally (`compile --target ossie\|snowflake-yaml\|dbt-yaml`), or pull/push catalogs |
| **Governance & runtime** | Signed `attestation.json`, declarative `policy:` merge gates, OpenTelemetry OTLP JSON, certified stdio MCP server (`serve-mcp`) | Enforce `min_lift` / `max_regressions` in `contextlift.yaml`, verify hashes via `verify-attestation`, export metrics via `--otel-out`, and serve certified context to Claude Code / Cursor / Gemini CLI via `serve-mcp` ([`server.json`](server.json)) |
| **AI coding assistants** | Claude Code, Gemini CLI, Codex, and generic CLI agents | Synced host guides in [`.claude/skills/contextlift/SKILL.md`](.claude/skills/contextlift/SKILL.md), [`.gemini/extensions/contextlift/GEMINI.md`](.gemini/extensions/contextlift/GEMINI.md), and [`AGENTS.md`](AGENTS.md) |

---

## How `contextlift` compares

| Capability | `contextlift` | Generic LLM evals | Warehouse native evals | Semantic layers (dbt / Cube / LookML) |
|---|---|---|---|---|
| **Ground-truth SQL execution diff** (multiset, float/NULL-safe, zero LLM judge) | Yes | Usually LLM-as-judge | Warehouse-locked | Not an eval harness |
| **Paired statistics + sealed holdouts** (exact McNemar, 95% Tango CI, look tracking) | Yes | Averages only | Basic pass rates | No |
| **Multi-warehouse & vendor-neutral** (DuckDB, Postgres, Snowflake, Databricks, BigQuery) | Yes | Model-only | Single vendor | Query layer only |
| **Zero-LLM Cross-Layer Conflict Radar** (`dbt` vs Snowflake vs LookML vs Markdown) | Yes | No | No | Single layer only |
| **AST rule blame attribution & PR bot** (`filename:line`, `mixed` vs `regressed`) | Yes | No | No | No |
| **Non-SQL Business Steward sign-off + certified MCP runtime** | Yes (`review --html`, `serve-mcp`) | No | No | Partial UI only |

---

## Three results that changed what we build

Every headline row lives in [`docs/assets/results.json`](docs/assets/results.json) and is recomputed from committed outputs by `tests/test_results_chart.py`.

| where the context came from | questions | per-question lift (95% CI) | ruling |
|---|---|---|---|
| BIRD evidence sentences, 3 databases (`make example-bird`; K=1, no holdout split) | 39 | 30.8% to 53.8%, **+23.1** [+1.2, +43.6] | REAL GAIN, p=0.0352 |
| BIRD evidence sentences, 11 databases (`make example-bird-enterprise`; 25.4% selective coverage, oracle table routing) | 65 | **+18.5** [+4.6, +32.7] | REAL GAIN, p=0.0044 |
| verified-query worked examples, 97-table warehouse ([`examples/beaver`](examples/beaver); hand-written rules scored -0.7 on working set) | 69 | **+10.1** [+0.2, +21.8] | REAL GAIN, p=0.0391 |

Three results that changed what we build (each one schema, one model, one run):

1. **Why a 22 KB blob beat oracle retrieval** ([`docs/evidence/blob-vs-selection.txt`](docs/evidence/blob-vs-selection.txt)): Across 450 BIRD questions x 3 reps, handing the model only its own oracle evidence sentence lost **-2.2 points** per question overall (`25 fixed / 35 broke`, `[-5.9, +1.4]`, `NOT PROVEN`) against sending every sentence for the database. On Toxicology alone, oracle selection lost **-8.6 points** per question (`7 fixed / 19 broke` of 139, `[-17.0, -0.8]`, `p = 0.0290`, **REAL LOSS**). Short curated domain packs often beat aggressive per-question retrieval.
2. **Undescribed BI exports measure flat** ([`examples/thelook/lookml-arm/round-2026-09-12.txt`](examples/thelook/lookml-arm/round-2026-09-12.txt)): Reading a public LookML model where 0 of 9 metrics carried written descriptions yielded **+2.0 points** (`p = 0.6875`, `NOT PROVEN`) and broke 2 working answers (note: that 2022 LookML export also carries a legacy `orders.id` vs `orders.order_id` mismatch). Check description share for free with `contextlift semantic --lookml <repo>` before betting on an automated export.
3. **Self-Route rarely escalates** ([`docs/evidence/self-route.txt`](docs/evidence/self-route.txt)): Asking the model to escalate when context is missing triggered on only **2 of 139 questions escalated, 1.4%**, and firmer wording did not raise the rate (caveat: no positive control with required context stripped was included to verify `INSUFFICIENT` fires).

<details>
<summary><b>Statistical notes & 2026-12-02 retraction record</b></summary>

- Full statistical notes (95% paired Tango score intervals vs v0.1.0 Wald intervals, and per-question vs per-answer denominators) live in [docs/CASE_STUDY.md](docs/CASE_STUDY.md#statistical-notes-paired-intervals-and-question-level-denominators).
- **Retraction record (2026-12-02):** An earlier v0.1.0 worked-examples class ablation ([`docs/evidence/classes-thelook-cost.txt`](docs/evidence/classes-thelook-cost.txt)) was **WITHDRAWN** after finding a `_cmd_classes` scoring bug. Rather than deleting the error quietly, the full postmortem and archived numbers remain in [docs/CASE_STUDY.md](docs/CASE_STUDY.md#the-22-worked-examples-were-costing-27-points-2026-09-14-withdrawn).

</details>

---

## How the loop works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-dark.svg">
  <img alt="Context CI pipeline: Inputs (spec, dbt, LookML, Snowflake YAML), Lint and Gate, Paired Arms, SQL Execution Diff, and Certified Ship or Block" src="docs/assets/workflow-light.svg" width="880">
</picture>

Eight core verbs complete one measurement:

| command | what it does |
|---|---|
| `doctor` | check the machine, warehouse extras, and credentials before starting |
| `gate` | audit the answer key for 16 defect classes before spending anything |
| `split` | reserve held-out questions to be read once at the end |
| `lint` | catch contradictions, cross-layer conflicts, and invalid live enum values before a round |
| `round` | generate (or import), score, enforce `policy:`, and attest both arms in one command |
| `bundle` | write the three-band `verdict.html` report from the workspace |
| `next` | inspect the workspace and print the exact next command |
| `demo` | run the complete loop offline on a seven-row database |

`contextlift --help` lists those eight. Specialized stage commands (`init`, `ingest-failures`, `review`, `compile`, `serve-mcp`, `suggest`, `verify-attestation`, `export-otel`, `attribute`, `pr-summary`, `estate-shape`, `history`, `catalog-*`) are available through `contextlift --help-all`.

**Three guardrails enforced by the CLI:**
1. **Repeat every arm (`--reps 3`):** temperature 0 is not reproducible; one run is a sample, not a measurement.
2. **Baseline before curation:** the only honest reference for what curation added, and impossible to recover afterward.
3. **Hold questions out (`split`):** scoring on curation questions measures fit, not generalization; `round`, `suggest`, and `bundle` separate working from reserved questions and track holdout looks.

---

## Install

Core is pure Python standard library over SQLite (`dependencies = []`):

```bash
uv tool install contextlift                                # or: pip install contextlift
pip install "contextlift[duckdb,yaml]"                     # local DuckDB + YAML / dbt / Snowflake semantic specs
pip install "contextlift[postgres,snowflake,databricks,bigquery]"  # optional cloud warehouse drivers
```

Developing from a fresh clone? `make install && make test` runs the full fast suite offline with no credentials (verified by `tests/test_fresh_clone.py`). See [CONTRIBUTING.md](CONTRIBUTING.md) for `.venv` activation and optional extra details.

<details>
<summary><b>Documentation index (13 guides) & repository layout</b></summary>

| guide | when to read it |
|---|---|
| [QUICKSTART](docs/QUICKSTART.md) | 5-minute local DuckDB/`dbt`/OpenAI/Claude path plus Snowflake, Postgres, Databricks, and BigQuery |
| [WALKTHROUGH](docs/WALKTHROUGH.md) | one real two-round loop end to end, opening with a refusal before the win |
| [ONBOARDING](docs/ONBOARDING.md) | turning a warehouse and a blank file into a measured spec |
| [FORMATS](docs/FORMATS.md) | every CSV, JSON, `--spec` directory, and `--workspace` layout in one reference |
| [PRACTICES](docs/PRACTICES.md) | thirteen engineering practices beside the measurements that earned them |
| [METHODOLOGY](docs/METHODOLOGY.md) | paired test math, Tango intervals, retraction rules, and known limits |
| [CASE_STUDY](docs/CASE_STUDY.md) | every measured campaign, negative result, and retraction record |
| [ATTRIBUTION](docs/ATTRIBUTION.md) | how one written line gets credited or blamed for a question flip |
| [CONTEXT-SOURCES](docs/CONTEXT-SOURCES.md) | where knowledge belongs across rules, schemas, and catalogs |
| [SECURITY-AND-DATA](docs/SECURITY-AND-DATA.md) | read-only execution rails and what stays on your machine |
| [COLD-RUN](docs/COLD-RUN.md) | proving the loop on an unseen dataset |
| [AUTHORING](docs/AUTHORING.md) | adding a warehouse or agent via structural Python protocols |
| [ROADMAP](docs/ROADMAP.md) | what is planned and what is deliberately out of scope |

```
src/context_lift/   the package: 8 core verbs plus stage commands (`contextlift --help-all`)
tests/              offline test suite (no cloud, no key, no network)
examples/           beaver, bird, demo, kaggledbqa, onboarding, thelook
docs/               methodology, case study, guides, site showcase, and evidence logs
docs/assets/        hero banners, forest plots, workflow diagrams, social card, and UI screenshots
scripts/            chart builders, showcase generator, host-guide sync, and estate helpers
deploy/             Cloud Run job template for long-running rounds
```

</details>

## License

Apache-2.0. Copyright 2026 Moutasem Akkad. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
