# Databricks notebook source
# MAGIC %md
# MAGIC # UNINSTALL · GenAI governance lab
# MAGIC Removes everything the lab created for your deployment of this Git folder: it exports the results first, then
# MAGIC removes the personas (lab target), grants, the evidence schedule, the dashboard, jobs, schemas, the lab's own SQL
# MAGIC warehouse (if Deploy created one) and the bundle folder. An existing SQL warehouse is never touched.
# MAGIC
# MAGIC | cell | what it does |
# MAGIC |---|---|
# MAGIC | setup, detect | as in RUN: the deployment found (target, catalog, prefix, SQL warehouse). Nothing to fill in |
# MAGIC | plan | what uninstall would remove. Changes nothing |
# MAGIC | uninstall | **removes only after you set `CONFIRM = True` in that cell**, and only what the plan cell showed. With `CONFIRM = False` (the default) it prints the plan again and removes nothing |
# MAGIC
# MAGIC Run all is safe: with `CONFIRM = False` it ends after showing the plan.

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
# MAGIC As in RUN. If `databricks.yml` changed since the deployment, this notebook says so and still removes the
# MAGIC deployment as it was deployed.

# COMMAND ----------
lab = steps.detect(dbutils, spark, display, ROOT, purpose="uninstall")

# COMMAND ----------
# MAGIC %md
# MAGIC ### Plan
# MAGIC What the uninstall cell would remove. Changes nothing.

# COMMAND ----------
PLAN = steps.uninstall_plan(lab)

# COMMAND ----------
# MAGIC %md
# MAGIC ### Uninstall
# MAGIC Change `CONFIRM = False` to `CONFIRM = True`, then run this cell. It removes exactly what the plan cell above
# MAGIC showed in this session; if the deployment changed since, it stops and removes nothing (run the plan cell
# MAGIC again). Set it back to `False` afterwards.

# COMMAND ----------
CONFIRM = False   # True = remove everything the plan above lists
UNINSTALLED = steps.uninstall(lab, globals().get("PLAN"), CONFIRM)

# COMMAND ----------
dbutils.notebook.exit(steps.exit_value(lab, uninstall=UNINSTALLED))
