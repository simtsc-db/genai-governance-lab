# Databricks notebook source
# MAGIC %md
# MAGIC # RUN · GenAI governance lab
# MAGIC Before this notebook: in this Git folder set `catalog` / `prefix` in `databricks.yml` and choose the **SQL
# MAGIC warehouse** (uncomment exactly one include line: `warehouse/existing.yml` plus its ID in that file, or
# MAGIC `warehouse/lab_created.yml` for a dedicated lab warehouse), then **Deploy** (target `audit` or `lab`; see
# MAGIC `docs/workspace-setup.md`).
# MAGIC
# MAGIC Then **Run all** (serverless). The cells, top to bottom:
# MAGIC
# MAGIC | cell | what it does |
# MAGIC |---|---|
# MAGIC | setup | installs the pinned SDK, finds this Git folder |
# MAGIC | detect | prints the deployment it found: target, catalog, prefix, SQL warehouse. Nothing to fill in |
# MAGIC | preflight | the table of what run will do: will run / will SKIP and why / manual step / STOP. Changes nothing |
# MAGIC | run | only if the preflight above has no STOP rows, and only what it showed: the whole suite (finished steps are skipped, an unfinished suite resumes). `lab` also creates the personas and schedules one evidence run about 24 h later |
# MAGIC | results | the latest suite: MISSING / PENDING spelled out, MANUAL tests with their instruction, the dashboard link |
# MAGIC
# MAGIC Not here, on purpose: removing the lab is the **UNINSTALL** notebook (it removes only while its `confirm`
# MAGIC widget is `true`; the default is `false`); the next-day evidence run (`lab` target, only if the scheduled one didn't
# MAGIC happen) is the **EVIDENCE** notebook. This notebook runs the install's own mode (lab install: LAB, audit install:
# MAGIC AUDIT); an AUDIT run on a lab install is the **RUN_AUDIT** notebook. The same runner (`src/lib/runner.py`) drives
# MAGIC `./lab` in a shell.

# COMMAND ----------
# MAGIC %md
# MAGIC ### Bootstrap — setup
# MAGIC **Purpose:** three cells that prepare this notebook's Python. `%pip install` the `databricks-sdk` and `pyyaml`
# MAGIC versions pinned in `src/constraints.txt` (the same pins as the job notebooks); `restartPython()` so those versions
# MAGIC are the ones imported; then the setup cell finds this Git folder (the folder holding `src/lib/runner.py`, looked
# MAGIC up from the working directory and from this notebook's workspace path) and imports `notebook_steps` from it.
# MAGIC
# MAGIC **Runs as:** you. Every later cell calls the workspace APIs with your identity (serverless notebook compute).
# MAGIC
# MAGIC **Creates / changes:** nothing in the workspace; the installs are local to this notebook's Python.

# COMMAND ----------
# MAGIC %pip install -q -c src/constraints.txt databricks-sdk pyyaml

# COMMAND ----------
dbutils.library.restartPython()

# COMMAND ----------
# Setup: find this Git folder (the folder holding src/lib) and import the runner
import json, os, sys
def _root():
    here = [os.getcwd()]
    try:
        nb = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
        here.append(os.path.dirname(nb if nb.startswith("/Workspace") else "/Workspace" + nb))
    except Exception:
        pass
    for d in here:
        if os.path.isfile(os.path.join(d, "src", "lib", "runner.py")):
            return d
    raise RuntimeError(f"src/lib/runner.py not found next to this notebook (looked in {here})")
ROOT = _root()
# why src/lib goes first on the path: the runner and its helpers are imported from this Git folder, not from site-packages
sys.path.insert(0, os.path.join(ROOT, "src", "lib"))
import notebook_steps as steps

# COMMAND ----------
# MAGIC %md
# MAGIC ### Detect the deployment
# MAGIC Target, catalog, prefix and SQL warehouse come from your deployment of this Git folder (its bundle state),
# MAGIC checked against `databricks.yml` here. Nothing to fill in. It stops if nothing is deployed (Deploy first), if
# MAGIC `databricks.yml` no longer matches the deployment (Deploy again), and, only when both targets are deployed,
# MAGIC until you choose one in the `target` widget. `lab` target: the account ID is inferred; only if it can't be is
# MAGIC there an `account_id` widget (two optional `manual_*` widgets: docs/workspace-setup.md).
# MAGIC
# MAGIC **Creates / changes:** nothing in the workspace. The widgets above appear only in the cases named.

# COMMAND ----------
lab = steps.detect(dbutils, spark, display, ROOT, purpose="run")

# COMMAND ----------
# MAGIC %md
# MAGIC ### Preflight
# MAGIC What the run cell will do. Changes nothing. With STOP rows the run cell refuses: fix them, then Run all again.
# MAGIC
# MAGIC **Outcomes:** one row per step: will run, will SKIP (with the reason), manual step, or STOP (a prerequisite is
# MAGIC missing). These are plan rows, not test results.

# COMMAND ----------
PREFLIGHT = steps.preflight(lab)

# COMMAND ----------
# MAGIC %md
# MAGIC ### Run
# MAGIC Runs exactly what the preflight cell above showed in this session, and only if it had no STOP rows. If the
# MAGIC deployment changed since (for example a redeploy changed its bundle inventory), it stops and changes nothing:
# MAGIC run the preflight cell again. Nothing preflight didn't show is ever (re-)sealed.
# MAGIC
# MAGIC **Creates / changes:** what the preflight listed: the protected results tables (created and sealed if absent),
# MAGIC the job runs of the suite and, on the `lab` target, the persona identities, their grants and the one scheduled
# MAGIC next-day run. The test results are written by those jobs, not by this cell. `SUITE` is the suite's run ID.

# COMMAND ----------
SUITE = steps.run(lab, globals().get("PREFLIGHT"))

# COMMAND ----------
# MAGIC %md
# MAGIC ### Results
# MAGIC The latest suite. Also on its own, any time later: run setup, detect and this cell.
# MAGIC
# MAGIC **Outcomes:** the statuses as the jobs recorded them (PASS, FAIL, SKIP, INFO, MANUAL, PENDING; meanings in
# MAGIC `expectations/controls.yml`), plus MISSING for an expected test and persona with no row in this suite. Changes
# MAGIC nothing.

# COMMAND ----------
RESULTS = steps.results(lab)

# COMMAND ----------
# The exit value (a job run's output): the deployment found plus each step's result, as JSON
dbutils.notebook.exit(steps.exit_value(lab, suite_run_id=globals().get("SUITE"), results=RESULTS))
