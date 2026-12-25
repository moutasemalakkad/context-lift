# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Mining, review, split, rule drafting, schema, profile, and example curation commands."""

import argparse
import csv
import json
import pathlib
import sys

from ..confirm import confirm_paid
from ..backends import CredentialsMissing, estimate_cost_usd, price_table
from ..backends_db import (demand_sql, is_bigquery, make_executor, parse_db_spec, query_log_sql,
                          describe_tables, schema_text, write_query_log)
from ..executor import (PLATFORM_REFUSAL_ADVICE,
                       bigquery_usd, is_read_only)
from ..examples import build_example_bank, save_bank
from ..harness import (load_report)
from ..leakage import split_golds
from ..mine import MinedQuery, PromptQuestionWriter, mine_candidates
from ..mine import summarize as summarize_candidates
from ..mine import write_candidates
from ..mine import CANDIDATE_COLUMNS, candidate_row
from ..triage import triage

from .common import (
    DEFAULT_ROW_CAP,
    spend_line,
    _across,
    _cost_before_sql,
    _executor_for,
    _load_question_rows,
    _metadata_scope,
    _no_spend,
    _paid_gate,
    _print_ceiling,
    _print_not_found_fix,
    _progress_printer,
    _read_spent,
    _record_sql_spend,
    _report_demand,
    _require_file,
    _retry_note,
    _service_account_line,
)



def _cmd_log(args: argparse.Namespace) -> int:
    """Pull the query history `mine` reads, or with --demand one row per
    dataset saying where the traffic is, with the cost stated first."""
    if not is_bigquery(args.db):
        print("SQLite keeps no query log; give mine a CSV with columns "
              "sql[,times_seen,ran_by,distinct_users] instead")
        return 2
    spec = parse_db_spec(args.db)
    # --dataset and --datasets are one list; the dataset in --db is the
    # default only when neither is given
    datasets = ([args.dataset] if args.dataset else []) + \
        [d.strip() for d in (args.datasets or "").split(",") if d.strip()]
    if not datasets and spec.dataset:
        datasets = [spec.dataset]
    exclude = [a.strip() for a in (args.exclude_accounts or "").split(",") if a.strip()]
    only_accounts = [a.strip() for a in (args.only_accounts or "").split(",") if a.strip()]
    labels = [t.strip() for t in (args.labels or "").split(",") if t.strip()]
    if only_accounts and exclude:
        both = sorted(set(a.lower() for a in only_accounts)
                      & set(a.lower() for a in exclude))
        if both:
            print("--only-accounts and --exclude-accounts both name "
                  + ", ".join(both) + ": the pull would return nothing. Drop it "
                  "from one of them")
            return 2
    if only_accounts:
        print(f"  only {len(only_accounts)} named account(s); the service-account "
              "exclusion is off, because this list says who is wanted")
    if labels:
        print("  only jobs labelled " + ", ".join(labels))
    if args.demand:
        sql = demand_sql(spec.project, args.days, args.region, datasets=datasets or None,
                         exclude_accounts=exclude or None,
                         include_service_accounts=args.include_service_accounts,
                         only_accounts=only_accounts or None, labels=labels or None)
    else:
        sql = query_log_sql(spec.project, args.days, args.region, args.limit,
                            datasets=datasets or None, hash_accounts=args.hash_accounts,
                            exclude_accounts=exclude or None,
                            include_service_accounts=args.include_service_accounts,
                            min_tables=args.min_tables,
                            require_analytical=args.require_analytical,
                            drop_machine_sql=not args.keep_machine_sql,
                            only_accounts=only_accounts or None,
                            labels=labels or None)
    from ..executor import DEFAULT_MAX_RESULT_BYTES
    try:
        executor = make_executor(args.db, timeout_seconds=args.timeout,
                                 row_cap=DEFAULT_ROW_CAP,
                                 maximum_bytes_billed=args.max_bytes, location=args.region,
                                 refuse_on_dry_run=False,
                                 max_result_bytes=DEFAULT_MAX_RESULT_BYTES)
    except ImportError:
        print(f"the [bigquery] extra is not installed in this Python ({sys.executable}): "
              'pip install "contextlift[bigquery]"')
        return 2
    estimate = executor.estimate([sql])
    if estimate["failed"]:
        # the dry run is remembered per SQL text, so check() costs no round trip
        reason = executor.check(sql) or ""
        if estimate["refused"]:
            print(f"the platform refused the log query, not the SQL: {reason}; "
                  + PLATFORM_REFUSAL_ADVICE
                  + ". The view needs bigquery.jobs.listAll on the project, and a 403 can "
                    "also come from VPC Service Controls. The query was:\n" + sql)
        else:
            print(f"the log query was rejected at dry-run: {reason}; the query was:\n" + sql)
        return 2
    # the dry run on the job-history view is a ceiling, not a price: on one
    # estate it said 266 GB ($1.51) for a job that then billed 29 GB ($0.17).
    # BigQuery enforces --max-bytes on the real bytes and fails the job free
    # above it.
    args.sql_estimate = estimate
    print(f"dry-run ceiling: {estimate['bytes'] / 1e9:.3f} GB "
          f"(~${bigquery_usd(estimate['bytes']):.4f}); on the job-history view the dry run "
          "overstates, one estate measured 10x; the job is capped at --max-bytes "
          f"{args.max_bytes / 1e9:g} GB by BigQuery itself and fails free above it")
    if args.estimate_only:
        return 0
    capped_bytes = min(int(estimate["bytes"]), int(args.max_bytes)) if args.max_bytes else int(estimate["bytes"])
    worst_case_usd = round(bigquery_usd(capped_bytes), 6)
    budget = getattr(args, "budget", None)
    if budget is not None:
        from ..confirm import validate_budget
        try:
            clean_budget = validate_budget(budget)
        except ValueError as exc:
            print(exc)
            return 2
        if worst_case_usd > clean_budget + 1e-12:
            print(f"refusing to start log: worst-case cost ${worst_case_usd:.4f} "
                  f"(at --max-bytes {args.max_bytes / 1e9:g} GB) is above the "
                  f"budget ${clean_budget:.4f}")
            return 2
    stop = _paid_gate(args, "log on BigQuery", estimated_usd=worst_case_usd)
    if stop is not None:
        return stop
    result = executor.execute(sql)
    if not result.ok:
        print(f"log query failed: {result.error}")
        return 1
    if args.demand:
        _report_demand(args, result.rows, datasets)
        _record_sql_spend(args, executor)
        return 0
    out = args.out or "query_log.csv"
    from ..csv_safe import csv_safe_row
    safe_rows = [csv_safe_row(r, skip_columns=("sql",)) for r in result.rows]
    n = write_query_log(safe_rows, out)
    print(f"log -> {out}  ({n} query shapes over {args.days} days; give it to mine --queries)")
    print("  " + _service_account_line(args))
    if args.hash_accounts:
        print("  ran_by is TO_HEX(MD5(LOWER(user_email))) per account, joined by ';', not "
              "the address; mine --exclude-accounts takes plain addresses and matches the "
              "hash itself. The sql column can still carry an address a person typed into "
              "a WHERE clause")
    else:
        print("  ran_by holds every account that ran the shape, sorted and joined by ';': "
              "personal data. It is in this CSV and in the copy under runs/; --hash-accounts "
              "stores TO_HEX(MD5(LOWER(user_email))) for each instead, and mine "
              "--exclude-accounts still works")
    _record_sql_spend(args, executor)
    return 0


