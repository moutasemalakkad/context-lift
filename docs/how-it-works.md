# How it works

`contextlift` treats business context like application code. A change to a rule, dbt metric, semantic view, or worked example does not ship on intuition; it runs in a paired experiment against real SQL execution on a held-out question set.

## Two arms, one difference

Every `spec/` repository compiles into two strict arms:

| Arm | Name | Contents |
|:--|:--|:--|
| Control | **Arm 0d** | `spec/schema/` only: the physical table and column descriptions the estate already had. |
| Treatment | **Arm 1** | `spec/schema/` plus authored context: `rules/`, `authored/`, `vocabulary/`, `examples/`, and `relationships.yaml`. |

Because Arm 0d is a strict subset of Arm 1, any accuracy delta belongs exclusively to the authored context change. Giving Arm 0d zero schema descriptions would credit authored rules for baseline metadata the warehouse already carried.

## Execution accuracy and sealed holdouts

Every predicted query and every gold query runs read-only against your real database:

- Result sets are compared as normalized multisets (ordered when the gold query specifies `ORDER BY`), with `1e-5` relative float tolerance (`1e-12` absolute; integers and exact Decimals stay exact), `--timeout` (default `60` s), and `--row-cap` (default `10000` rows). Zero-row gold queries are excluded unconditionally (`GOLD_EMPTY` / `EMPTY_BOTH`) so missingness never depends on predicted SQL.
- `split` partitions the gold set deterministically by hash into a **working set (`curate.csv`)** for `triage`, `draft-rules`, `suggest`, and worked examples, and a **held-out set (`holdout.csv`)** recorded in `.contextlift/holdout_ledger.json`. Reading the holdout a second time requires interactive `/dev/tty` confirmation.

## Paired statistics, verdicts, and safety badges

Each question is answered by both arms, producing paired flips (`c` fixed, `b` broke) and question-level lift `100 * (c - b) / n`. For single-repetition runs (`K = 1`), `contextlift` computes an exact two-sided McNemar p-value and a 95% paired Tango score interval (`metrics.paired_difference_interval`, continuity-corrected). For multi-repetition runs (`K > 1`), it clusters repetitions at the question level: an exact sign-flip permutation test (`cluster_sign_flip_p`, exact up to 18 nonzero pairs with deterministic seeded Monte Carlo above that), a question-clustered paired interval (`cluster_paired_interval`), and Rao-Scott effective-sample-size (`n_eff`) clustered marginal CIs. Working-minus-holdout generalization gaps (`OVERFIT`) use the MOVER (Zou & Donner 2008) interval over the two paired intervals.

Every round emits one verdict word in strict precedence order:

| Verdict | Meaning |
|:--|:--|
| `INVALID` | A pre-flight or post-run gate failed (leakage, template twins, unwaived lint refusals, copied answer key, or insufficient power). Scores are not publishable. |
| `REAL GAIN` | Statistically significant positive lift (`p < 0.05`, `lift > 0`) on held-out questions with all gates passing. |
| `REAL LOSS` | Statistically significant negative lift (`p < 0.05`, `lift < 0`). The context harmed accuracy. |
| `OVERFIT` | Working set gained significantly and the working-minus-holdout gap interval excludes zero. More questions do not fix this. |
| `UNDERPOWERED` | Held-out set is too small to detect `--target-lift` even in the best case (6 unanimous flips is the smallest exact McNemar result at `p < 0.05`). |
| `NO CHANGE` | Held-out set had sufficient power and zero questions flipped in either direction. |
| `NOT PROVEN` | Held-out set had sufficient power, some questions moved, and `p >= 0.05`. |

Because positive average lift can hide regressions, every verdict also carries an independent safety badge (`ablate.safety_word`):

| Safety badge | Condition |
|:--|:--|
| `SAFE` | `0` held-out questions broke (`b == 0`). |
| `MIXED` | Positive net lift, but at least one previously working question broke (`c > b > 0`). Broken question IDs are printed beside the badge. |
| `REGRESSION` | Context broke at least as many questions as it fixed (`b >= c`, `b > 0`). |

Before making the first paid call, `round` runs six free refusal gates: table coverage, project match, resolvable lift, leakage and template twins, `lint` (including live `--db` enum checks), and budget/TTY confirmation. After a round, `attribute` scores 4 SQL-diff structural signals (table, column, literal/value, and SQL-pattern overlap via regex/token analysis rather than a full multi-dialect AST) to rank suspect rules, and `bisect` binary-searches the rule set to confirm causality empirically.

## Results

Every published number is pinned by a test in `tests/` to a committed run in `docs/evidence/` or `examples/`. The machine-readable source of truth is [docs/assets/results.json](assets/results.json).

