<div align="center">

<h1>contextlift</h1>

**Measure whether your written business context makes an AI SQL agent more accurate.**

[![test](https://github.com/moutasemalakkad/context-lift/actions/workflows/test.yml/badge.svg)](https://github.com/moutasemalakkad/context-lift/actions/workflows/test.yml)
[![pypi](https://img.shields.io/pypi/v/contextlift.svg)](https://pypi.org/project/contextlift/)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

[Try it](#try-it) · [Quickstart](docs/QUICKSTART.md) · [Walkthrough](docs/WALKTHROUGH.md) · [Method](docs/METHODOLOGY.md) · [Results](docs/CASE_STUDY.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/results-dark.svg">
  <img alt="Accuracy gain from written business context across three measured runs, with 95% paired intervals. All three runs on context people wrote gain between 10.1 and 23.1 points per question." src="docs/assets/results-light.svg" width="780">
</picture>

<i>Every run this project has measured. Prose a person wrote pays, every time.<br/>
The same kind of metadata, read out of a BI tool by a machine, does not.</i>

</div>

## Try it

Nothing installed, no API key, no network:

```bash
uvx contextlift demo
```

That builds a seven-row warehouse in a temporary directory, answers six
questions twice, and prints the verdict. The model answers in it are canned and
it says so on screen.

For the headline measurement on public [BIRD](https://bird-bench.github.io/)
data, clone and run one target. About one second.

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

## What that number is

Most of the accuracy in an enterprise text-to-SQL system does not come from the
model. It comes from someone writing down what the business means: the default
reporting grain, which rows to exclude, how each metric is defined. This tool
measures whether that writing-down was worth it.

**What it is not.** Not a text-to-SQL agent and not a semantic layer. It does
not answer questions and it does not write your context. It measures the agent
and the context you already have, and says whether the difference between them
is real or noise.

The run above is 39 questions over three [BIRD](https://bird-bench.github.io/)
databases. Predictions are generated once and committed, so it prints the same
numbers on your machine as on mine. `tests/test_readme_numbers.py` recomputes
every figure in that block from those predictions and fails if the two ever
disagree.

**What made the difference.** BIRD ships one human sentence per question,
decoding a business phrase into a filter or a formula: *"meetings in 2020 refers
to type='Meeting' where YEAR(event_date)=2020"*. That sentence is not in the
schema. It is what a data catalog is supposed to hold, and writing it down
lifted execution accuracy by 23.1 points.

**What the verdict word is for.** `REAL GAIN` is printed only when the paired
test clears 0.05 on questions held back from curation. When a round cannot
resolve the effect it was looking for, the word is `NOT PROVEN` and the number
beside it is not a result. Expect to see both on your own data: that is the
tool working, not failing.

## Everything measured so far

| where the context came from | questions | lift | ruling |
|---|---|---|---|
| BIRD evidence sentences, 3 databases (`make example-bird`; K=1, no holdout split) | 39 | 30.8% to 53.8%, **+23.1** [+1.2, +43.6] | REAL GAIN, p=0.0352 |
| BIRD evidence sentences, 11 databases (`make example-bird-enterprise`; 25.4% selective coverage, oracle table routing) | 65 | **+18.5** [+4.6, +32.7] | REAL GAIN, p=0.0044 |
| verified-query worked examples, 97-table warehouse ([`examples/beaver`](examples/beaver); hand-written rules scored -0.7 on working set) | 69 | **+10.1** [+0.2, +21.8] | REAL GAIN, p=0.0391 |

Every lift above is **per question** (`100*(fixed - broke)/n`), with its 95%
paired interval. The interval is the paired score interval (Tango's, with a
continuity correction) that `ablate` prints from v0.2.0 on. Earlier releases
printed the unadjusted Wald interval, which covers well under 95% at these
sizes, so every interval on this page was recomputed from the same fixed and
broke counts; no count, p-value or ruling changed. Answering one question
three times gives three answers, not three independent facts, so a per-answer
figure has a larger denominator and a
narrower interval (on BEAVER, per-answer accuracy moved from 5.3% to 15.0%,
+9.7 points over 207 answers; per question, 8 fixed and 1 broke of 69 is +10.1
points). The two levels are not interchangeable, so this table uses per-question
figures throughout. Note the boundary conditions printed in each row:
`example-bird` is a single repetition (K=1) with no holdout split,
`example-bird-enterprise` covers 25.4% of the fresh holdout (65 of 256
questions) under oracle table routing, and BEAVER's gain came from
verified-query worked examples after hand-written rules measured -0.7 points.

Each row lives in [`docs/assets/results.json`](docs/assets/results.json) and
names the committed file its numbers come from, plus the test that pins that
file. `tests/test_results_chart.py` re-reads every source and fails if a row
and its source disagree, or if a question-level lift diverges from
`100*(fixed - broke)/n`, so the chart cannot drift from the data. Larger
uncommitted or null rows are described in [docs/CASE_STUDY.md](docs/CASE_STUDY.md)
rather than drawn here: a 596-question warehouse holdout, the same 11-database
study read per answer instead of per question, and a round on a BI model whose
metrics carried no written descriptions.

That last one answers the question every customer asks first: *can't you just
read my BI tool?* The answer turns on one number, the share of metrics with a
description, and `contextlift semantic --lookml <repo>` prints it for free
before anyone spends anything.

## Four results that changed what we build

The table above is the tool agreeing with the plan. These four did not, and
each one redirected a round (the first has since been withdrawn after finding a
scoring bug in `_cmd_classes`). Every row links the committed run output it was
read from.

| measured | result |
|---|---|
| 22 worked examples, one class removed at a time ([run output](docs/evidence/classes-thelook-cost.txt)) | **WITHDRAWN 2026-12-02.** Previously published as -27.0 points [-37.8, -16.2] (66% without them against 39% with, 21 fixed and 1 broke), -24.3 points in an earlier run, and a cost-per-correct drop from $0.0004 to $0.0002. `_cmd_classes` omitted `_lookups()` and graded 22 CA API `matchedQuery` hits as 0/22 `PRED_ERROR`, invalidating those figures until re-measured live with the fixed `_cmd_classes`. |
| oracle retrieval against sending the whole 22 KB blob, 450 BIRD questions x 3 reps ([run output](docs/evidence/blob-vs-selection.txt)) | the blob won. **-2.2 points** per question overall (25 fixed / 35 broke of 450, [-5.9, +1.4], NOT PROVEN; v0.1.0 printed per-answer -1.6%). On Toxicology alone **-8.6 points** per question (7 fixed / 19 broke of 139, [-17.0, -0.8], p = 0.0290, **REAL LOSS**; per-answer -7.7%). 19 questions broken by receiving only their own evidence sentence. |
| a BI model's metric definitions, read out by machine ([run output](examples/thelook/lookml-arm/round-2026-09-12.txt)) | 0 of 9 metrics carried a written description. **+2.0 points**, p=0.6875, NOT PROVEN, and 2 questions that were right without it came back wrong. Caveat: the 2022 LookML source also has a legacy schema mismatch (`orders.id` in `examples/thelook/lookml-arm/rules/00-from-lookml.md` vs `orders.order_id` on BigQuery). |
| Self-Route: send less and let the model ask for more ([run output](docs/evidence/self-route.txt)) | **2 of 139 questions escalated, 1.4%**. A firmer instruction did not raise the rate, so there is no escalation to price. Caveat: no positive control (questions with required context deliberately stripped) was included to verify the model triggers `INSUFFICIENT`. |

Each row is one schema, one model, one run. Row 1 is retained as an explicit
retraction rather than deleted silently, matching the withdrawal rule in
[docs/METHODOLOGY.md](docs/METHODOLOGY.md) section 4. Every section in
[docs/CASE_STUDY.md](docs/CASE_STUDY.md) ends by stating what it does not
establish.

## How it works

![contextlift demo: the whole loop on a seven-row warehouse, offline](docs/assets/demo.gif)

Measured on a fresh clone: the **first** run takes about 14 seconds, because
`uv` builds the virtual environment and caches bytecode. Every run after that
is about 0.17 seconds. The recording above is a warm run.

That is `contextlift demo`: the whole loop on seven rows of data, with no key,
no cloud and no network. The model answers in it are canned and it says so on
screen; the warehouse, the SQL execution, the paired test and the verdict are
the real code. Re-record it with `make demo-gif`.

```mermaid
flowchart LR
    C["<b>context</b><br/>catalog · BI model · markdown"]:::src
    K["<b>answer key</b><br/>mine → gate → split"]:::src
    A["<b>two arms</b><br/>same questions,<br/>one difference"]:::core
    G["<b>generate</b><br/>ask the agent, twice"]:::core
    S["<b>score</b><br/>run both queries,<br/>compare the rows"]:::core
    B["<b>ablate</b><br/>paired test,<br/>95% interval"]:::core
    V(["<b>REAL GAIN</b><br/>or <b>NOT PROVEN</b>"]):::out
    C --> A
    K --> A
    A --> G --> S --> B --> V
    classDef src fill:#ddf4ff,stroke:#0969da,stroke-width:1px,color:#0a3069
    classDef core fill:#f6f8fa,stroke:#57606a,stroke-width:1px,color:#1f2328
    classDef out fill:#dafbe1,stroke:#1a7f37,stroke-width:2px,color:#0a3622
```

An *arm* is the same questions answered under one condition. Two arms differ
only by the context the model was given, so the gap between them is what the
context was worth. Eight commands complete one measurement:

| command | what it does |
|---|---|
| `doctor` | check the machine can do the run at all |
| `gate` | audit the answer key for defects, before anything is spent |
| `split` | set aside questions to be read once, at the end |
| `lint` | refuse context that cannot help, before paying for a round |
| `round` | generate, score and compare both arms in one command |
| `bundle` | write the run and its evidence to a single HTML file |
| `next` | read the workspace and print the exact command to run next |
| `demo` | the whole loop on a toy database, offline |

`contextlift --help` lists those eight. `contextlift --help-all` lists all 53.

**Three rules the tool enforces rather than suggests.** *Run every arm more than
once* — temperature 0 is not reproducible, and on one engagement no single
repetition reached significance while the pooled three did (p=0.031). *Baseline
before curation* — it is the only number showing what curation was worth, and it
cannot be recovered afterwards. *Hold questions out* — scoring on the questions
that guided your curation measures how well you fitted them, so `climb` warns
unless you pass `--holdout`.

## What gets compared

Not SQL text. SQL results. The predicted query and the gold query both run
against a database, and the row sets are compared under SQL semantics:
column-order independent, multiset unless the gold has `ORDER BY`, float
tolerant to 4 decimals, NULL-safe. Two queries written differently that return
the same rows count as a match. This is the Spider/BIRD *execution accuracy*
metric.

The `gate` runs upstream and is separate: it audits the answer key itself,
because one broken gold question silently corrupts every score after it.

## Install

To run it on your own data:

```bash
uv tool install contextlift   # or: pipx install contextlift
contextlift demo              # check it works
```

To develop on it, from a clone:

```bash
make install                  # uv venv + editable install with dev deps, no cloud extras
source .venv/bin/activate     # the `contextlift` command lives here
make test                     # fast suite, no cloud, no key
```

`make test` runs green from a fresh clone with no credentials. That is checked
by `tests/test_fresh_clone.py`, not just claimed.

Every `make` target runs through `uv run` and works without activating. The
bare `contextlift` command does not — without that `activate` line, the first
command in either guide fails with *command not found*.

The core is Python standard library over SQLite. Cloud backends are optional:

```bash
uv pip install --python .venv/bin/python -e ".[bigquery]"   # --db bq://PROJECT/DATASET
uv pip install --python .venv/bin/python -e ".[gemini]"     # the LLM judge
uv pip install --python .venv/bin/python -e ".[catalog]"    # Google Knowledge Catalog
```

`--python .venv/bin/python` pins the interpreter. A `VIRTUAL_ENV` left over from
another checkout otherwise wins, and the extra lands there.

## Documentation

| read | when |
|---|---|
| [QUICKSTART](docs/QUICKSTART.md) | you want it running in three steps, the first one second long |
| [WALKTHROUGH](docs/WALKTHROUGH.md) | one real loop end to end, every command and its output |
| [ONBOARDING](docs/ONBOARDING.md) | you have a warehouse, an afternoon, and a blank file |
| [FORMATS](docs/FORMATS.md) | every CSV, JSON, `--spec` directory, and `--workspace` layout in one table |
| [PRACTICES](docs/PRACTICES.md) | thirteen practices, each printed beside the measurement that earned it |
| [METHODOLOGY](docs/METHODOLOGY.md) | why each number is computed this way, with citations and known limits |
| [CASE_STUDY](docs/CASE_STUDY.md) | every measured result, with the command that produced it |
| [ATTRIBUTION](docs/ATTRIBUTION.md) | how one written line gets credited or blamed for one question |
| [CONTEXT-SOURCES](docs/CONTEXT-SOURCES.md) | where each piece of knowledge belongs in a catalog, then the field notes from a live estate |
| [SECURITY-AND-DATA](docs/SECURITY-AND-DATA.md) | what leaves your estate and what does not |
| [COLD-RUN](docs/COLD-RUN.md) | proving the loop on a dataset nobody here has seen |
| [AUTHORING](docs/AUTHORING.md) | adding a warehouse or an agent: two protocols, and what a new one must not do |
| [ROADMAP](docs/ROADMAP.md) | what is wanted, and what is deliberately not planned, with the reasons |

`contextlift <verb> --help` is the reference for every verb and flag. It is
generated from the code, so it cannot disagree with the code.

Contributing: [CONTRIBUTING.md](CONTRIBUTING.md). Reporting a vulnerability:
[SECURITY.md](SECURITY.md). Everything runs offline, so `make install &&
make test` is the whole setup.

## Repo layout

```
src/context_lift/   the package: 53 commands, one per stage of the loop
tests/              the fast suite — no cloud, no key, no network
examples/           bird, beaver, thelook: each with its own README and runbook
docs/               methodology, results, security, and the two guides
scripts/            stage runners that are not verbs yet (LookML reader, convention miner)
docs/assets/        the README's chart and demo, and the script that draws them
deploy/             a Cloud Run job, for a round that outlives a laptop
```

## License

Apache-2.0. Copyright 2026 Moutasem Akkad. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
