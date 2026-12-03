---
name: contextlift
description: Measure whether written business context makes a data agent more accurate, on questions nobody wrote the context from. Use when someone asks whether their catalog, glossary, semantic layer or prompt rules actually help a text-to-SQL agent, when they want a defensible before-and-after number, or when they have an evaluation set and no idea whether it is any good.
---

# Measuring what written context is worth

This skill drives the `contextlift` command. It does not replace it.

**Every guard lives in the command, not here.** The budget, the count of holdout
reads, the forbidden-project list, and the two typed confirmations are enforced
inside the CLI, and `ask_tty` reads them from `/dev/tty` rather than from stdin.
So a host agent cannot approve a paid run or a second holdout read on the user's
behalf, whatever it is asked to do. That is deliberate. Do not try to work around
it; report the refusal and let the person type.

## Say the cost before any paid step

Every command that spends money prints a cost sheet first. Show it to the person
and wait. Do not pass `--yes` unless they asked for it in this conversation, and
never pass `--force`.

Free: `contextlift demo`, `contextlift split`, `contextlift arms`, `contextlift classes`,
`contextlift leak`, `contextlift build-examples`, `contextlift worklist`, `contextlift share`,
`contextlift next`, `contextlift eval-room`, `contextlift spec-push --dry-run`.

Cents: `contextlift gate` (it runs every gold once), `contextlift spec-push`,
`contextlift catalog-rollback`, `contextlift sentinel`.

Dollars: `contextlift round`, `contextlift generate`, `contextlift review --draft`, and
`contextlift mine` when it drafts questions.

## The one thing that goes wrong most

**A number that looks good and means nothing.** The three ways it happens, and what
the tool does about each:

- The answer key is wrong. `gate` audits it first, with 12 defect classes. A
  benchmark's own published golds failed it at 52.8% once. Run `gate` before
  believing any score.
- The lift was measured on the questions the context was written from. `split`
  seals a reserved set and the verdict prints OVERFIT when the working set moved
  and the reserved one did not.
- The set is too small to show anything. The verdict says UNDERPOWERED and prints
  how many questions would be needed. **UNDERPOWERED is not a failure and not a
  bug. Do not suggest re-running it to get a different word.**

## A count is not a cause. Read the pairs.

The lever prints something like "16 of 28 failures are COLUMN_COUNT: worked
examples". That is a **count**. It is not a diagnosis, and its own last line
says so: "Read three failing pairs side by side before writing anything."

Do that. On 2026-09-10 it changed the answer completely. The count said write
16 worked examples. The pairs showed one shared cause behind 13 of them:

    question: "return rate by department"
    gold:     department, return_pct
    model:    department, returned, non_cancelled, return_pct

Every rate question returned the answer AND the numerator and denominator it
came from. One convention, one written rule line, not sixteen examples.

So before writing anything, read the failing pairs and ask: **is there one
cause behind many of these?** A host agent handed "write 16 examples" will
write 16 examples, and sixteen items nobody needed are sixteen things to
maintain and sixteen chances to leak a scored question.

Two more things the pairs tell you that the count cannot:

- **Whether the answer key is at fault.** A gold returning columns the
  question never names is under-specified, and a worked example papers over
  it. `gate` already warns about this as MISSING_PROJECTION. Fix the gold
  instead.
- **Whether a metric is already declared somewhere.** If the estate has
  LookML, dbt, Cube or an Apache Ossie file, the convention may be written
  down already. `contextlift semantic` reads it, and a declared metric beats a
  rule somebody has to remember to write.

## Start here

    contextlift demo

No key, no cloud, 0.14 seconds. Show a person what a round looks like before
asking them for credentials.

## The loop

    contextlift next --workspace .

`next` reads the workspace and prints the one command to run now, with why. Prefer
it over choosing a command yourself: it knows which stage the person is at and
what the last run said.

The stages, in order:

1. `contextlift mine` or write questions, then `contextlift review` them into a gold set
2. `contextlift gate --db ... --golds golds.csv`: audit the answer key. Read the flagged rows.
3. `contextlift split --golds golds.csv`: seal the reserved set
4. `contextlift round --golds ... --spec ... --db ...`: two arms, one verdict. It runs
   `contextlift lint` on the spec first and stops, at no cost, on a hard refusal
