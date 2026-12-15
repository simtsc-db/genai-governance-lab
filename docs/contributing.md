# Contributing

## Tests

```bash
python3 src/lib/test_checks.py        # every test, no Databricks needed (run it on Python 3.10 and 3.12)
```

The guard tests in `src/lib/test_guards.py` list every call that deletes, changes, grants or creates something,
together with the ownership proof that must be checked before it. A new destructive or modifying call fails the tests
until it is added there with its proof. These tests read the code's AST (`src/lib/testsupport_ast.py`), so wrapping,
comments, blank lines and quote style don't change their result. A proof counts only if it is in the same function (or
the module, for notebook code), comes before the call, and is not in a sibling branch. For notebooks it must also be
at most `PROOF_DISTANCE` statements before the call.

## Code style (ruff)

`pyproject.toml` sets up [ruff](https://docs.astral.sh/ruff/) at a pinned version: line length 100, double quotes, lint
rules `E4`, `E7`, `E9`, `F`, `C4` and `SIM`, with `spark`, `dbutils`, `display` and `displayHTML` known as notebook
globals. ruff is **not a gate yet**. The code hasn't been reformatted, and neither the tests nor the release checks run
ruff. To try it:

```bash
python3 -m pip install ruff==0.17.7
ruff check .                  # lint report, changes nothing
ruff format --diff .          # what formatting would change, changes nothing
```

Don't commit a mass reformat or `ruff check --fix` output along with other changes. Those come as their own changes,
once ruff is made a gate.