def _cmd_mine(args: argparse.Namespace) -> int:
    # Refuse to guess the scope. `--datasets` and `--no-spread` were both
    # opt-in and neither was prompted, and the cost of that is measured: a
    # round-robin pull over 26 datasets gave 0.61 questions per table and a
    # reserved half only 60% reachable, so three rounds in a row reported
    # +0.0 about the SPLIT while reading as a result about the context. The
    # same log pulled deep on two named datasets gave 4.78 per table and
    # 100% reachable. `docs/PRACTICES.md` practice 1.
    #
    # And the scope decides what the run can ever measure. On the same estate
    # the two datasets chosen by traffic had no written documentation at all,
    # so 6 of 43 golds touched a documented dataset and five paid rounds
    # measured model-mined prose instead of anybody's writing. Practice 2.
    if not getattr(args, "datasets", None) and not getattr(
            args, "all_datasets", False):
        from ..mine import is_single_schema_database

        if parse_db_spec(args.db).kind == "sqlite" or is_single_schema_database(args.db):
            args.all_datasets = True
        else:
            print("mine needs to know its scope, and will not guess it.\n\n"
                  "  --datasets A,B    the datasets to mine, named\n"
                  "  --all-datasets    mine the whole log anyway, deliberately\n\n"
                  "Two free things to read first:\n"
                  "  contextlift doc-coverage --manifest MANIFEST.yaml CANDIDATES.csv\n"
                  "      which datasets already have written documentation. Mine\n"
                  "      those: a gold on an undocumented dataset cannot be moved\n"
                  "      by the writing, so it measures nothing about it.\n"
                  "  contextlift estate-shape GOLDS.csv\n"
                  "      questions per table, and how much of the reserved half a\n"
                  "      rule could reach. Under 2.00 per table or under 50%\n"
                  "      reachable, no context can show through.\n\n"
                  "docs/PRACTICES.md, practices 1 and 2. Measured on one estate:\n"
                  "spread over 26 datasets gave 0.61 questions per table and 60%\n"
                  "reachable; two named datasets gave 4.78 and 100%.",
                  file=sys.stderr)
            return 2

    # Naming the datasets is half of it. Round-robin across the named ones
    # starves every table in turn, which is the same failure one level down.
    if getattr(args, "datasets", None) and not getattr(args, "no_spread", False):
        named = len([d for d in args.datasets.split(",") if d.strip()])
        if named > 1:
            print(f"note: mining {named} datasets with the round-robin spread "
                  "on. That default surveys an estate; it does not build a set "
                  "that proves anything. Pass --no-spread to stack questions "
                  "on the busiest tables (docs/PRACTICES.md practice 1).",
                  file=sys.stderr)

    # Before anything else: `mine` gates every candidate it keeps, and the
    # cross-project check reads this when the first one is audited.
    if getattr(args, "data_projects", None):
        from ..gate import set_data_projects
        set_data_projects(args.data_projects.split(","))

    executor = _executor_for(args, args.row_cap)
    queries: list[MinedQuery] = []
    for path in args.queries:         # several logs (one per billing project) read as one
        with open(path, newline="") as handle:
            queries += [
                MinedQuery(row["sql"], int(row.get("times_seen") or 1),
                           row.get("ran_by", ""), int(row.get("distinct_users") or 0),
                           # `log` writes no question column; someone who filled one
                           # in by hand gets it checked like a drafted question
                           row.get("question", ""))
                for row in csv.DictReader(handle)
            ]
    exclude = {a.strip() for a in args.exclude_accounts.split(",") if a.strip()}
    scope = [d.strip() for d in (args.datasets or "").split(",") if d.strip()]
    spec = parse_db_spec(args.db)
    # the dataset unqualified names resolve in, as tables_named spells it
    default_dataset = spec.dataset.rpartition(".")[2] if spec.dataset else None
    # where the tables live: the data project when --db names one, the billing
    # project otherwise. A shape naming a third project reads data this run
    # cannot, and the review sheet says so instead of dropping the row
    data_project = (spec.dataset or "").partition(".")[0] or spec.project
    mine_counts: dict = {}
    _print_ceiling(args, min(args.limit or len(queries), len(queries)), "candidate queries")
    writer = None
    if args.write_questions:
        # an LLM stage: one short call per kept shape drafts the question;
        # the review file is still the human's, nothing here is a gold yet
        from ..backends import gemini_backend
        prices = price_table(args.model)
        try:
            # no thinking: Gemini 2.5 counts thinking tokens inside
            # max_output_tokens, and a 512 budget under a 256 cap returned
            # questions cut off mid-sentence
            backend = gemini_backend(model=args.model, project=args.project,
                                     thinking_budget=0, max_output_tokens=200)
            backend.prices = prices
        except ImportError:
            print('--write-questions needs the [gemini] extra: pip install "contextlift[gemini]"')
            return 2
        except CredentialsMissing as exc:
            print(exc)
            return 2
        writer = PromptQuestionWriter(backend)
        print(f"question drafts: one {args.model} call per kept shape, "
              f"up to {min(args.limit or len(queries), len(queries))} calls")

    stop_code: dict = {}

    def price_the_chosen_shapes(sqls: list[str]) -> bool:
        # the first moment the statements are known: the measured estimate,
        # --budget and --estimate-only apply here, before any shape runs
        code = _cost_before_sql(args, executor, sqls)
        if code is not None:
            stop_code["code"] = code
            return False
        if getattr(args, "write_questions", False):
            stop = _paid_gate(args, "drafting questions")
            if stop is not None:
                stop_code["code"] = stop
                return False
        return True

    # What the warehouse has billed so far, read straight off the executor.
    # This is the whole reason `--budget` can stop a running stage: the
    # bytes were always being counted, and nothing looked at them until the
    # run was over.
    def billed_so_far() -> float:
        usage = getattr(executor, "usage", None)
        return bigquery_usd(usage["bytes_billed"]) if usage else 0.0

    # The review file, opened on the first candidate rather than at the end.
    # Opened lazily so a run refused at the cost gate still leaves no file:
    # a header-only CSV reads as "the log had nothing", which is a different
    # and wrong story.
    live = {"handle": None, "writer": None}

    def append_candidate(candidate) -> None:
        if live["handle"] is None:
            live["handle"] = open(args.out, "w", newline="")
            live["writer"] = csv.writer(live["handle"])
            live["writer"].writerow(CANDIDATE_COLUMNS)
        live["writer"].writerow(candidate_row(candidate))
        live["handle"].flush()

    try:
        candidates = mine_candidates(
            queries, executor, question_writer=writer, limit=args.limit,
            min_times_seen=args.min_times_seen,
            exclude_accounts=exclude, require_analytical=args.require_analytical,
            rank_by=args.rank_by, min_tables=args.min_tables,
            drop_machine_sql=not args.keep_machine_sql,
            drop_migration_checks=not args.keep_migration_checks,
            max_question_literals=(args.max_question_literals or None),
            datasets=set(scope) if scope else None, default_dataset=default_dataset,
            project=data_project, spread=not args.no_spread,
            counts_out=mine_counts, before_gate=price_the_chosen_shapes,
            rules_in_context=args.rules_in_context,
            progress=_progress_printer("mine", usd=billed_so_far,
                                       heartbeat_extra=_retry_note(writer)),
            budget=getattr(args, "budget", None), spent=billed_so_far,
            on_candidate=append_candidate,
        )
    except Exception as exc:  # noqa: BLE001 - a model API error, in one line
        if not type(exc).__module__.startswith("google.genai"):
            raise
        if live["handle"] is None:
            kept = "nothing was written"
        else:
            kept = f"the candidates found before it stopped are in {args.out}"
        print(f"question drafts stopped: {type(exc).__name__}: {str(exc).splitlines()[0][:200]}\n"
              f"{kept}; rerun, or drop --write-questions and fill the questions by hand")
        return 1
    finally:
        if live["handle"] is not None:
            live["handle"].close()
    if mine_counts.get("stopped"):
        return stop_code["code"]
    # Rewritten whole now the run is over. Same row builder as the live
    # append, so the finished file cannot differ from the one that was
    # readable while it ran.
    path = write_candidates(candidates, args.out)
    print(summarize_candidates(candidates, datasets=scope or None, counts=mine_counts))
    _print_not_found_fix(args.db, [c.gate_detail for c in candidates if not c.usable], "shapes")
    print(f"\nwrote {path} — review it, then use it as a gold set")
    _record_sql_spend(args, executor)
    if writer is not None:
        usage = dict(writer.backend.usage)
        spent = estimate_cost_usd(prices, usage["prompt_tokens"],
                                  usage["output_tokens"], usage["thought_tokens"])
        args.telemetry = {**(getattr(args, "telemetry", None) or {}), **usage,
                          "estimated_cost_usd": spent, "price_table": prices}
        print(f"question drafts: {usage['calls']} calls, "
              + (f"${spent:.4f}" if spent is not None else "cost unknown (no price)"))
    return 0