5. `contextlift worklist --run RUN.csv --spec DIR`: which context item to look at first
6. `contextlift classes --spec DIR --golds ...`: what a whole class of context is worth
7. `contextlift build-examples` if the lever says worked examples
8. write context, `git commit`, go back to 4

## Reading a verdict

The word comes first and the order matters: INVALID, then REAL GAIN or REAL LOSS,
then OVERFIT, then UNDERPOWERED, then NO CHANGE, then NOT PROVEN.

Always read three lines together, not the lift alone:

- **the gap**, working-set lift minus reserved lift. If its interval excludes zero
  the context fitted the questions it was written from.
- **how many questions the number rests on**, which is not how many were asked. A
  round once printed "23 questions" for a number resting on one.
- **lookups**. If answers "ran a stored example instead of writing SQL" they are
  excluded, and a large count means the arm was not measured as a text-to-SQL
  system at all.

## Three things only a person decides

These are the human-only Red Zones. A host agent may prepare the material for
each one and must stop there:

1. **Gold truth.** Which SQL is the right answer to a question. A model may
   draft a review (`review --draft`), and the verdict then carries the caveat
   until a person checks the rows and sets their `source` to `reviewed`. Never
   write or edit gold SQL, and never mark a row reviewed on a person's behalf.
2. **Business definitions.** What "revenue", "active" or "churned" means. Draft
   rules (`draft-rules`, `review --harvest`) are drafts; a person reads them
   before `context-write` installs them. A steward's decisions come back
   through `review --import-decisions`, not through an agent's guess.
3. **Holdout unseal and production promotion.** Reading the reserved questions
   and shipping the context that won. The second holdout read and every paid
   run already need a person at `/dev/tty`; promoting a context to a catalog or
   to production is a person's call too, whatever the verdict says.

## The v0.2.0 command surface

- Every command accepts `--json` and prints one JSON document on stdout, so
  read fields, never the prose.
- `--workspace DIR` goes before or after the command name, and `round` inside
  a workspace writes the same arms, reports and manifests `next`, `bundle`,
  `history`, `climb` and `triage` read.
- A `contextlift.yaml` beside the work supplies defaults (`db`, `spec`,
  `golds`, `budget`, `reps`, ...); a flag on the command line always wins.
- `--db` takes a SQLite path, `duckdb://FILE` or a bare `.duckdb` file, or
  `bq://BILLING[/PROJECT.DATASET]`.
- `contextlift lint --db SPEC` checks every quoted enum literal in the rules
  against the live column values; `--domain NAME` lints one domain of a
  multi-domain spec repo and the Conflict Radar names peer domains that
  define a term differently. `round --domain NAME` measures that scope.
- `contextlift round` lints its spec first and refuses on a hard lint refusal.
  `--allow-lint-refusals` runs anyway and records the waiver; only pass it
  when the person asked for it in this conversation.
- `contextlift review --html` writes `steward_review.html` for a business
  steward, and `review --import-decisions decisions.json` reads their
  decisions back as person-reviewed rows.
- `contextlift pr-summary --format markdown` turns a run's saved outputs into
  one pull-request comment.
- Free, offline tools: `contextlift scan` (secrets in the repo),
  `contextlift estate-shape`, `contextlift doc-coverage`,
  `contextlift resolvable-lift`, and `contextlift spec-schema` (reads
  INFORMATION_SCHEMA on BigQuery, so it needs a project).

## Never do these

- Do not read the reserved set to decide what to write next. That is what turns it
  into training data. The working set is for that.
- Do not pass `--force` to get a second holdout read.
- Do not quote a working-set lift as the result. It is labelled "fit on the working
  questions" for a reason.
- Do not put customer question text, SQL, or table names into a chat message, a
  ticket or a commit. `contextlift share` is the only way out of an estate: it sends
  counts, lengths, pass-or-fail and pseudonyms, and refuses the whole export if a
  real name survives into it.

## What the person should know before they start

A second model sees the workspace when this skill runs, and the workspace holds
their questions and their SQL. Say so.
