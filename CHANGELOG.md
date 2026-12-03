# Changelog

Notable changes, newest first. Format follows [Keep a Changelog][kac]; this
project uses [semantic versioning][semver].

**This file starts at the first public release and is not backfilled.** The
work before that release happened in a private repository, and a changelog
written backwards from commits nobody outside could read would be fiction:
invented entries, invented dates, invented reasons. What came before is in the
git history and in `docs/CASE_STUDY.md`, which records the measurements
themselves rather than a story about them.

## [Unreleased]

Prepared as 0.2.0: `pyproject.toml` and `context_lift.__version__` say
0.2.0, and nothing is tagged or published until a person decides to release.

### Changed

- The paired lift interval is the score interval (Tango, with a continuity
  correction) instead of the unadjusted Wald interval, which covered well
  under 95% at the sizes this tool sees. Every published interval was
  recomputed from the same counts; no count, p-value or ruling changed.
- With repeated runs, the lift is the question-level mean of per-question
  differences, and its interval, p-value and verdict come from the same
  differences, so they cannot disagree in sign.
- A prediction that exceeds the row cap while the answer key does not is
  graded wrong (`PRED_ROW_CAP_EXCEEDED`); only a capped answer key is
  excluded (`ROW_CAP_HIT`).
- OVERFIT needs a working-set gain: a context that made both halves worse is
  a regression, never a fit. `climb` and `classes` adjust their p-values with
  Holm-Bonferroni.
- Every command accepts `--json`; `--workspace` goes before or after the
  command name; a `contextlift.yaml` supplies defaults; the CLI handlers moved
  into `src/context_lift/commands/`.

### Added

- `round` lints its spec first and refuses on a hard refusal unless
  `--allow-lint-refusals` records a waiver. `lint --db` checks quoted enum
  literals against live values, `--domain` scopes a multi-domain spec repo,
  and the Conflict Radar names contradicting definitions.
- `round` and `ablate` refuse an arm that reproduces the answer key on every
  question, and compare the control arm against an earlier run (the model
  canary, `--canary-baseline`).
- `review --html` writes a Business Steward review pack and
  `review --import-decisions` reads the steward's decisions back as
  person-reviewed rows; `review --agreement` counts only rows a person
  decided.
- `pr-summary` turns a run's saved outputs into one pull-request comment.
- `verdict.html` reads in three bands: a summary without test names, a
  steward view, and folded engineer forensics.
- DuckDB is a first-class database (`duckdb://FILE` or a bare `.duckdb`).

## [0.1.0] - 2026-11-13

First release on PyPI: <https://pypi.org/project/contextlift/>

### Added

- Published to PyPI, so `uvx contextlift demo` runs the whole loop with
  nothing installed and no clone. `make check-wheel` builds the wheel and runs
  that demo from a clean virtual environment outside the checkout, which is
  what the release workflow checks before it publishes anything.
- `project.urls` and trove classifiers in `pyproject.toml`, so the PyPI page
  links back to the repo, the quickstart, the changelog and the issue tracker.

Published by `.github/workflows/release.yml` from tag `v0.1.0`, through PyPI
Trusted Publishing, so no API token exists for this project.

[kac]: https://keepachangelog.com/en/1.1.0/
[semver]: https://semver.org/spec/v2.0.0.html