def _harvest_review(args: argparse.Namespace) -> int:
    """Reviewer comments into candidate rule lines, printed as a draft.

    An analyst rejecting a question does not just filter it: they explain the
    business, and that explanation IS the written context this framework
    measures. Today it would sit in a spreadsheet cell and be thrown away.

    IT WRITES NOTHING. The lines go to the screen, or to --out when asked for,
    and a person decides what to keep. This is an LLM stage and gets the same
    treatment as every other one here: a draft a human reviews, never a file
    the tool applies on its own.
    """
    from ..review import harvest

    if args.backend == "echo":
        from ..backends import echo_backend
        backend = echo_backend(args.echo_response)
    else:
        from ..backends import gemini_backend
        try:
            backend = gemini_backend(model=args.model, project=args.project)
        except ImportError:
            print("review --harvest needs the [gemini] extra: "
                  'pip install "contextlift[gemini]"')
            return 2
        except CredentialsMissing as exc:
            print(exc)
            return 2

    golds = None
    if args.golds:
        _require_file(args.golds, "the scored questions (--golds)")
        golds = [(r["id"], r.get("question", ""), r.get("gold_sql", ""))
                 for r in csv.DictReader(open(args.golds, newline=""))]
    else:
        # Said out loud, because the quiet version is the dangerous one: a
        # rule drafted from a comment on a scored question can carry that
        # question's answer, and nothing downstream would ever notice.
        print("  no --golds given, so the leak gate cannot run on these "
              "lines. A comment on a scored question can quote its answer")

    found = harvest(args.sheet, backend, golds)
    if not found["comments"]:
        print(f"  no comment in {args.sheet}. The `comment` column is where a "
              "reviewer explains the business; nothing to harvest until one "
              "is filled in")
        return 0

    print(f"  {found['comments']} comment(s) -> {len(found['lines'])} "
          f"candidate rule line(s)")
    for line in found["lines"]:
        print(f"    {line}")
    for line, why in found["refused"]:
        print(f"    REFUSED {line}")
        print(f"        {why}")
    if found["refused"]:
        print("  a refused line is shown rather than dropped, so you can read "
              "what the analyst said and write it yourself")
    if args.out:
        pathlib.Path(args.out).write_text(found["text"])
        print(f"\n  wrote {args.out} -- read it before it goes near a spec")
    else:
        print("\n  nothing was written. Pass --out FILE to save the draft")
    return 0


def _draft_review(args: argparse.Namespace) -> int:
    """A model decides the undecided rows of the review sheet, in batches.
    An LLM stage priced before the first call, as draft-rules is; it writes
    only keep, reason and source (and an empty wording, as a copy of the
    question), never SQL or question text, and the sheet is rewritten in
    place."""
    from ..backends import DEFAULT_THINKING_BUDGET
    from ..review import (draft, draft_plan, output_token_cap,
                         self_review_refusal)

    # Before the price, before the first call: an independence problem is not
    # something to discover after paying for 40 decisions.
    rows = list(csv.DictReader(open(args.sheet, newline="")))
    stop = self_review_refusal(rows, args.model, args.question_model)
    if stop and not args.allow_self_review:
        print(f"  refusing to draft: {stop}")
        return 2
    if stop:
        print(f"  --allow-self-review: {stop}")
        print("  the review is recorded as model-reviewed either way, and "
              "`answer_key_caveat` prints beside any verdict that uses it")

    prompts, n_undecided, n_total = draft_plan(args.sheet, args.batch)
    if not prompts:
        print(f"review draft: every row of {args.sheet} is decided ({n_total} rows); nothing to do")
        return 0
    cap = output_token_cap(args.batch)
    if args.backend == "echo":
        from ..backends import echo_backend
        backend = echo_backend(args.echo_response)
    else:
        from ..backends import gemini_backend
        try:
            # no thinking_budget override here: reviewing a question against
            # its SQL is a judgement, and a budget of 0 is refused outright
            # by the stronger models this command asks you to use
            backend = gemini_backend(model=args.model, project=args.project,
                                     max_output_tokens=cap)
        except ImportError:
            print('review --draft needs the [gemini] extra: pip install "contextlift[gemini]"')
            return 2
        except CredentialsMissing as exc:
            print(exc)
            return 2
        except Exception as exc:  # noqa: BLE001
            # google.auth raises DefaultCredentialsError from deep inside the
            # client, and it reached a fresh clone as a stack trace. A person
            # with no credentials has an ordinary problem and deserves an
            # ordinary sentence.
            if "credential" not in f"{type(exc).__name__} {exc}".lower():
                raise
            print(f"review --draft needs Google Cloud credentials: {exc}")
            return 2
    prices = price_table(args.model, args.input_price, args.output_price)
    try:
        prompt_tokens = sum(backend.count_tokens(prompt) for prompt in prompts)
    except CredentialsMissing as problem:
        print(problem)
        return 2
    # the reasoning tokens are billed as output, so they are priced here
    per_call = cap + (0 if args.backend == "echo" else DEFAULT_THINKING_BUDGET)
    estimate = estimate_cost_usd(prices, prompt_tokens, per_call * len(prompts))
    print(f"review draft: {n_undecided} undecided of {n_total} rows: {len(prompts)} {args.model} "
          f"call(s) of up to {args.batch} rows, about {prompt_tokens:,} prompt tokens, "
          + (f"~${estimate:.4f}" if estimate is not None
             else f"cost unknown (no price for {args.model}; pass --input-price/--output-price)"))
    if args.estimate_only:
        return 0
    if args.budget is not None:
        if estimate is None:
            print(f"--budget needs a price and {args.model} has none in the table; pass "
                  "--input-price and --output-price (USD per million tokens)")
            return 2
        if estimate > args.budget:
            print(f"refusing to start: estimate ${estimate:.4f} is above the budget "
                  f"${args.budget:.4f}")
            return 2
        # several calls: the backend stops answering at the line, and the
        # rows after that stay undecided for a person
        backend.prices = prices
        backend.budget_usd = args.budget

    # The guard lives here, in the verb, not in a wrapper around it. A host
    # agent on auto-approve would answer a prompt for the caller, so the
    # question is read from the controlling terminal instead of from stdin.
    if args.backend != "echo":
        decision = confirm_paid("", budget=args.budget, yes=args.yes,
                                argv=["review"] + sys.argv[2:])
        print(decision.reason)
        if not decision.allowed:
            return 2

    result = draft(args.sheet, backend, args.model, args.batch)
    usage = dict(backend.usage)
    spent = estimate_cost_usd(prices, usage["prompt_tokens"],
                              usage["output_tokens"], usage["thought_tokens"])
    # the sheet, rewritten in place, is this run's output: the recorder
    # copies it, and the finishing run's sheet input then links back here
    args.out = args.sheet
    args.telemetry = {**usage, "estimated_cost_usd": spent, "price_table": prices,
                      "estimate": {"calls": len(prompts), "prompt_tokens": prompt_tokens,
                                   "output_tokens": per_call * len(prompts),
                                   "estimated_cost_usd": estimate},
                      "reviewer": {"model": args.model, "decided": result["decided"],
                                   "kept": result["kept"], "rejected": result["rejected"],
                                   "undecided": result["undecided"]}}
    print(f"  {args.model} must not be the model that wrote these questions "
          "(mine --write-questions) and should not be the model the agent under test uses: "
          "a model that reviews its own writing accepts it")
    reasons = ", ".join(f"{k} {v}" for k, v in result["reasons"].items())
    print(f"review draft: {result['decided']} of {result['total']} rows decided by {args.model} "
          f"(kept {result['kept']}, rejected {result['rejected']}; reasons: {reasons or 'none'}), "
          f"{result['undecided']} left for a person")
    if usage.get("stopped_at_budget"):
        print(f"  stopped at the budget ${args.budget:.4f}; the rows after that are left for a person")
    print(f"  sheet rewritten in place: {args.sheet}; the rows the model decided carry "
          f"source=model-reviewed:{args.model}")
    print("  next: a person checks a sample (set source to reviewed on each checked row), "
          "then: review --sheet SHEET --out golds.csv")
    if args.backend != "echo":
        print(spend_line(usage, spent, 'spent'))
    return 0


def _domain_tables_from_spec(spec_path: str | pathlib.Path, domain: str) -> set[str]:
    """Collect table names scoped to `spec/domains/<domain>/` or tagged in root schemas."""
    root = pathlib.Path(spec_path)
    tables: set[str] = set()
    domain_dir = root / "domains" / domain
    if domain_dir.is_dir():
        for subdir in ("schema", "authored"):
            folder = domain_dir / subdir
            if not folder.is_dir():
                continue
            for path in folder.iterdir():
                if path.suffix.lower() in (".yaml", ".yml", ".json"):
                    tables.add(path.stem.lower())
    try:
        from ..export import read_spec
        spec = read_spec(root)
        wanted = domain.strip().lower()
        for source in (spec.schemas, spec.authored):
            for name, entry in source.items():
                if any(str(t).strip().lower() == wanted for t in (entry.tags or [])):
                    tables.add(name.lower())
    except (SystemExit, OSError, ValueError):
        pass
    return tables


