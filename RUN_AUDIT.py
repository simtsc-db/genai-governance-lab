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

# COMMAND ----------
SUITE = steps.run(lab, globals().get("PREFLIGHT"))

# COMMAND ----------
# MAGIC %md
# MAGIC ### Results
# MAGIC The latest AUDIT run of this install. Also on its own, any time later: run setup, detect and this cell.

# COMMAND ----------
RESULTS = steps.results(lab)

# COMMAND ----------
dbutils.notebook.exit(steps.exit_value(lab, suite_run_id=globals().get("SUITE"), results=RESULTS))
