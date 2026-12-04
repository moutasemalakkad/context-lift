<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <img alt="contextlift: Context CI for AI SQL agents" src="docs/assets/hero-light.svg" width="860">
</picture>

**GitHub-native Context CI for AI SQL agents, dbt semantic layers, and enterprise data warehouses.**

[![Live Demo](https://img.shields.io/badge/Live_Demo_%E2%86%92-GitHub_Pages-238636?style=flat-square)](https://moutasemalakkad.github.io/context-lift/)
[![test](https://img.shields.io/github/actions/workflow/status/moutasemalakkad/context-lift/test.yml?style=flat-square&label=tests)](https://github.com/moutasemalakkad/context-lift/actions/workflows/test.yml)
[![pypi](https://img.shields.io/pypi/v/contextlift?style=flat-square&color=1a7f37)](https://pypi.org/project/contextlift/)
[![license](https://img.shields.io/badge/license-Apache--2.0-0969da?style=flat-square)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-0969da?style=flat-square)](pyproject.toml)
[![deps](https://img.shields.io/badge/core_deps-0_stdlib--only-1a7f37?style=flat-square)](pyproject.toml)

`uvx contextlift demo`

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/results-dark.svg">
  <img alt="Diverging forest plot of six measured contextlift runs with 95% paired Tango intervals showing proven gains (+10.1 to +23.1), null BI metadata (+2.0), and retrieval losses (-8.6)." src="docs/assets/results-light.svg" width="880">
</picture>

</div>

## See it in 10 seconds

<div align="center">
<img alt="contextlift 3-beat terminal showcase: Cross-Layer Conflict Radar, paired holdout evaluation with HMAC-SHA256 seal, and local stdio serve-mcp" src="docs/assets/demo.gif" width="880"><br/>
<sub>Real local DuckDB runs (zero API key, zero network). Try offline with zero install: <code>uvx contextlift demo</code> (canned answers, real SQL &amp; stats).</sub>
</div>

## What ships on every PR

![contextlift pr-summary GitHub pull request comment showing REAL GAIN, Cross-Layer Conflict Radar, Pareto deltas, and AST rule diffs](docs/assets/pr-summary.png)

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>Portable Verdict Bundle</strong> (<a href="https://moutasemalakkad.github.io/context-lift/verdict.html">open live</a>)<br/>
      Zero-JS <code>verdict.html</code> with held-out headline, <code>MIXED</code> safety banner, and HMAC-SHA256 integrity seal.<br/><br/>
      <img alt="contextlift bundle three-band verdict.html showing REAL GAIN, MIXED safety banner, and VERIFIED HMAC seal" src="docs/assets/verdict-bundle.png" width="100%">
    </td>
    <td width="50%" valign="top">
      <strong>Business Steward Review Pack</strong> (<a href="https://moutasemalakkad.github.io/context-lift/steward_review.html">open live</a>)<br/>
      Plain-English SQL contracts, FX/fiscal join rules, and PII-masked currency previews for non-SQL sign-off.<br/><br/>
      <img alt="contextlift review --html Business Steward review pack showing plain-English contract, 1 of 2 decided counter, and PII-masked currency preview" src="docs/assets/steward-review.png" width="100%">
    </td>
  </tr>
</table>

## Capabilities

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bento-dark.svg">
  <img alt="Six capabilities: Cross-Layer Conflict Radar, 6 Warehouses plus RLS, Any Agent or MCP Loop, Paired Holdout Stats, Non-SQL Steward Sign-Off, and HMAC Seal plus local stdio MCP" src="docs/assets/bento-light.svg" width="880">
</picture>
</div>

## Drop into CI in 12 lines

```yaml
# .github/workflows/context-gate.yml (uses action.yml)
on: [pull_request]
permissions: { contents: read, pull-requests: write }
jobs:
  context-ci:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: moutasemalakkad/context-lift@v0.3.0
        with: { spec-dir: spec/, dbt-dir: ., db-path: eval/warehouse.duckdb }
```

```yaml
# .pre-commit-config.yaml (uses .pre-commit-hooks.yaml)
repos:
  - repo: https://github.com/moutasemalakkad/context-lift
    rev: v0.3.0
    hooks: [{ id: contextlift-lint }]
```

## How `contextlift` compares

| Capability | `contextlift` | Generic LLM evals | Warehouse evals | Semantic layers |
|---|---|---|---|---|
| **SQL execution diff** (multiset, float/NULL-safe, no LLM judge) | Yes | LLM-as-judge | Single vendor | No |
| **Paired holdout stats** (exact McNemar, 95% Tango CI, look tracking) | Yes | Averages only | Pass rates | No |
| **Multi-warehouse** (DuckDB, SQLite, BQ; Postgres/Snowflake/Databricks `beta`) | Yes | Model-only | Single vendor | Query only |
| **Zero-LLM Cross-Layer Conflict Radar** (`dbt`, Snowflake, LookML, Ossie, Markdown) | Yes | No | No | Single layer |
| **AST rule blame, Steward HTML, HMAC-SHA256 seal & local stdio MCP** | Yes | No | No | Partial |

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-dark.svg">
  <img alt="Context CI pipeline: Context and Golds, Lint and Gate, Paired Arms, SQL Execution Diff, and Ship or Block" src="docs/assets/workflow-light.svg" width="880">
</picture>
</div>

## Install

```bash
uv tool install contextlift                                          # pure stdlib core over SQLite
pip install "contextlift[duckdb,yaml]"                               # DuckDB + YAML / dbt / Snowflake semantic specs
pip install "contextlift[postgres,snowflake,databricks,bigquery]"    # cloud warehouses (Postgres/Snowflake/Databricks beta)
```

---

<details>
<summary><b>Reproduce the public BIRD headline offline (under 1 second)</b></summary>

Clone on a fresh clone and run one target (`make install && make test` runs the full fast suite offline with zero credentials):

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

<details>
<summary><b>Three results that changed what we build &amp; 2026-12-02 retraction record</b></summary>

Every headline row lives in [`docs/assets/results.json`](docs/assets/results.json) and is recomputed from committed outputs by `tests/test_results_chart.py`. Full statistical notes live in [docs/CASE_STUDY.md](docs/CASE_STUDY.md#statistical-notes-paired-intervals-and-question-level-denominators).

| where the context came from | questions | per-question lift (95% CI) | ruling |
|---|---|---|---|
| BIRD evidence sentences, 3 databases (`make example-bird`; K=1, no holdout split) | 39 | 30.8% to 53.8%, **+23.1** [+1.2, +43.6] | REAL GAIN, p=0.0352 |
| BIRD evidence sentences, 11 databases (`make example-bird-enterprise`; 25.4% selective coverage, oracle table routing) | 65 | **+18.5** [+4.6, +32.7] | REAL GAIN, p=0.0044 |
| verified-query worked examples, 97-table warehouse ([`examples/beaver`](examples/beaver); hand-written rules scored -0.7 on working set) | 69 | **+10.1** [+0.2, +21.8] | REAL GAIN, p=0.0391 |

Three results that changed what we build (each one schema, one model, one run):

1. **Why a 22 KB blob beat oracle retrieval** ([`docs/evidence/blob-vs-selection.txt`](docs/evidence/blob-vs-selection.txt)): Across 450 BIRD questions x 3 reps, handing the model only its own oracle evidence sentence lost **-2.2 points** per question overall (`25 fixed / 35 broke`, `[-5.9, +1.4]`, `NOT PROVEN`) against sending every sentence for the database. On Toxicology alone, oracle selection lost **-8.6 points** per question (`7 fixed / 19 broke` of 139, `[-17.0, -0.8]`, `p = 0.0290`, **REAL LOSS**).
2. **Undescribed BI exports measure flat** ([`examples/thelook/lookml-arm/round-2026-09-12.txt`](examples/thelook/lookml-arm/round-2026-09-12.txt)): Reading a public LookML model where 0 of 9 metrics carried written descriptions yielded **+2.0 points** (`p = 0.6875`, `NOT PROVEN`) and broke 2 working answers (that 2022 LookML export also carries a legacy `orders.id` vs `orders.order_id` mismatch).
3. **Self-Route rarely escalates** ([`docs/evidence/self-route.txt`](docs/evidence/self-route.txt)): Asking the model to escalate when context is missing triggered on only **2 of 139 questions escalated, 1.4%** (caveat: no positive control with required context stripped was included).

> **Retraction record (2026-12-02):** An earlier v0.1.0 worked-examples class ablation ([`docs/evidence/classes-thelook-cost.txt`](docs/evidence/classes-thelook-cost.txt)) was **WITHDRAWN** after finding a `_cmd_classes` scoring bug. Full postmortem and archived numbers remain in [docs/CASE_STUDY.md](docs/CASE_STUDY.md#the-22-worked-examples-were-costing-27-points-2026-09-14-withdrawn).

</details>

<details>
<summary><b>8 core verbs, 13 docs &amp; repository layout</b></summary>

Eight core verbs complete one measurement: `doctor`, `gate`, `split`, `lint`, `round`, `bundle`, `next`, `demo`. `contextlift --help` lists those eight. Specialized stage commands (`init`, `ingest-failures`, `review`, `compile`, `serve-mcp` local stdio-only server, `suggest`, `verify-attestation`, `export-otel`, `attribute`, `pr-summary`, `estate-shape`, `history`, `catalog-*`) are under `contextlift --help-all`.

| guide | focus |
|---|---|
| [QUICKSTART](docs/QUICKSTART.md) | 5-minute local DuckDB/`dbt`/OpenAI/Claude path plus cloud warehouses |
| [WALKTHROUGH](docs/WALKTHROUGH.md) | two-round loop end to end, opening with a refusal before the win |
| [ONBOARDING](docs/ONBOARDING.md) | turning a warehouse and a blank file into a measured spec |
| [FORMATS](docs/FORMATS.md) | every CSV, JSON, `--spec`, and `--workspace` schema |
| [PRACTICES](docs/PRACTICES.md) | thirteen engineering practices beside their measurements |
| [METHODOLOGY](docs/METHODOLOGY.md) | paired test math, Tango intervals, and retraction rules |
| [CASE_STUDY](docs/CASE_STUDY.md) | measured campaigns, negative results, and retraction record |
| [ATTRIBUTION](docs/ATTRIBUTION.md) | how one written line gets credited or blamed for a flip |
| [CONTEXT-SOURCES](docs/CONTEXT-SOURCES.md) | where knowledge belongs across rules, schemas, and catalogs |
| [SECURITY-AND-DATA](docs/SECURITY-AND-DATA.md) | fail-closed read-only rails, SSRF guard, HMAC-SHA256 seal, local stdio MCP |
| [COLD-RUN](docs/COLD-RUN.md) | proving the loop on an unseen dataset |
| [AUTHORING](docs/AUTHORING.md) | adding a warehouse or agent via structural Python protocols |
| [ROADMAP](docs/ROADMAP.md) | planned work and deliberate scope boundaries |

```
src/context_lift/   the package: 8 core verbs plus stage commands (`contextlift --help-all`)
tests/              offline test suite (no cloud, no key, no network)
examples/           beaver, bird, demo, kaggledbqa, onboarding, thelook
docs/               methodology, case study, guides, site showcase, and evidence logs
docs/assets/        hero banners, bento, forest plots, workflow diagrams, social card, screenshots
scripts/            chart builders, showcase generator, host-guide sync, and estate helpers
deploy/             Cloud Run job template for long-running rounds
```

Host guides: [`.claude/skills/contextlift/SKILL.md`](.claude/skills/contextlift/SKILL.md) · [`.gemini/extensions/contextlift/GEMINI.md`](.gemini/extensions/contextlift/GEMINI.md) · [`AGENTS.md`](AGENTS.md) · [`server.json`](server.json) · [`llms.txt`](llms.txt)

</details>

---

Apache-2.0 · Copyright 2026 Moutasem Akkad · [LICENSE](LICENSE) · [NOTICE](NOTICE) · [CONTRIBUTING](CONTRIBUTING.md)