def _table_matches_domain_set(table: str, domain_tables: set[str]) -> bool:
    cleaned = (table or "").strip().strip("`\"'[]").lower()
    if not cleaned:
        return False
    if cleaned in domain_tables:
        return True
    tail = cleaned.split(".")[-1]
    return any(t == tail or t.endswith(f".{tail}") or cleaned.endswith(f".{t}") for t in domain_tables)


def _table_has_domain_prefix(table: str, wanted: str) -> bool:
    parts = [p.strip("`\"'[]").lower() for p in (table or "").split(".") if p.strip("`\"'[]")]
    if not parts:
        return False
    if wanted in parts[:-1]:
        return True
    tail = parts[-1]
    return tail == wanted or tail.startswith(f"{wanted}_")


def _filter_steward_rows_by_domain_detailed(
    rows: list[dict[str, str]],
    domain: str | None,
    spec: str | pathlib.Path | None = None,
) -> tuple[list[dict[str, str]], str | None]:
    """Filter candidate rows to a requested domain using explicit metadata,
    spec tables, or schema/table prefixes. Fails closed with an actionable
    warning rather than silently dumping unrelated rows under the requested
    domain header."""
    if not domain or not domain.strip():
        return rows, None
    from ..steward_review import (
        _row_matches_domain_prefix,
        explicit_row_domains,
        inferred_row_schema_domains,
        summarize_sql_contract,
    )

    active_domain = domain.strip()
    wanted = active_domain.lower()
    total = len(rows)

    if any(explicit_row_domains(r) for r in rows):
        matched = [
            r for r in rows
            if any(d.lower() == wanted for d in explicit_row_domains(r))
        ]
        if matched or total == 0:
            return matched, None
        avail = sorted({d for r in rows for d in explicit_row_domains(r)}, key=str.lower)
        avail_note = f" Available domains in sheet: {', '.join(avail)}." if avail else ""
        return [], (
            f"Domain filter '{active_domain}' matched 0 of {total} candidate(s)."
            f"{avail_note}"
        )

    if spec:
        domain_tables = _domain_tables_from_spec(spec, active_domain)
        if domain_tables:
            matched = []
            for row in rows:
                table = row.get("table") or ""
                if _table_matches_domain_set(table, domain_tables):
                    matched.append(row)
                    continue
                contract = summarize_sql_contract(row.get("gold_sql") or "")
                if any(_table_matches_domain_set(src, domain_tables) for src in contract.sources):
                    matched.append(row)
            if matched or total == 0:
                return matched, None
            return [], (
                f"Domain filter '{active_domain}' matched 0 of {total} candidate(s) "
                f"using spec '{spec}'."
            )

    prefix_matched = [r for r in rows if _row_matches_domain_prefix(r, wanted)]
    if prefix_matched:
        return prefix_matched, None

    if total == 0:
        return [], None

    detected_schemas = sorted(
        {d for r in rows for d in inferred_row_schema_domains(r)},
        key=str.lower,
    )
    schema_note = (
        f" (detected table schemas: {', '.join(detected_schemas)})"
        if detected_schemas else ""
    )
    spec_note = (
        f" and spec '{spec}' defined no tables for '{active_domain}'"
        if spec else ""
    )
    warning = (
        f"Domain filter '{active_domain}' matched 0 of {total} candidate(s): "
        f"the sheet has no domain/tags column{spec_note} and no table matched "
        f"'{active_domain}'{schema_note}. Pass --spec SPEC_DIR or add a 'domain' "
        f"column to review.csv."
    )
    return [], warning


def _filter_steward_rows_by_domain(
    rows: list[dict[str, str]],
    domain: str | None,
    spec: str | pathlib.Path | None = None,
) -> list[dict[str, str]]:
    """Filter candidate rows to a requested domain, failing closed when no
    domain metadata, spec tables, or table prefixes match."""
    filtered, _warning = _filter_steward_rows_by_domain_detailed(rows, domain, spec=spec)
    return filtered


