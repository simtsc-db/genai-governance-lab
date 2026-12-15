# Databricks notebook source
# MAGIC %md
# MAGIC # RUN_AUDIT · GenAI governance lab (lab install only)
# MAGIC An **AUDIT run on a lab install**: only the read-only workspace checks (the `<prefix>_audit` job in AUDIT mode),
# MAGIC no personas, no sandbox steps, no evidence run. Its results go into the same tables and the same dashboard as the
# MAGIC install's LAB runs; the dashboard's MODE filter tells them apart. On an audit install every run is an AUDIT run:
# MAGIC use the **RUN** notebook there (this notebook stops and says so).
# MAGIC
# MAGIC **Run all** (serverless). The cells are those of RUN: setup, detect (prints `run mode AUDIT`), preflight, run
# MAGIC (only if the preflight has no STOP rows, and only what it showed), results.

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
# MAGIC **Creates / changes:** nothing in the workspace; the installs are local to this notebook's Python. The code cells below are those of RUN; only `purpose="run_audit"` differs.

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

# COMMAND ----------
lab = steps.detect(dbutils, spark, display, ROOT, purpose="run_audit")

# COMMAND ----------
# MAGIC %md
# MAGIC ### Preflight
# MAGIC What the run cell will do. Changes nothing. With STOP rows the run cell refuses: fix them, then Run all again.

# COMMAND ----------
PREFLIGHT = steps.preflight(lab)

# COMMAND ----------
# MAGIC %md
# MAGIC ### Run
# MAGIC Runs exactly what the preflight cell above showed in this session, and only if it had no STOP rows. If the
# MAGIC deployment changed since (for example a redeploy changed its bundle inventory), it stops and changes nothing:
# MAGIC run the preflight cell again. Nothing preflight didn't show is ever (re-)sealed.
# MAGIC
# MAGIC **Creates / changes:** an AUDIT suite: one run of the `<prefix>_audit` job (20_audit_settings, 22_inventory,
# MAGIC 25_platform_probe), which writes only to the lab's results tables. No personas, no sandbox steps.

# COMMAND ----------
SUITE = steps.run(lab, globals().get("PREFLIGHT"))

# COMMAND ----------
# MAGIC %md
# MAGIC ### Results
# MAGIC The latest AUDIT run of this install. Also on its own, any time later: run setup, detect and this cell.

# COMMAND ----------
RESULTS = steps.results(lab)

# COMMAND ----------
# The exit value (a job run's output): the deployment found plus each step's result, as JSON
dbutils.notebook.exit(steps.exit_value(lab, suite_run_id=globals().get("SUITE"), results=RESULTS))
