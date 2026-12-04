<div align="center">

<h1>contextlift</h1>

**Measure whether your written business context makes an AI SQL agent more accurate.**

[![test](https://github.com/moutasemalakkad/context-lift/actions/workflows/test.yml/badge.svg)](https://github.com/moutasemalakkad/context-lift/actions/workflows/test.yml)
[![pypi](https://img.shields.io/pypi/v/contextlift.svg)](https://pypi.org/project/contextlift/)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

[Try it](#try-it) · [UI & Reports](#what-you-get-on-every-context-change) · [Stack](#works-with-your-stack) · [CI Action](#ci-pr-gate-in-15-lines) · [Quickstart](docs/QUICKSTART.md) · [Results](docs/CASE_STUDY.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/results-dark.svg">
  <img alt="Diverging forest plot of six measured contextlift runs with 95% paired intervals: three human-written context runs gain +10.1 to +23.1 points (REAL GAIN), an undescribed BI export measures +2.0 (NOT PROVEN), and oracle selection loses -2.2 overall and -8.6 on Toxicology (REAL LOSS) against the full 22 KB blob." src="docs/assets/results-light.svg" width="840">
</picture>

<i>Six measured runs from committed data. Human-written business context gained +10.1 to +23.1 points.<br/>
Machine-read BI metadata without descriptions measured +2.0 (NOT PROVEN), and oracle selection lost -8.6 points against sending the full 22 KB blob.</i>

</div>

## Try it

Nothing installed, no API key, no network:

```bash
uvx contextlift demo
```

![contextlift demo: offline loop on a seven-row warehouse](docs/assets/demo.gif)

`contextlift demo` builds a seven-row warehouse in `/tmp/contextlift-demo`, runs
six questions with and without one business rule, and prints the paired verdict
plus three copy-paste follow-up commands. The model answers are canned and the
output says so on screen; the SQL execution, paired interval, and safety verdict
are the real code. Measured on a fresh clone: the first run takes about 14
seconds while `uv` warms its cache, and every run after takes about 0.17
seconds.

For the headline measurement on public [BIRD](https://bird-bench.github.io/)
data, clone and run one target (under one second, offline):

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

**What contextlift is (and is not).** It is not a text-to-SQL agent and not a
semantic layer. It measures the agent and context you already have by executing
both SQL queries against your database, comparing row sets under SQL semantics
(column-order independent, multiset unless ordered, float tolerant, NULL-safe),
and running a paired McNemar test on held-out questions so you know whether a
context edit is a `REAL GAIN`, `NOT PROVEN`, or a regression.

## What you get on every context change

Every screenshot below is rendered directly from real `contextlift` CLI output
against a local DuckDB warehouse.

### 1. Pull-Request Gate Bot (`contextlift pr-summary`)

Posts one idempotent GitHub PR comment combining the held-out verdict, strict
vs `--extra-columns tolerate` accuracy, cross-domain Conflict Radar warnings,
and `filename:line` AST-attributed rule diffs showing which line helped and
which line broke a working question.

![contextlift pr-summary GitHub pull request comment showing REAL GAIN, Conflict Radar, and AST-attributed rule diffs](docs/assets/pr-summary.png)

### 2. Portable Three-Band Verdict Report (`contextlift bundle`)

Compiles a workspace run into one standalone `verdict.html` with Band 1
Executive Summary (held-out headline and `SAFE`/`MIXED` safety banner), Band 2
Steward View, and folded Band 3 engineer forensics.

![contextlift bundle three-band verdict.html showing REAL GAIN on held-out questions and MIXED safety banner](docs/assets/verdict-bundle.png)

### 3. Business Steward Review Pack (`contextlift review --html --db`)

Translates SQL candidates (including multi-CTE formulas, `JOIN ... ON`
exclusions, and SCD-2 effective-date joins) into plain-English contracts beside
masked sample outputs so domain stewards sign off on definitions without reading
SQL. Pair with `contextlift lint --db` to verify quoted enum literals against
live warehouse values before paying for a round.

![contextlift review --html Business Steward review pack showing plain-English SCD-2 contract and sample output](docs/assets/steward-review.png)

## Works with your stack

| Layer | Supported out of the box | How you plug it in |
|---|---|---|
| **Warehouses (`--db`)** | DuckDB (`duckdb://` or `.duckdb`), SQLite, BigQuery (`bq://`) | Core runs stdlib-only on SQLite; add `.[duckdb]` for local Parquet/CSV warehouses or `.[bigquery]` for cloud estates |
| **Text-to-SQL agents** | OpenAI, Claude, Gemini, dbt, Wren, Vanna, or any custom SQL agent | Pass offline CSV/JSON predictions (`--predictions-control` / `--predictions-treatment`), wrap any CLI via `--backend command`, or use built-in Gemini / BigQuery CA runners |
| **Context formats** | Markdown rules, YAML/JSON schemas, LookML, Knowledge Catalog | Point `--spec` at a Git directory of rules/schemas, inspect BI description coverage via `semantic --lookml`, or pull/push catalog pages |
| **AI coding assistants** | Claude Code, Gemini CLI, Codex / generic CLI agents | Ships synced host guides in [`.claude/skills/contextlift/SKILL.md`](.claude/skills/contextlift/SKILL.md), [`.gemini/extensions/contextlift/GEMINI.md`](.gemini/extensions/contextlift/GEMINI.md), and [`AGENTS.md`](AGENTS.md) |

## CI PR gate in 15 lines

Add `.github/workflows/context-gate.yml` to your context repository to lint
rules, verify live DuckDB/SQLite enums, check answer-key health, and post the
PR summary comment automatically:

```yaml
name: context-gate
on: [pull_request]
permissions: { contents: read, pull-requests: write }
jobs:
  gate:
    uses: moutasemalakkad/context-lift/.github/workflows/contextlift-pr-gate.yml@v0.2.1
    with:
      spec-dir: spec/
      domain: finance
      golds-csv: eval/golds.csv
      db-path: eval/warehouse.duckdb
      strict-report: eval/round_strict.json
      tolerate-report: eval/round_tolerate.json
```

See [`.github/workflows/contextlift-pr-gate.yml`](.github/workflows/contextlift-pr-gate.yml)
for all inputs (all evaluation flags are optional; `spec-dir` alone runs static
lint and Conflict Radar).

## Three contrarian findings (and everything measured so far)

Every headline row lives in [`docs/assets/results.json`](docs/assets/results.json)
and is recomputed from committed outputs by `tests/test_results_chart.py`. Full
statistical notes (Tango score intervals vs v0.1.0 Wald intervals, and
per-question vs per-answer denominators) live in
[docs/CASE_STUDY.md](docs/CASE_STUDY.md#statistical-notes-paired-intervals-and-question-level-denominators).

| where the context came from | questions | per-question lift (95% CI) | ruling |
|---|---|---|---|
| BIRD evidence sentences, 3 databases (`make example-bird`; K=1, no holdout split) | 39 | 30.8% to 53.8%, **+23.1** [+1.2, +43.6] | REAL GAIN, p=0.0352 |
| BIRD evidence sentences, 11 databases (`make example-bird-enterprise`; 25.4% selective coverage, oracle table routing) | 65 | **+18.5** [+4.6, +32.7] | REAL GAIN, p=0.0044 |
| verified-query worked examples, 97-table warehouse ([`examples/beaver`](examples/beaver); hand-written rules scored -0.7 on working set) | 69 | **+10.1** [+0.2, +21.8] | REAL GAIN, p=0.0391 |

Three results that changed what we build (each one schema, one model, one run):

1. **Why a 22 KB blob beat oracle retrieval** ([`docs/evidence/blob-vs-selection.txt`](docs/evidence/blob-vs-selection.txt)):
   Across 450 BIRD questions x 3 reps, handing the model only its own oracle
   evidence sentence lost **-2.2 points** per question overall (`25 fixed / 35
   broke`, `[-5.9, +1.4]`, `NOT PROVEN`) against sending every sentence for the
   database. On Toxicology alone, oracle selection lost **-8.6 points** per
   question (`7 fixed / 19 broke` of 139, `[-17.0, -0.8]`, `p = 0.0290`, **REAL
   LOSS**). Short curated domain packs often beat aggressive per-question
   retrieval.
2. **Undescribed BI exports measure flat** ([`examples/thelook/lookml-arm/round-2026-09-12.txt`](examples/thelook/lookml-arm/round-2026-09-12.txt)):
   Reading a public LookML model where 0 of 9 metrics carried written
   descriptions yielded **+2.0 points** (`p = 0.6875`, `NOT PROVEN`) and broke 2
   working answers (note: that 2022 LookML export also carries a legacy
   `orders.id` vs `orders.order_id` mismatch). Check description share for free
   with `contextlift semantic --lookml <repo>` before betting on an automated
   export.
3. **Self-Route rarely escalates** ([`docs/evidence/self-route.txt`](docs/evidence/self-route.txt)):
   Asking the model to escalate when context is missing triggered on only **2 of
   139 questions escalated, 1.4%**, and firmer wording did not raise the rate
   (caveat: no positive control with required context stripped was included to
   verify `INSUFFICIENT` fires).

> **Retraction record (2026-12-02):** An earlier v0.1.0 worked-examples class
> ablation ([`docs/evidence/classes-thelook-cost.txt`](docs/evidence/classes-thelook-cost.txt))
> was **WITHDRAWN** after finding a `_cmd_classes` scoring bug. Rather than
> deleting the error quietly, the full postmortem and archived numbers remain in
> [docs/CASE_STUDY.md](docs/CASE_STUDY.md#the-22-worked-examples-were-costing-27-points-2026-09-14-withdrawn).

## How the loop works

```mermaid
flowchart LR
    C["<b>context</b><br/>markdown · catalog · BI model"]:::src
    K["<b>answer key</b><br/>mine -> gate -> split"]:::src
    A["<b>two arms</b><br/>same questions,<br/>one difference"]:::core
    G["<b>generate</b><br/>run or import predictions"]:::core
    S["<b>score</b><br/>execute both queries,<br/>compare row sets"]:::core
    B["<b>ablate</b><br/>paired test,<br/>95% Tango CI"]:::core
    V(["<b>REAL GAIN</b><br/>or <b>NOT PROVEN</b>"]):::out
    C --> A
    K --> A
    A --> G --> S --> B --> V
    classDef src fill:#ddf4ff,stroke:#0969da,stroke-width:1px,color:#0a3069
    classDef core fill:#f6f8fa,stroke:#57606a,stroke-width:1px,color:#1f2328
    classDef out fill:#dafbe1,stroke:#1a7f37,stroke-width:2px,color:#0a3622
```

Eight core verbs complete one measurement:

| command | what it does |
|---|---|
| `doctor` | check the machine and credentials before starting |
| `gate` | audit the answer key for defects before spending anything |
| `split` | reserve held-out questions to be read once at the end |
| `lint` | catch contradictions, dead rules, and invalid live enum values before a round |
| `round` | generate (or import), score, and compare both arms in one command |
| `bundle` | write the three-band `verdict.html` report from the workspace |
| `next` | inspect the workspace and print the exact next command |
| `demo` | run the complete loop offline on a seven-row database |

`contextlift --help` lists those eight. Specialized stage commands (`log`,
`mine`, `review`, `attribute`, `pr-summary`, `estate-shape`, `history`,
`catalog-*`) are available through `contextlift --help-all`.

**Three guardrails enforced by the CLI:**
1. **Repeat every arm (`--reps 3`):** temperature 0 is not reproducible; one run
   is a sample, not a measurement.
2. **Baseline before curation:** the only honest reference for what curation
   added, and impossible to recover afterward.
3. **Hold questions out (`split`):** scoring on curation questions measures fit,
   not generalization; `round` and `bundle` separate working from reserved
   questions and track holdout looks.

## Install

Core is pure Python standard library over SQLite:

```bash
uv tool install contextlift                       # or: pip install contextlift
pip install "contextlift[duckdb,yaml]"            # recommended for local DuckDB + YAML specs
pip install "contextlift[bigquery,gemini,catalog]" # optional Google Cloud & LLM extras
```

Developing from a fresh clone? `make install && make test` runs the full fast
suite offline with no credentials (verified by `tests/test_fresh_clone.py`). See
[CONTRIBUTING.md](CONTRIBUTING.md) for `.venv` activation and optional extra
details.

## Documentation

| guide | when to read it |
|---|---|
| [QUICKSTART](docs/QUICKSTART.md) | 5-minute local DuckDB/SQLite path plus enterprise BigQuery query-log mining |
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

## Repo layout

```
src/context_lift/   the package: 8 core verbs plus stage commands (`contextlift --help-all`)
tests/              offline test suite (no cloud, no key, no network)
examples/           beaver, bird, demo, kaggledbqa, onboarding, thelook
docs/               methodology, case study, guides, and committed evidence logs
docs/assets/        forest plots, social card, UI screenshots, and chart scripts
scripts/            chart builders, host-guide sync, and estate helper scripts
deploy/             Cloud Run job template for long-running rounds
```

## License

Apache-2.0. Copyright 2026 Moutasem Akkad. See [LICENSE](LICENSE) and
[NOTICE](NOTICE).