def _steward_preview_rows(
    rows: list[dict[str, str]],
    db: str,
    timeout: float | None = None,
) -> dict[str, list[dict]]:
    """Execute each candidate's read-only gold_sql safely for masked 5-row previews."""
    from ..backends_db import executor_dialect
    from ..executor import DEFAULT_ROW_CAP, DEFAULT_TIMEOUT_SECONDS

    effective_timeout = (
        None if timeout == 0 else (timeout if timeout is not None else DEFAULT_TIMEOUT_SECONDS)
    )
    previews: dict[str, list[dict]] = {}
    executor = make_executor(
        db,
        timeout_seconds=effective_timeout,
        row_cap=DEFAULT_ROW_CAP,
    )
    dialect = executor_dialect(executor)
    try:
        for row in rows:
            cid = (row.get("id") or "").strip()
            sql = (row.get("gold_sql") or "").strip()
            if not cid or not sql or not is_read_only(sql, dialect=dialect):
                continue
            try:
                result = executor.execute(sql)
            except Exception:
                continue
            if result.ok and result.rows:
                previews[cid] = list(result.rows[:5])
    finally:
        close = getattr(executor, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    return previews


def _steward_html_beside(
    sheet_path: str | pathlib.Path,
    *,
    db: str | None = None,
    domain: str | None = None,
    spec: str | pathlib.Path | None = None,
    timeout: float | None = None,
) -> pathlib.Path:
    """Write the Business Steward review pack next to a review sheet: one
    offline HTML file, no script from anywhere else and no network, that a
    steward fills in and downloads as decisions.json."""
    from ..csv_safe import strip_csv_guard_row
    from ..steward_review import render_steward_review_html

    sheet = pathlib.Path(sheet_path)
    with sheet.open(newline="", encoding="utf-8") as handle:
        rows = [strip_csv_guard_row(dict(r)) for r in csv.DictReader(handle)]

    active_domain = (domain or "").strip() or None
    filtered_rows, domain_warning = _filter_steward_rows_by_domain_detailed(
        rows, active_domain, spec=spec,
    )
    if domain_warning:
        print(f"warning: {domain_warning}", file=sys.stderr)
    previews: dict[str, list[dict]] | None = None
    if db:
        previews = _steward_preview_rows(filtered_rows, db, timeout=timeout)
    return render_steward_review_html(
        filtered_rows,
        sheet.with_name("steward_review.html"),
        previews=previews,
        domain=active_domain,
        domain_warning=domain_warning,
        pre_filtered=True,
    )


def _cmd_review(args: argparse.Namespace) -> int:
    """The human step between mine and gate, as a stage: prepare the sheet and
    the document, or finish it into golds. Refuses to finish while any row is
    undecided, so the step cannot be skipped by forgetting it."""
    from ..csv_safe import strip_csv_guard_row
    from ..review import (ReviewNotFinished, agreement, agreement_text,
                         answer_key_caveat, finish, prepare)
    db = getattr(args, "db", None)
    domain = getattr(args, "domain", None)
    spec = getattr(args, "spec", None)
    timeout = getattr(args, "timeout", None)
    db_role = getattr(args, "db_role", None)
    want_json = bool(getattr(args, "json", False))

    if getattr(args, "diff", None):
        from ..diff_review import DiffReviewError, format_diff_prepare, prepare_diff

        if not db:
            print("review --diff needs --db (SQLite/DuckDB file, URI, or directory of per-db_id DBs)", file=sys.stderr)
            return 2
        ctrl_csv, treat_csv = args.diff
        out_dir = args.out or "diff_review"
        try:
            prep = prepare_diff(
                ctrl_csv,
                treat_csv,
                db=db,
                out_dir=out_dir,
                floor_csv=getattr(args, "floor", None),
                render_html=bool(getattr(args, "html", False)),
                timeout=timeout,
                db_role=db_role,
            )
        except DiffReviewError as exc:
            print(f"review --diff refused: {exc}", file=sys.stderr)
            return 2
        if want_json:
            print(json.dumps(prep.to_dict(), indent=2))
            return 0
        print(format_diff_prepare(prep))
        return 0

    if getattr(args, "verdict", False):
        from ..diff_review import DiffReviewError, compute_diff_verdict, format_diff_verdict

        if not args.sheet:
            print("review --verdict needs --sheet diff.csv", file=sys.stderr)
            return 2
        if getattr(args, "import_decisions", None):
            from ..steward_review import import_steward_decisions

            _require_file(args.import_decisions, "the steward decisions (--import-decisions)")
            try:
                imported = import_steward_decisions(args.sheet, args.import_decisions)
            except ValueError as refused:
                print(f"review --import-decisions refused: {refused}", file=sys.stderr)
                return 2
            if not want_json:
                print(
                    f"decisions -> {imported['sheet_path']}   ({imported['updated']} row(s) "
                    f"updated: {imported['approved']} approved, {imported['wrong_definition']} "
                    f"wrong definition, {imported['not_a_question']} not a question, "
                    f"{imported.get('neither', 0)} neither; "
                    f"{imported['comments_added']} comment(s) for --harvest)"
                )
        try:
            vres = compute_diff_verdict(
                args.sheet,
                target_pp=float(getattr(args, "target", 10.0) or 10.0),
            )
        except DiffReviewError as exc:
            print(f"review --verdict refused: {exc}", file=sys.stderr)
            return 2
        if want_json:
            print(json.dumps(vres.to_dict(), indent=2))
            return 0
        print(format_diff_verdict(vres))
        return 0

    if getattr(args, "agreement", False):
        if not args.sheet:
            print("review --agreement needs --sheet review.csv")
            return 2
        with open(args.sheet, newline="", encoding="utf-8") as handle:
            rows = [strip_csv_guard_row(dict(r)) for r in csv.DictReader(handle)]
        print(agreement_text(agreement(rows)))
        return 0
    if getattr(args, "import_decisions", None):
        # A steward's decisions.json back into the sheet: approve becomes
        # keep yes, a wrong definition becomes keep no with the steward's
        # note in `comment`, and every imported row is marked reviewed by a
        # person, so --agreement and --harvest read it as a human decision.
        if not args.sheet:
            print("review --import-decisions needs --sheet review.csv")
            return 2
        from ..steward_review import import_steward_decisions
        _require_file(args.import_decisions, "the steward decisions (--import-decisions)")
        try:
            imported = import_steward_decisions(args.sheet, args.import_decisions)
        except ValueError as refused:
            print(f"review --import-decisions refused: {refused}")
            return 2
        print(f"decisions -> {imported['sheet_path']}   ({imported['updated']} row(s) "
              f"updated: {imported['approved']} approved, {imported['wrong_definition']} "
              f"wrong definition, {imported['not_a_question']} not a question; "
              f"{imported['comments_added']} comment(s) for --harvest)")
        if imported["unknown_ids"]:
            print(f"  {len(imported['unknown_ids'])} decision(s) name ids that are not in "
                  f"the sheet and were skipped: {', '.join(imported['unknown_ids'][:5])}")
        print("  next: review --sheet with --out golds.csv to finish, or --harvest to "
              "turn the comments into candidate rules")
        return 0
    if getattr(args, "harvest", False):
        if not args.sheet:
            print("review --harvest needs --sheet review.csv")
            return 2
        return _harvest_review(args)
    if args.draft:
        if not args.sheet:
            print("review --draft needs --sheet review.csv (the sheet prepare wrote)")
            return 2
        return _draft_review(args)
    if getattr(args, "html", False) and args.sheet and not args.out:
        page = _steward_html_beside(
            args.sheet, db=db, domain=domain, spec=spec, timeout=timeout,
        )
        print(f"steward review pack -> {page}   (open it offline; it saves decisions.json "
              "for review --import-decisions)")
        return 0
    if bool(args.candidates) == bool(args.sheet):
        print("review needs exactly one of --candidates (prepare) or --sheet (finish), "
              "or --sheet with --draft")
        return 2
    if not args.out:
        print("review needs --out: a directory or .csv path (prepare), or the golds CSV (finish)")
        return 2
    if args.candidates:
        counts = prepare(args.candidates, args.out)
        sheet_path = counts.get("sheet_path") or str(pathlib.Path(args.out) / "review.csv")
        doc_path = counts.get("doc_path") or str(pathlib.Path(args.out) / "REVIEW.md")
        print(f"review sheet -> {sheet_path}   "
              f"(read {doc_path} first)")
        print(f"  {counts['candidates']} candidates, {counts['clean']} gate-clean, over "
              f"{counts['tables']} tables; fill wording, keep and reason for every row")
        if getattr(args, "html", False):
            page = _steward_html_beside(
                sheet_path, db=db, domain=domain, spec=spec, timeout=timeout,
            )
            print(f"  steward review pack -> {page}   (the same rows for a business "
                  "steward; it saves decisions.json for review --import-decisions)")
        return 0
    try:
        result = finish(args.sheet, args.out)
    except ReviewNotFinished as stop:
        print(stop)
        return 2
    rejected = ", ".join(f"{k} {v}" for k, v in sorted(result["rejected"].items(), key=lambda kv: -kv[1]))
    print(f"golds -> {args.out}   ({result['kept']} kept of {result['total']}; "
          f"rejected: {rejected or 'none'})")
    if result["clean_rejected"]:
        print(f"  {result['clean_rejected']} of {result['clean']} gate-clean candidates were "
              "rejected by a reviewer: the gate's pass count is not the size of the key")
    for ids in result["duplicate_questions"]:
        print(f"  {' and '.join(ids)} read as the same question with different SQL: "
              "one question cannot have two right answers, so keep one. This compares "
              "wording, so two golds worded differently can still be one question")
    if result["edited_sql"]:
        names = ", ".join(result["edited_sql"][:5])
        more = len(result["edited_sql"]) - 5
        print(f"  {len(result['edited_sql'])} kept golds carry SQL edited in the sheet "
              f"({names}{f' and {more} more' if more > 0 else ''}): the gate never read this "
              "SQL, so run gate again on this file before scoring against it")
    # who accepted the golds travels with the run: the verdict repeats it
    args.telemetry = {key: result[key]
                      for key in ("model_reviewed", "person_reviewed", "reviewer_model")}
    args.telemetry["edited_sql"] = len(result["edited_sql"])
    args.telemetry["clean_rejected"] = result["clean_rejected"]
    args.telemetry["duplicate_questions"] = len(result["duplicate_questions"])
    caveat = answer_key_caveat(result)
    if caveat:
        print(f"  {caveat}")
    print("  next: gate, then routing-gate, then split")
    return 0


def _cmd_split(args: argparse.Namespace) -> int:
    with open(args.golds, newline="") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or ["id"])
        rows = list(reader)
    ids = [row["id"] for row in rows]
    # Spent ids are read before the split, not filtered out after it. The
    # split is deterministic on the id set it is given, and removing a
    # question afterwards would leave a reserved half that no re-run of
    # `split` reproduces.
    spent = _read_spent(args.spent) if getattr(args, "spent", None) else set()
    curate, holdout = split_golds(ids, args.holdout_fraction, args.seed,
                                  spent=spent)
    if spent:
        here = sorted(spent & set(ids))
        print(f"  spent questions    : {len(here):>4} read from {args.spent}")
        print("      bisected before, so they stay in the working half and "
              "never count in a reported number")
        unknown = sorted(spent - set(ids))
        if unknown:
            # Named rather than ignored: a spent file pointed at the wrong
            # gold set silently protects nothing, and looks identical to one
            # that is working.
            print(f"      {len(unknown)} spent id(s) are not in this gold set: "
                  f"{', '.join(unknown[:5])}"
                  + (" ..." if len(unknown) > 5 else ""))
    # Defaults live here, not on the parser: under a workspace the recorder
    # fills an unset flag with a path inside the run directory.
    #
    # Beside --golds, not in the current directory. A split belongs to the
    # gold set it split, and the old default wrote into whatever directory a
    # person happened to be standing in: splitting a customer gold set from
    # this checkout silently overwrote two tracked example id lists, and
    # nothing said so. Two gold sets split from one shell overwrote each
    # other the same way.
    beside = pathlib.Path(args.golds).resolve().parent
    args.out_curate = args.out_curate or str(beside / "curate_ids.txt")
    args.out_holdout = args.out_holdout or str(beside / "holdout_ids.txt")
    pathlib.Path(args.out_curate).write_text("\n".join(curate) + "\n")
    pathlib.Path(args.out_holdout).write_text("\n".join(holdout) + "\n")
    # one screen had used curate/working and hold out/holdout/reserved for the
    # same two things. The rest of the product says working and reserved
    print(f"  working questions  : {len(curate):>4} ids -> {args.out_curate}")
    print("      what you write rules against, and score again after each round")
    print(f"  reserved questions : {len(holdout):>4} ids -> {args.out_holdout}")
    print("      never looked at until the end; they are the number you report")
    # The filtered files themselves, every input column kept, so nobody
    # joins the id lists back onto questions.csv by hand.
    from ..csv_safe import csv_safe_row

    for path, wanted in ((args.out_curate_csv, set(curate)),
                         (args.out_holdout_csv, set(holdout))):
        if not path:
            continue
        with open(path, "w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(
                csv_safe_row(row, skip_columns=("gold_sql", "pred_sql", "sql"))
                for row in rows
                if row["id"] in wanted
            )
        print(f"  {'curate' if wanted == set(curate) else 'holdout':<8} rows"
              f" -> {path}")
    # what this reserved half can prove, before a dollar is spent. A cold run
    # held back 29, spent its whole budget, and only then read "you would need
    # about 40". The size is decided here, so the limit belongs here.
    from ..ablate import ladder_step
    smallest_provable = 100.0 * ladder_step(len(holdout))
    print(f"\n  At {len(holdout)} reserved questions this split can only prove a lift above")
    print(f"  about {smallest_provable:.0f} points. A smaller real gain will read NOT PROVEN, which")
    print("  is not the same as no gain. Split again with a bigger --holdout-fraction,")
    print("  or mine more questions, if you expect a smaller one.")
    print("\n  Score the reserved questions ONCE, at the end. Every look at them to")
    print("  decide what to do next turns them into practice questions, and the")
    print("  number stops meaning what you want it to mean.")
    return 0


