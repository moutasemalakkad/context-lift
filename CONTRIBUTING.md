# Contributing

Thanks for looking. This is a measurement tool, so the bar for a change is a
little different from most repositories: **a number it prints has to be one
somebody can recompute.**

## Run the tests first

Everything runs offline. No cloud account, no credentials, no API key.

```bash
make install                  # creates .venv with uv, installs package and dev deps
source .venv/bin/activate     # puts the bare `contextlift` command on PATH
make test                     # the full fast suite
```

Every `make` target runs through `uv run` and works without activating `.venv`.
Running the bare `contextlift` command from a clone requires activating `.venv`
first (or prefixing `.venv/bin/contextlift`), otherwise the shell exits with
*command not found*.

That is the whole setup. If `make test` needs a network connection on your
machine, that is a bug and a good first issue.

The core package uses only the Python standard library over SQLite. Optional
extras install database and cloud integrations into the repo venv:

```bash
uv pip install --python .venv/bin/python -e ".[duckdb,yaml]"  # DuckDB + YAML specs
uv pip install --python .venv/bin/python -e ".[bigquery]"     # --db bq://PROJECT/DATASET
uv pip install --python .venv/bin/python -e ".[gemini]"       # Gemini runner and judge
uv pip install --python .venv/bin/python -e ".[catalog]"      # Google Knowledge Catalog
```

Pass `--python .venv/bin/python` so a `VIRTUAL_ENV` left over from another
checkout does not hijack where the extra lands. Tests for absent cloud extras
skip loudly; a skip that does not name what is missing is itself a defect here.

## What a good change looks like

**A bug fix comes with the command that showed the bug.** Every real defect
found in this project was found by running something, not by reading. The
issue template asks for the command and its output for that reason.

**A number needs a committed source.** If your change makes the tool print a
figure, a test has to recompute that figure from a committed file. Three
numbers once reached this project's README with nothing behind them, and the
fix was not better proofreading: it was `docs/assets/results.json`, where
every row names the file it came from and the test that pins it.

**Tests are thin and deliberate, not per-commit.** Write one when a wrong
result would be silent (a parser, a metric, anything that shapes data) or to
pin a bug you just hit. For the rest, a visible end-to-end run is the
verification. `make test` stays fast and cloud-free.

**Say what a change does not establish.** Most docs here end with a short "what
this does not show" paragraph. That is not modesty, it is the product: a tool
that overstates its own results cannot be used to check anyone else's.

## Things that will be sent back

- A number with no run behind it.
- A guard that cannot be enforced. If the tool cannot check it, do not name it
  like a rule; write it down as a convention instead.
- A new dependency for something the standard library does.
- An abstraction with one implementation.
- LLM attribution in a commit or a pull request. No `Co-Authored-By` naming an
  assistant, no tool names, no emoji marking generated work.

## Adding a warehouse or an agent

Both are structural protocols: you satisfy them by having the right method,
with no import and no base class. See [docs/guides/extending.md](docs/guides/extending.md)
for what a new one must do and, more importantly, what it must not.

## Style

Match the file you are editing. Comments in this codebase tend to explain
*why*, often with the measurement or the incident that forced the decision,
because those are the things a reader cannot recover from the code.

Line length 88. No formatter is enforced.

## Licence

Apache-2.0. By contributing you agree your contribution is licensed under it.
New files carry the SPDX header the existing files use.