| Context change | Questions | Lift, points [95% CI] | McNemar p | Verdict | Evidence |
|:--|:--|--:|:--|--:|:--|
| BIRD evidence sentences written by people, 3 databases (K=1, no holdout split) | 39 | **+23.1** [+1.2, +43.6] | 0.0352 | REAL GAIN | [examples/bird/run.py](../examples/bird/run.py) |
| BIRD evidence sentences, 11 databases (25.4% selective coverage, oracle table routing) | 65 | **+18.5** [+4.6, +32.7] | 0.0044* | REAL GAIN | [examples/bird/enterprise_result.json](../examples/bird/enterprise_result.json) |
| BEAVER verified-query worked examples, 97-table warehouse | 69 | **+10.1** [+0.2, +21.8] | 0.0391 | REAL GAIN | [examples/beaver/result.json](../examples/beaver/result.json) |
| LookML read into rules, no written descriptions | 102 | +2.0 [-4.8, +9.3] | 0.6875 | NOT PROVEN | [round-2026-09-12.txt](../examples/thelook/lookml-arm/round-2026-09-12.txt) |
| Oracle selection vs 22 KB blob, 3 databases | 450 | -2.2 [-5.9, +1.4] | 0.2451 | NOT PROVEN | [blob-vs-selection.txt](evidence/blob-vs-selection.txt) |
| Oracle selection vs 22 KB blob, Toxicology | 139 | -8.6 [-17.0, -0.8] | 0.0290 | REAL LOSS | [blob-vs-selection.txt](evidence/blob-vs-selection.txt) |
| Repairing quoted enum literals against live column values | 450 | +1.3 [-1.1, +3.9] | 0.3075 | NOT PROVEN | [repaired-literals.txt](evidence/repaired-literals.txt) |

\*On the 11-database BIRD run (`K=3`, 65 targeted questions), `15` questions flipped up across all 3 reps, `3` broke across all 3 reps, and `11` were unstable across reps. The table's `p = 0.0044` is the question-clustered majority-vote McNemar p-value recorded in `enterprise_result.json`; exact two-sided McNemar on the `15`/`3` unanimous flips alone is `p = 0.0075`, and the Tango interval `[+4.6, +32.7]` is recomputed directly from `15` fixed and `3` broke over `65` questions.

Reproduce the committed runs offline with zero keys and zero network:

```sh
make example-bird
make example-beaver
make example-bird-enterprise
make example-thelook
```

### Three observations that shaped `contextlift`

1. **Full 22 KB bundle vs. oracle retrieval (pooled NOT PROVEN; exploratory Toxicology subset).** Giving each question only its oracle-selected sentence instead of the full 22 KB bundle scored -2.2 points across 450 questions (`NOT PROVEN`) and -8.6 points `[-17.0, -0.8]` on Toxicology (7 fixed, 19 broke, nominal `p = 0.0290`, `REAL LOSS`; Holm-adjusted `p = 0.087` across the 3 databases; raw file prints `-7.7%` per-answer vs `-8.6` per-question). ([Run](evidence/blob-vs-selection.txt))
2. **Undescribed BI model (NOT PROVEN, confounded by schema mismatch).** Reading LookML straight into rules without human business descriptions scored +2.0 points over 102 held-out questions (`p = 0.6875`, `NOT PROVEN`), and carried a silent schema mismatch (`orders.id` vs BigQuery `orders.order_id`). ([Run](../examples/thelook/lookml-arm/round-2026-09-12.txt))
3. **Escalation prompt without control (single observation).** Instructed to reply `INSUFFICIENT` rather than guess, the model escalated on only 2 of 139 questions (1.4%, with no positive control to separate refusal from prompt ignoring). ([Run](evidence/self-route.txt))

On the 97-table BEAVER warehouse, hand-written rules scored -0.7 points on the working set; switching to leak-checked verified-query worked examples (3 template twins banned) delivered +10.1 points `[+0.2, +21.8]` (`p = 0.0391`, `REAL GAIN`, 1 regression `dw_247`).

### Retraction postmortem (`WITHDRAWN`)

An earlier v0.1.0 class ablation on `thelook` reported a worked-examples penalty (`-27.0 points [-37.8, -16.2]` and `-24.3 points [-34.8, -13.9]`, with cost per correct answer halving from `$0.0004` to `$0.0002`). Those figures were **WITHDRAWN** on 2026-12-02 (v0.2.0):

- **Root cause**: `_cmd_classes` scored raw `CaApiRunner` replies without calling `_lookups()`, grading 22 Conversational Analytics `matchedQuery` hits (`pred_sql=None`, `matched_example` set) as `0/22` `PRED_ERROR`.
- **Scope**: that run was one schema, one model, one repetition, and carried the scoring bug above.
- **Record**: the raw run stays committed in [docs/evidence/classes-thelook-cost.txt](evidence/classes-thelook-cost.txt) and the full postmortem is archived in [docs/research/CASE_STUDY.md](research/CASE_STUDY.md).

### Research archive

For long-form proofs and campaign narratives, see [Case study](research/CASE_STUDY.md), [Walkthrough](research/WALKTHROUGH.md), [Methodology](research/METHODOLOGY.md), [Practices](research/PRACTICES.md), [Context sources](research/CONTEXT-SOURCES.md), [Onboarding](research/ONBOARDING.md), and [Roadmap](research/ROADMAP.md).