def _cmd_draft_rules(args: argparse.Namespace) -> int:
    """Read one failure bucket, gold beside prediction, and draft the rules it
    asks for. An LLM stage: one call, priced by the backend; the output is a
    file a person reviews and installs with context-write."""
    # kept by every exit before the call, and replaced once one is made
    args.telemetry = _no_spend()
    from ..rules import OUTPUT_TOKEN_CAP, build_rules_prompt, parse_rules, render_draft
    from ..triage import BUCKET_MEANINGS
    report = load_report(args.report)
    with open(args.predictions, newline="") as handle:
        predictions = {row["id"]: row for row in csv.DictReader(handle)}
    only = None
    if args.ids:
        only = {line.strip() for line in open(args.ids) if line.strip()}
    shapes = triage(report)
    results = {r.id: r for r in report.results}
    by_bucket: dict[str, list] = {}
    for item in shapes.classified:
        if only is not None and item.id not in only:
            continue
        by_bucket.setdefault(item.bucket, []).append(results[item.id])
    if not by_bucket:
        print("no failures to draft from" + (" in the given ids" if only else ""))
        return 2
    bucket = args.bucket or max(by_bucket, key=lambda b: len(by_bucket[b]))
    failures = by_bucket.get(bucket, [])
    if not failures:
        print(f"no failures in bucket {bucket}; buckets here: "
              + ", ".join(f"{b} {len(v)}" for b, v in by_bucket.items()))
        return 2
    chosen = failures[: args.limit]
    # the question ids stay here: the prompt labels the questions q1..qN by
    # position and parse_rules reads a citation back through this order
    items = [{"question": r.question,
              "gold_sql": predictions.get(r.id, {}).get("gold_sql", ""),
              "pred_sql": predictions.get(r.id, {}).get("pred_sql", ""),
              "detail": r.detail} for r in chosen]
    prompt = build_rules_prompt(items, bucket, BUCKET_MEANINGS.get(bucket, ""), args.max_rules)
    echo = args.backend == "echo"
    if echo:
        from ..backends import echo_backend
        backend = echo_backend(args.echo_response)
    else:
        from ..backends import gemini_backend
        try:
            backend = gemini_backend(model=args.model, project=args.project,
                                     thinking_budget=0, max_output_tokens=OUTPUT_TOKEN_CAP)
        except ImportError:
            print('draft-rules needs the [gemini] extra: pip install "contextlift[gemini]"')
            return 2
        except CredentialsMissing as exc:
            print(exc)
            return 2
    # cost before spending: the one prompt is counted, then priced with the
    # output cap as the output side, so the figure is a ceiling the budget
    # can be held to. Ran blind on one estate: "(cents)" was the only price.
    # The echo backend reaches no model, so it is priced at nothing: it used
    # to print a gemini price and record one for a run that called nothing.
    prices = None if echo else price_table(args.model, args.input_price, args.output_price)
    prompt_tokens, estimate = 0, 0.0
    if not echo:
        try:
            prompt_tokens = backend.count_tokens(prompt)
        except CredentialsMissing as problem:
            print(problem)
            return 2
        estimate = estimate_cost_usd(prices, prompt_tokens, OUTPUT_TOKEN_CAP)
    head = f"drafting from {len(chosen)} of {len(failures)} {bucket} failures: "
    if echo:
        print(head + "the echo backend, no model call, $0.0000")
    else:
        print(head + f"one {args.model} call, about {prompt_tokens:,} prompt tokens, "
              + (f"~${estimate:.4f}" if estimate is not None
                 else f"cost unknown (no price for {args.model}; pass "
                      "--input-price/--output-price)"))
    if args.estimate_only:
        return 0
    if args.budget is not None:
        if estimate is None:
            print(f"--budget needs a price and {args.model} has none in the table; pass "
                  "--input-price and --output-price (USD per million tokens)")
            return 2
        if estimate > args.budget:
            print(f"refusing to start: estimate ${estimate:.4f} is above the budget "
                  f"${args.budget:.4f}")
            return 2
    if not echo:
        stop = _paid_gate(args, "drafting the rules")
        if stop is not None:
            return stop
    reply = backend(prompt)
    out_path = pathlib.Path(args.out)
    # --out context/rules_draft.md failed after the call was paid for,
    # because context/ did not exist
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # the reply as it came, beside the draft: a draft of 0 rules was
    # unreadable without paying for the call a second time
    raw_path = out_path.with_suffix(".raw.txt")
    raw_path.write_text(reply)
    args.raw_out = str(raw_path)
    draft = parse_rules(reply, [r.id for r in chosen],
                        {r.id: predictions.get(r.id, {}).get("gold_sql", "")
                         for r in chosen})
    out_path.write_text(render_draft(draft.rules, bucket, len(chosen), draft.memorised))
    usage = dict(backend.usage)
    # the echo backend's own token counts are characters/4, a stand-in for a
    # model's count; recording them would put made-up tokens on a cost sheet
    spent = 0.0 if echo else estimate_cost_usd(prices, usage["prompt_tokens"],
                                               usage["output_tokens"], usage["thought_tokens"])
    args.telemetry = _no_spend() if echo else {
        **usage, "estimated_cost_usd": spent, "price_table": prices,
        "estimate": {"calls": 1, "prompt_tokens": prompt_tokens,
                     "output_tokens": OUTPUT_TOKEN_CAP,
                     "estimated_cost_usd": estimate}}
    print(f"draft -> {args.out}   ({len(draft.rules)} rules, each citing the questions it is "
          f"for; uncited rules were dropped)")
    print(f"  the reply as it came: {raw_path}")
    if draft.memorised:
        # two cold runs wrote a single question's values into the context and
        # `attribute` then credited the line with fixing that question. It
        # reads as a win, raises the working-half reading and does nothing to
        # the reserved one, which is what overfitting is
        print(f"  {len(draft.memorised)} rule(s) restate one question's own filter values, so "
              "they may fix that question and nothing else. Marked in the draft; read them "
              "before you install, and drop any that a more general rule already covers:")
        for rule in draft.memorised[:3]:
            print(f"    {rule[:110]}")
    if not draft.rules:
        labels = "q1" if len(chosen) == 1 else f"q1 to q{len(chosen)}"
        print(f"  0 rules survived: the reply had {draft.rule_lines} rule lines and "
              f"{draft.dropped_citations} citations that named no question shown. The "
              f"questions were shown as {labels}; read the reply.")
    print("  review it, then: context-write --source-file DRAFT --to context/rules.md, then leak")
    if not echo:
        print(spend_line(usage, spent, 'spent'))
    return 0


