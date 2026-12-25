# Driving contextlift with an AI assistant

`contextlift` measures whether curated business context improves SQL agent execution accuracy on real databases and identifies what to fix next. The CLI is the sole interface; run `contextlift next --workspace DIR` whenever unsure what comes next.

For the full v0.4 command loop, cost tiers, and verdict rules, read [.claude/skills/contextlift/SKILL.md](.claude/skills/contextlift/SKILL.md).

## Operating rules

- **Always record runs**: Every command accepts `--json` (read fields, never parse prose; `doctor --json` outputs structured preflight/explain JSON) and `--workspace DIR` (or `CONTEXTLIFT_WORKSPACE`). A `contextlift.yaml` beside the work supplies defaults (`db`, `spec`, `golds`, `budget`, `reps`, `domain`, `curate`, `holdout`, `policy`), and CLI flags win. CI exporters: `--junit-out` on `gate`/`round`, `--format sarif` on `lint`/`scan`.
- **Bound untrusted SQL**: pass `--timeout 60` on SQLite and `duckdb` commands (`gate`, `score`, `ablate`, `round`); BigQuery defaults to 60 s and requires `--estimate-only` before paid `--budget USD` runs. Never raise `--max-bytes` silently.
- **Respect security rails**: never pass `--trust-config` without inspecting `contextlift.yaml`, never pass `--allow-lint-refusals` or `--yes` unless the user explicitly asked in this conversation, and never pass `--force` to bypass holdout read guards.
- **Protect the holdout**: run `gate --clean-out golds_clean.csv` then `split`. Never inspect `holdout.csv` during rule drafting (`triage`, `draft-rules`, `suggest`, `curate-examples`). Score holdout once at the end.
- **Report complete results**: always report lift + 95% Tango CI + McNemar p, the safety badge (`SAFE`, `MIXED`, `REGRESSION`) with every broken question ID, any caveats (single rep, model-reviewed golds, negative-lift `UNDERPOWERED`), and attestation signature status (`signed`, `certified`).

## Three human-only Red Zones

Prepare drafts and artifacts, then stop:

1. **Gold truth**: which SQL answers a question. Never write or edit gold SQL; steward approvals are bound to `sql_sha256` via `review --html` and `review --import-decisions`.
2. **Business definitions**: what a metric or status means. Human review is required before `context-write` installs drafted rules.
3. **Holdout unseal and production promotion**: reading reserved questions a second time, approving paid spend via `/dev/tty`, and compiling, pushing, or serving context in production (`compile`, `catalog-push`, `serve-mcp`).

## Quick loop

```sh
contextlift demo                                         # offline 30s demo ($0)
contextlift init --db warehouse.duckdb --dbt .           # starter config + schema
contextlift lint --spec spec/ --dbt . --db warehouse.duckdb
contextlift gate --db warehouse.duckdb --golds golds.csv --timeout 60 --clean-out golds_clean.csv
contextlift split --golds golds_clean.csv --out-curate-csv curate.csv --out-holdout-csv holdout.csv
contextlift round --db warehouse.duckdb --spec spec/ --golds golds_clean.csv --runner ... --budget 5 --out round.json --attestation-out .contextlift/attestation.json
contextlift bundle && contextlift pr-summary --report round.json
contextlift serve-mcp --spec spec/ --attestation .contextlift/attestation.json --require-signature
```
