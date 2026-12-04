# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Command-line entry point: the stages of an evaluation loop.

    semantic query a BI model    -> the business rules already written down
    mine     query history      -> candidate golds for a human to approve
    gate     a gold set         -> defects, before you trust any score
    split    golds              -> a stable curate/holdout split
    generate questions+context  -> an arm's predictions (arms differ only
                                   by context - the property ablate needs)
    score    predictions        -> accuracy with a confidence interval
    triage   one scored arm     -> what KIND of wrong, so curation has a target
    curate-examples gold pool   -> a leak-checked worked-example bank
    leak     golds + context    -> does the context contain the answers?
    ablate   two scored arms    -> what the context was worth (paired)
    climb    N scored arms      -> what each round of enrichment bought
    attribute two arms + rules  -> which rule broke/fixed which question

Original three commands: `score`, `gate`, `score-routing`.

All commands read CSV files; `score` and `gate` run against a database
(`--db` is a SQLite path or `bq://PROJECT[/DATASET]` for BigQuery),
`score-routing` needs no database at all — so the whole tool works from a
fresh clone with no cloud. On BigQuery every SQL command dry-runs its
statements first and prints the estimate before spending; `--budget` refuses
above it, `--estimate-only` stops there. `score` grades predictions and prints execution +
judge-adjusted accuracy with confidence intervals; `gate` audits a gold set
and exits non-zero if any gold is flagged, so it can guard a CI step;
`score-routing` grades table-routing predictions (which table should answer
the question) with the same rate-plus-interval reporting. The LLM judge stays
opt-in (--judge-gemini) to keep the default path cloud-free.

CSV formats:
- predictions:         columns id, question, gold_sql, pred_sql
- golds:               columns id, gold_sql
- routing predictions: columns id, question, gold_table, pred_table
- catalog (routing):   plain text, one valid dataset.table per line,
                       blank lines and #-comments skipped
- questions (generate, curate-examples, leak): columns id, question, gold_sql
- example bank (curate-examples -> generate --examples): JSON {id: text}
- saved report (score --save-report -> ablate/climb --*-report): JSON
"""
from __future__ import annotations
from __future__ import annotations

import sys

from .commands.common import (
    spend_line,
    _require_file,
    _require_columns,
    _load_predictions_with_meta,
    _load_predictions,
    _load_questions,
    _load_golds,
    _load_routing_predictions,
    _load_catalog,
    _read_table_list,
    _tables_scope,
    _metadata_scope,
    _across,
    _mark,
    format_score_report,
    _to_json,
    _emit_json,
    format_gate_report,
    _routing_mark,
    format_routing_report,
    BIGQUERY_DEFAULT_TIMEOUT,
    SQLITE_DEFAULT_TIMEOUT,
    _UNSET,
    _executor_for,
    _resolve_workers,
    _format_sql_estimate,
    _print_not_found_fix,
    MODEL_CALL_SECONDS,
    _format_sql_time,
    _reconcile,
    _format_reconciliation,
    _cost_before_sql,
    _record_sql_spend,
    _checkpoint_ids,
    _record_judge_spend,
    _sqls_of_predictions,
    _open_gold_cache,
    _score_for_cli,
    _print_ceiling,
    _cli_argv,
    _record_confirmation,
    _paid_gate,
    _check_sheet_budget,
    _load_canary_baseline,
    _make_ca_runner,
    _make_runner,
    _workspace_reserved_ids,
    _ids_from_report_or_csv,
    _unread_holdout_arm_count,
    _holdout_gate,
    _golds_ran_at,
    _catalog_store,
    _spec_for,
    _room_mapping,
    _write_provenance,
    _no_spend,
    _holdout_rows_for,
    _stderr_line,
    _exit_on_signals,
    _short_entry,
    _push_lock_path,
    _report_stopped,
    _service_account_line,
    _report_demand,
    _read_spent,
    _ids_in,
    _question_ids_of,
    _refuse_unheld_ids,
    _conclusion_caveats,
    _split_ids,
    _push_counts,
    _manifest_of,
    _arm_paths,
    _scored_against,
    _print_judged_note,
    _read_context_rules,
    _load_question_rows,
    _output_tokens_per_call,
    _format_estimate,
    _workspace_db_spec,
    _is_saved_report,
    _add_run_flags,
    _watching,
    _repaint,
    _retry_note,
    duration_text,
    _progress_printer,
    _split_from_files,
    _byte_size,
    DEFAULT_ROW_CAP,
    CONVENTION_MIN_TIMES,
    DB_HELP,
    _add_dataset_scope_flags,
    _add_warehouse_flags,
)
from .commands.eval_cmds import (
    _cmd_score,
    _cmd_routing_gate,
    _cmd_score_routing,
    _cmd_gate,
    _cmd_audit_golds,
    _cmd_arms,
    _cmd_semantic,
    _record_round_workspace_artifacts,
    _cmd_round,
    _cmd_classes,
    _class_label,
    _bisect_runner,
    _cmd_bisect,
    _cmd_leak,
    _cmd_ablate,
    _cmd_attribute,
    _cmd_generate,
    _cmd_climb,
    _cmd_lint,
    _cmd_triage,
)
from .commands.curate_cmds import (
    _cmd_log,
    _cmd_mine,
    _harvest_review,
    _draft_review,
    _cmd_review,
    _cmd_split,
    _cmd_draft_rules,
    _cmd_rewrite_questions,
    _cmd_schema,
    _cmd_profile,
    _cmd_draft_context,
    _cmd_context_write,
    _cmd_curate_examples,
    _cmd_build_examples,
    _cmd_mine_context,
)
from .commands.catalog_cmds import (
    _cmd_catalog_list,
    _stored_overview_of,
    _cmd_catalog_pull,
    _cmd_catalog_route,
    _cmd_catalog_push,
    _cmd_catalog_rollback,
    _cmd_spec_push,
    _cmd_evalroom,
    _cmd_sentinel,
)
from .commands.workspace_cmds import (
    _cmd_demo,
    _cmd_doctor,
    _cmd_next,
    _cmd_bundle,
    _cmd_import,
    _cmd_history,
    _cmd_worklist,
    _cmd_share,
    _print_index,
    _cmd_index,
    _cmd_pin,
)
from .commands.tools_cmds import (
    _cmd_compile,
    _cmd_doc_coverage,
    _cmd_estate_shape,
    _cmd_export_otel,
    _cmd_ingest_failures,
    _cmd_init,
    _cmd_pr_summary,
    _cmd_resolvable_lift,
    _cmd_scan,
    _cmd_serve_mcp,
    _cmd_spec_schema,
    _cmd_suggest,
    _cmd_verify_attestation,
)
from .commands.parser import (
    CORE_VERBS,
    HELP_EPILOG,
    VERB_GROUPS,
    _build_parser,
    _config_has_dest,
    _parse_with_project_config,
    _wrap_json_handler,
    grouped_verbs,
    main,
)

if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
