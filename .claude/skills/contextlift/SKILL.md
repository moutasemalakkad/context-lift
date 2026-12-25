---
name: contextlift
description: Measure whether written business context makes a data agent more accurate on real SQL execution. Use when testing rules, dbt metrics, semantic views, LookML, or worked examples before merging, or auditing an evaluation gold set.
---

# Measuring what written context is worth

This skill drives the `contextlift` CLI. It does not replace it.

**All guards live in the command, not here.** Budget ceilings, holdout read counts, `CONTEXTLIFT_FORBIDDEN_PROJECTS`, `--trust-config` for YAML commands, and `/dev/tty` confirmations are enforced inside `contextlift`. A host agent cannot approve a paid run or a second holdout read on a user's behalf; report any refusal and let the person decide.

## Start here and follow `next`

```sh
contextlift demo                         # offline 30s demo on SQLite, $0
contextlift next --workspace .contextlift
```

Every command accepts `--json` (read fields, never parse prose; `doctor --json` emits structured preflight/explain JSON) and `--workspace DIR` before or after the verb. A `contextlift.yaml` beside the work supplies defaults (`db`, `spec`, `golds`, `budget`, `reps`, `domain`, `curate`, `holdout`, `policy`), and `--db` accepts SQLite, `duckdb://`, `bq://`, `postgresql://`, `snowflake://`, or `databricks://`. CI exporters support `--junit-out` (`gate`, `round`) and `--format sarif` (`lint`, `scan`). Show the cost sheet before any paid call; never add `--yes` or `--allow-lint-refusals` unless the user asked in this conversation, and never pass `--force`.

- **Free**: `demo`, `doctor`, `init`, `xray`, `lint`, `split`, `arms`, `leak`, `build-examples`, `worklist`, `estate-shape`, `resolvable-lift`, `pr-summary`, `bundle`, `verify-attestation`, `export-otel`, `compile`, `serve-mcp`, `scan`, `share`, `next`.
- **Cents**: `gate` (runs every gold once), `ingest-failures --db`, `review --html --db`, `review --diff --db`, `spec-push`, `sentinel`.
- **Dollars**: `round`, `generate`, `classes`, `bisect`, `review --draft`, `mine --write-questions`.

## Core v0.4 loop

1. **X-ray, bootstrap, and lint (`$0`)**: Run `contextlift xray --db warehouse.duckdb` to surface live SQL traps (`NUMBER STORED AS TEXT`, `FAN-OUT JOIN`, `ORPHAN JOIN`, `CASE / DEAD ENUM`) into `xray/forks.csv` with 0 LLM calls. Run `contextlift init --db warehouse.duckdb --dbt .` then `contextlift lint --spec spec/ --dbt . --db warehouse.duckdb` and fix all hard refusals before spending money.
2. **Pick answers and audit golds**: Collect via `xray/forks.csv`, `init --sql-dir`, `ingest-failures`, or `mine`, or compare two prediction CSVs with zero upfront golds via blinded `review --diff ctrl.csv treat.csv --db warehouse.duckdb --html` and `review --sheet diff_review/diff.csv --import-decisions decisions.json --verdict`. For full gold sets, send `review --html` to a business steward, import SQL-hash-verified decisions via `review --import-decisions decisions.json`, and run `gate --db warehouse.duckdb --golds golds.csv --timeout 60 --clean-out golds_clean.csv` (17 defect classes including `TEXT_NUMERIC_SORT`, 4 warnings) before believing any score.
3. **Seal the split**: `split --golds golds_clean.csv` creates disjoint working (`curate.csv`) and reserved (`holdout.csv`) halves.
4. **Measure and attest**: `round --db warehouse.duckdb --spec spec/ --golds golds_clean.csv --runner ... --budget USD --out round.json --attestation-out .contextlift/attestation.json` (or replay CSVs at `$0`).
5. **Diagnose on working set only**: **A count is not a cause.** Read three failing pairs side by side before writing anything and ask: is there one cause behind many of these? Check whether the gold itself was under-specified (`MISSING_PROJECTION`: Fix the gold instead) or already defined in dbt, LookML, Snowflake, or Ossie (a declared metric beats a rule somebody has to maintain). Use `triage`, `attribute`, `bisect`, and curate-only `suggest`.
6. **Publish or serve**: `bundle` (`verdict.html`), `pr-summary`, `compile`, or `serve-mcp --spec spec/ --attestation .contextlift/attestation.json --require-signature` (supports `CONTEXTLIFT_VERIFY_KEYS` keyring rotation and `--max-age-seconds`).

## Reading verdicts

Precedence order: `INVALID`, `REAL GAIN` / `REAL LOSS`, `OVERFIT`, `UNDERPOWERED`, `NO CHANGE`, `NOT PROVEN`. Always report four facts together:

- **Lift + 95% Tango CI + McNemar p**, alongside **safety badge** (`SAFE`, `MIXED`, `REGRESSION`) and every broken question ID.
- **Generalization gap** (working lift minus holdout lift).
- **Questions scored** vs asked, plus stored-example **lookups** excluded from SQL generation accuracy.
- **Caveats**: single rep (`K=1`), model-drafted golds, waived lint refusals, or negative-lift regressions. **UNDERPOWERED is not a failure. Do not suggest re-running it** to hunt for another word.

## Three human-only Red Zones

Prepare the material and stop; never decide or mark decided on a person's behalf:

1. **Gold truth**: which SQL answers a question. Never write or edit gold SQL; `review --draft` requires human audit.
2. **Business definitions**: what a metric or status means. Drafts (`draft-rules`, `suggest`) require human approval before `context-write`.
3. **Holdout unseal and promotion**: second holdout reads, paid spend, and pushing or serving winning context in production.

## Never do these

- Never read the reserved holdout set to decide what to write next; that is what turns it into training data. Never quote working-set lift as the result.
- Never pass `--force` to bypass holdout read limits or `--trust-config` without inspecting `contextlift.yaml`.
- Never copy customer SQL, questions, or table names into chat messages or commits; use `contextlift share` and `contextlift scan`.

## Workspace disclosure

Tell the user before starting that a second model sees the workspace (including questions and SQL) whenever this skill runs.