def _cmd_rewrite_questions(args: argparse.Namespace) -> int:
    """Redraft the questions of golds that already exist, without re-mining.

    Once a check is added to the gate, every answer key written before it has
    questions that fail the new check. The only way to fix them used to be a
    re-mine, and the expensive part of a re-mine is not the drafting: `mine`
    gates every surviving shape by EXECUTING it. On one estate that was $0.77
    of warehouse scan to re-derive golds that were already gated, reviewed and
    correct.

    Nothing here touches the warehouse. The SQL does not change, so the golds
    stay gated and stay reviewed; only the question text is written again,
    with every check applied at once and one retry naming what the draft still
    owes. `mine --write-questions` uses the same writer and the same retry.
    """
    from ..gate import limit_without_order, selects_whole_row
    from ..mine import PromptQuestionWriter, _what_the_question_owes

    # read as dicts, not the (id, question, gold_sql) tuples the other
    # commands use: every column of the caller's key has to survive, and a
    # reviewed key carries source, wording, accounts and whatever else
    with open(args.golds, newline="") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        rows = [dict(row) for row in reader]
    if not rows:
        print(f"{args.golds}: no rows")
        return 2
    if "gold_sql" not in columns:
        print(f"{args.golds}: needs a gold_sql column")
        return 2
    if "question_owes" not in columns:
        columns.append("question_owes")

    echo = args.backend == "echo"
    prices = None if echo else price_table(args.model)
    per_call = 200                     # the writer's own max_output_tokens
    prompt_tokens = sum(len(row["gold_sql"]) // 4 + 120 for row in rows)
    estimate = None if echo else estimate_cost_usd(prices, prompt_tokens, per_call * len(rows) * 2)
    who = "echo" if echo else args.model
    print(f"rewriting {len(rows)} questions: up to {2 * len(rows)} {who} calls "
          "(one draft each, one retry where the draft still owes something), "
          + ("no model call, $0.0000" if echo
             else f"at most ${estimate:.4f}" if estimate is not None
             else f"cost unknown (no price for {args.model})"))
    if args.estimate_only:
        return 0
    if args.budget is not None and estimate is not None and estimate > args.budget:
        print(f"refusing to start: the most this can cost is ${estimate:.4f}, above the "
              f"budget ${args.budget:.4f}")
        return 2

    if echo:
        from ..backends import echo_backend
        backend = echo_backend(args.echo_response)
    else:
        from ..backends import gemini_backend
        try:
            backend = gemini_backend(model=args.model, project=args.project,
                                     thinking_budget=0, max_output_tokens=per_call)
            backend.prices = prices
        except ImportError:
            print('rewrite-questions needs the [gemini] extra: pip install "contextlift[gemini]"')
            return 2
        except CredentialsMissing as problem:
            print(problem)
            return 2

    if not echo:
        stop = _paid_gate(args, "rewriting the questions")
        if stop is not None:
            return stop
    writer = PromptQuestionWriter(backend)
    retried = improved = still_owed = fixed = 0
    for row in rows:
        gold_sql = row["gold_sql"]
        before = _what_the_question_owes(gold_sql, row.get("question") or "")
        question = writer.write(gold_sql)
        owed = _what_the_question_owes(gold_sql, question)
        if owed:
            retried += 1
            second = writer.rewrite(gold_sql, question, owed)
            if second.strip() and len(_what_the_question_owes(gold_sql, second)) < len(owed):
                improved += 1
                question, owed = second, _what_the_question_owes(gold_sql, second)
        row["question"] = question
        row["question_owes"] = "; ".join(owed)
        still_owed += bool(owed)
        fixed += bool(before) and not owed

    from ..csv_safe import csv_safe_row

    with open(args.out, "w", newline="") as handle:
        out = csv.DictWriter(handle, fieldnames=columns)
        out.writeheader()
        out.writerows(
            csv_safe_row(row, skip_columns=("gold_sql", "pred_sql", "sql"))
            for row in rows
        )
    print(f"questions -> {args.out}  ({len(rows)} rewritten; {retried} asked a second "
          f"time, {improved} improved by it; {fixed} row(s) that owed something now owe "
          f"nothing; {still_owed} still owe something, named per row in question_owes)")
    print("  the SQL did not change, so these golds are still gated and still reviewed; "
          "read the rows that still owe something before you score against them")
    # a question rewrite cannot repair a gold whose SQL is the problem, and a
    # user watching 25 flags drop to 14 will ask why it stopped there
    beyond = sum(1 for row in rows
                 if selects_whole_row(row["gold_sql"]) or limit_without_order(row["gold_sql"]))
    if beyond:
        print(f"  {beyond} gold(s) carry a defect no rewrite can reach: the SQL returns whole "
              "rows, or caps them without ordering. Those need the gold changed or dropped")
    # measured on one estate: the same 25 questions, rewritten, moved 2 of 25
    # off the right table because the router reads the question text
    print("  if your pipeline picks the table from the question text, re-measure routing: "
          "a question made precise about columns matches differently, and one estate lost "
          "2 of 25 correct tables this way")
    # 16 GB to 92 GB on the same 25 questions, one more query
    print("  expect the next score run to cost more: a question that says what it wants "
          "produces more ambitious SQL, and one estate went from 15 GB to 92 GB billed")
    usage = getattr(backend, "usage", None)
    if usage and not echo:
        spent = estimate_cost_usd(prices, usage["prompt_tokens"],
                                  usage["output_tokens"] + usage.get("thought_tokens", 0))
        args.telemetry = {**usage, "estimated_cost_usd": spent, "price_table": prices}
        print(f"spent: {usage['calls']} calls, ${spent:.4f}" if spent is not None else "")
    return 0


def _cmd_schema(args: argparse.Namespace) -> int:
    """Write the schema text the model sees: CREATE TABLE statements, every
    dataset of the scope in one file."""
    executor = _executor_for(args)
    scope = _metadata_scope(args, executor, "schema", views=3)
    if isinstance(scope, int):
        return scope
    tables, datasets, n_datasets = scope
    text = schema_text(executor, tables or None, datasets)
    out = pathlib.Path(args.out or "schema.txt")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    n_tables = text.count("CREATE TABLE")
    print(f"schema -> {out}  ({n_tables} tables{_across(n_datasets)}; give it to generate --schema)")
    _record_sql_spend(args, executor)
    return 0


def _cmd_profile(args: argparse.Namespace) -> int:
    """Write the value dictionary: what each category column holds, exactly."""
    from ..profile import profile_values, render_values
    executor = _executor_for(args)
    scope = _metadata_scope(args, executor, "profile", views=1)
    if isinstance(scope, int):
        return scope
    tables, datasets, n_datasets = scope
    if is_bigquery(args.db):
        print("profile on BigQuery: one APPROX_COUNT_DISTINCT query per table, then "
              "one GROUP BY per column under --max-values; each stops at --max-bytes")
    columns = profile_values(executor, max_values=args.max_values, report=print,
                             datasets=datasets, tables=tables or None)
    out = pathlib.Path(args.out or "values.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_values(columns))
    for c in columns:
        print(f"  {c.table}.{c.column}: {c.distinct} values over {c.rows} rows")
    print(f"values -> {out}  ({len(columns)} columns{_across(n_datasets)}; give it to "
          f"generate --context, or paste it into rules.md)")
    _record_sql_spend(args, executor)
    return 0


def _cmd_draft_context(args: argparse.Namespace) -> int:
    """One document per table, from the schema, into a directory a routing
    context source reads. No model call; on BigQuery three metadata queries
    per dataset."""
    from ..draft import READ_BUDGET_CHARS, draft_documents, draft_summary
    executor = _executor_for(args)
    scope = _metadata_scope(args, executor, "draft-context", views=3)
    if isinstance(scope, int):
        return scope
    tables, datasets, n_datasets = scope
    described = describe_tables(executor, tables or None, datasets)
    if not described:
        print("no tables found" + (" among the tables asked for" if tables else ""))
        return 2
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    out_resolved = out.resolve()
    documents = draft_documents(described, style=args.name_style)
    for filename, text in documents.items():
        target = (out / filename).resolve()
        if not target.is_relative_to(out_resolved):
            raise SystemExit(f"refusing to write drafted document outside {out}: {filename!r}")
        target.write_text(text, encoding="utf-8")
    counts = draft_summary(described, documents)
    print(f"drafted {counts['documents']} documents{_across(n_datasets)} -> {out}   "
          f"({counts['columns']} columns, {counts['described_columns']} with a description; "
          f"{len(counts['tables_without_description'])} tables have none)")
    print("  drafted from the schema, not reviewed: each file says so in its second line; "
          "fill the Rules section before measuring against it")
    print("  these pages use the schema's own words: a question set written from the SQL "
          "will match them by vocabulary, not by meaning; measure routing on questions "
          "people asked")
    if counts["over_budget"]:
        named = ", ".join(f"{name} {chars}" for name, chars in counts["over_budget"][:5])
        more = len(counts["over_budget"]) - 5
        print(f"  {len(counts['over_budget'])} documents over {READ_BUDGET_CHARS} characters, "
              f"where a catalog read truncates silently: {named}"
              + (f", and {more} more" if more > 0 else "")
              + "; put the Rules section first in those, or split the table")
    print(f"  one file per table is what a catalog holds; for a single-context arm: "
          f"cat {out}/*.md > context/draft.md")
    _record_sql_spend(args, executor)
    return 0


def _cmd_context_write(args: argparse.Namespace) -> int:
    """Replace the working rules file with a reviewed draft, as a recorded run.

    The only way a draft reaches context/rules.md: the manifest then says
    which draft, from which source (a person or a model), replaced which
    previous bytes. The previous bytes and a diff are written next to the
    manifest, and a sequential version number is assigned at save time so a
    copied workspace shows the same "v3" everywhere. Rules are never edited
    by a page.
    """
    import difflib

    source = pathlib.Path(args.source_file)
    target = pathlib.Path(args.to)
    if not source.is_file():
        print(f"draft not found: {source}")
        return 2
    target.parent.mkdir(parents=True, exist_ok=True)
    previous = target.read_text() if target.exists() else ""
    text = source.read_text()
    if getattr(args, "add", False):
        # a round is meant to build on the last one, and draft-rules writes one
        # bucket at a time. Replacing meant round 2 dropped round 1, so the
        # only way to keep both was a person editing the file by hand, which
        # is the one step no analyst can repeat. A cold run stopped at one
        # round for exactly this.
        already = {line.strip() for line in previous.splitlines() if line.startswith("- ")}
        fresh = [line for line in text.splitlines()
                 if not line.startswith("- ") or line.strip() not in already]
        repeated = sum(1 for line in text.splitlines()
                       if line.startswith("- ") and line.strip() in already)
        joined = previous.rstrip("\n") + "\n\n" + "\n".join(fresh).strip() + "\n"
        text = joined if previous.strip() else text
        if repeated:
            print(f"  {repeated} rule line(s) already in {target}, not added again")
    rules = sum(1 for line in text.splitlines() if line.startswith("- "))
    if rules == 0 and not getattr(args, "allow_no_rules", False):
        # a draft that parses to zero rules is almost always the wrong file. It
        # used to install anyway and report "0 rule lines" as if that were fine.
        print(f"{source}: no rule lines (a rule is a line starting with '- '). Refusing to "
              "install it; pass --allow-no-rules if this context is prose on purpose.")
        return 2
    target.write_text(text)
    if args.previous_out:
        pathlib.Path(args.previous_out).write_text(previous)
    diff = "".join(difflib.unified_diff(
        previous.splitlines(keepends=True), text.splitlines(keepends=True),
        fromfile="previous", tofile=str(target)))
    if args.diff_out:
        pathlib.Path(args.diff_out).write_text(diff)
    version = None
    if args.workspace:
        earlier = list(pathlib.Path(args.workspace).glob("runs/*-context-write*/outputs/version.json"))
        version = len(earlier) + 1
        if args.version_out:
            pathlib.Path(args.version_out).write_text(json.dumps({
                "version": version, "note": args.note, "source": args.source,
                "previous_lines": len(previous.splitlines()),
                "changed_lines": sum(1 for line in diff.splitlines()
                                     if line[:1] in "+-" and not line.startswith(("+++", "---"))),
            }, indent=1))
    label = f"v{version} " if version else ""
    # without a workspace there is no version, no diff and no manifest - the
    # whole reason to run this command - and it used to say nothing about it
    history = "" if args.workspace else "  (no workspace: written without history)"
    print(f"context -> {target}  {label}({rules} rule lines; "
          f"{('added to ' if getattr(args, 'add', False) else 'replaced ') + str(len(previous.splitlines())) + ' lines' if previous else 'new file'}"
          f"{'; note: ' + args.note if args.note else ''}){history}")
    return 0


def _cmd_curate_examples(args: argparse.Namespace) -> int:
    from ..examples import load_targets
    pool = _load_question_rows(args.pool)
    # The targets are the questions that will be SCORED with this bank in
    # the prompt, usually the sealed holdout. A sealed file carries only id
    # and question, and requiring its gold_sql would mean unsealing the
    # answers just to keep them out of the bank. The template-twin and
    # verbatim-question bans need only the question text.
    targets = load_targets(args.targets)
    bank = build_example_bank(
        pool, targets, per_question=args.per_question
    )
    save_bank(bank, args.out)
    print(bank.summary())
    print(f"bank -> {args.out}  (pass to: generate --examples {args.out})")
    return 0


def _cmd_build_examples(args: argparse.Namespace) -> int:
    """Worked examples from the working questions, as a file anyone can rebuild.

    The bank is a committed artifact of the treatment arm, so it cannot be
    something a person made once by hand: six months on nobody can say which
    golds it came from or which split protected it. This is that step as a
    command, and re-running it on the same golds and the same seed writes the
    same file.
    """
    from ..leakage import split_golds
    from ..round import Gold, examples_from_curate

    _require_file(args.golds, "the gold set CSV (--golds)")
    golds = [Gold(row["id"], row["question"], row["gold_sql"])
             for row in csv.DictReader(open(args.golds, newline=""))]
    if not golds:
        print(f"{args.golds} has no rows")
        return 2

    # The same split the round uses, from the same seed and share, so the bank
    # is built against the questions the round will hold out. A bank built
    # against a different split protects nothing.
    curate_ids, holdout_ids = split_golds([g.id for g in golds],
                                          args.holdout_share, args.seed)
    curate = [g for g in golds if g.id in set(curate_ids)]
    holdout = [g for g in golds if g.id in set(holdout_ids)]
    print(f"{len(curate)} working question(s), {len(holdout)} held out "
          f"(seed {args.seed}, share {args.holdout_share})")

    kept, refused = examples_from_curate(curate, holdout)
    for gold_id, why in refused:
        print(f"  refused {gold_id}: {why}")
    if not kept:
        print("nothing was kept, so no bank was written")
        return 2

    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as handle:
        for question, sql in kept:
            handle.write(json.dumps({"question": question, "sql": sql}) + "\n")
    print(f"{len(kept)} example(s) kept, {len(refused)} refused -> {out}")
    return 0


def _cmd_mine_context(args: argparse.Namespace) -> int:
    """Business conventions counted out of a query log. Free: no model call,
    no warehouse query, one pass over a CSV."""
    from ..conventions import (code_mappings, metric_formulas, render_metrics,
                              render_vocabulary)
    from ..mine import fingerprint
    _require_file(args.queries, "the query log")
    with open(args.queries, newline="") as handle:
        rows = list(csv.DictReader(handle))
    sqls = [r.get("sql") or "" for r in rows]
    shapes = len({fingerprint(s) for s in sqls if s})

    # Every scored question's own SQL is excluded BEFORE counting. A reserved
    # question's statement is in this log -- that is where the question came
    # from -- so counting it would put a held-out answer into the context,
    # and the ordinary leak gate cannot see it because a formula is a
    # fragment rather than the whole SQL.
    banned: set[str] = set()
    protected = 0
    if args.golds:
        _require_file(args.golds, "the gold set")
        with open(args.golds, newline="") as handle:
            golds = {r["id"]: r.get("gold_sql", "") for r in csv.DictReader(handle)}
        ids = set(golds)
        if args.exclude_ids:
            _require_file(args.exclude_ids, "the ids to exclude")
            ids = {line.strip() for line in open(args.exclude_ids) if line.strip()}
        banned = {fingerprint(golds[i]) for i in ids if golds.get(i)}
        protected = len(banned)

    formulas = metric_formulas(sqls, args.min_times, banned)
    mappings = code_mappings(sqls, args.min_times, banned)

    print(f"read {len(sqls)} statements, {shapes} distinct query shapes")
    print(f"  {protected} scored question(s) excluded before counting, so no "
          "answer key can reach the context")
    print(f"  {len(formulas)} metric convention(s) seen {args.min_times}+ times:")
    for formula, times in formulas[:12]:
        print(f"      {times:4} shapes   {formula}")
    print(f"  {len(mappings)} code mapping(s):")
    for column, pairs, times in mappings[:8]:
        shown = ", ".join(f"{c}={m}" for c, m in pairs[:4])
        print(f"      {times:4} shapes   {column}: {shown}")
    if not formulas and not mappings:
        print("  nothing repeated often enough to be a convention. Lower "
              "--min-times to see what is close, but read it before trusting it")
        return 0

    out = pathlib.Path(args.out)
    (out / "rules").mkdir(parents=True, exist_ok=True)
    (out / "vocabulary").mkdir(parents=True, exist_ok=True)
    rules_path = out / "rules" / "10-mined-metrics.md"
    vocab_path = out / "vocabulary" / "mined.yaml"
    rules_path.write_text(render_metrics(formulas, shapes))
    vocab_path.write_text(render_vocabulary(mappings))
    print(f"\nwrote {rules_path}")
    print(f"wrote {vocab_path}")
    print("  Nothing in either file was written by a person or a model: every "
          "line is arithmetic or a mapping this many DIFFERENT queries agreed "
          "on. Read them before a round; a count is evidence, not a decision.")
    return 0
