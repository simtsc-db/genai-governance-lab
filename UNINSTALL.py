# Databricks notebook source
# MAGIC %md
# MAGIC # UNINSTALL · GenAI governance lab
# MAGIC Removes everything the lab created for your deployment of this Git folder: it exports the results first, then
# MAGIC removes the personas (lab target), grants, the evidence schedule, the dashboard, jobs, schemas, the lab's own SQL
# MAGIC warehouse (if Deploy created one) and the bundle folder. An existing SQL warehouse is never touched.
# MAGIC
# MAGIC | cell | what it does |
# MAGIC |---|---|
# MAGIC | confirm | creates the **`confirm`** widget at the top: `false` (the default) or `true` |
# MAGIC | setup, detect | as in RUN: the deployment found (target, catalog, prefix, SQL warehouse). Nothing to fill in |
# MAGIC | plan | what uninstall would remove. Changes nothing |
# MAGIC | uninstall | **removes only while `confirm` is `true`**, and only what the plan cell showed in this session. With `confirm` = `false` it prints the plan again and removes nothing |
# MAGIC
# MAGIC Run all with `confirm` = `false` is safe: it ends after showing the plan. To remove: set `confirm` to `true`.
# MAGIC With the default widget setting (*Run Accessed Commands*) that runs the uninstall cell right away, which removes
# MAGIC exactly what the plan cell showed in this session (no plan yet in this session: it refuses). **Set `confirm`
# MAGIC back to `false` afterwards.** After a successful uninstall the notebook does that itself: the uninstall cell
# MAGIC removes the widget and the next cell re-creates it at `false` (a widget value can't be set from code).

# COMMAND ----------
# The one setting of this notebook. false (default) = show the plan only; true = remove what the plan cell shows.
dbutils.widgets.dropdown("confirm", "false", ["false", "true"], "confirm: true = remove what the plan cell shows")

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
# MAGIC As in RUN. If `databricks.yml` changed since the deployment, this notebook says so and still removes the
# MAGIC deployment as it was deployed.

# COMMAND ----------
lab = steps.detect(dbutils, spark, display, ROOT, purpose="uninstall")

# COMMAND ----------
# MAGIC %md
# MAGIC ### Plan
# MAGIC What the uninstall cell would remove. Changes nothing.
# MAGIC
# MAGIC **Purpose:** the dry run (teardown with `apply=False`): every object that would be removed and every one that
# MAGIC would be kept for manual review because the lab has no proof it created it.

# COMMAND ----------
PLAN = steps.uninstall_plan(lab)

# COMMAND ----------
# MAGIC %md
# MAGIC ### Uninstall
# MAGIC Removes exactly what the plan cell above showed in this session, and only while the `confirm` widget is `true`;
# MAGIC if the deployment changed since the plan, it stops and removes nothing (run the plan cell again). With
# MAGIC `confirm` = `false` it prints the plan again and removes nothing.
# MAGIC
# MAGIC **Cleanup, in this order** (only what the plan listed): export results; remove the evidence schedule; run
# MAGIC manifest teardown (or audit-results cleanup); remove receipt-backed ACLs and identities; then remove bundle
# MAGIC resources: model services, dashboard, runner tables, schemas, jobs, the lab-created warehouse, and bundle folder.
# MAGIC Objects the lab can't prove it created are never removed; they stay listed for manual review.

# COMMAND ----------
UNINSTALLED = steps.uninstall(lab, globals().get("PLAN"), steps.confirmed(dbutils), dbutils=dbutils)

# COMMAND ----------
# After a successful uninstall the cell above removed the `confirm` widget: it comes back here at false.
steps.confirm_widget(dbutils)

# COMMAND ----------
# The exit value (a job run's output): the deployment found plus each step's result, as JSON
dbutils.notebook.exit(steps.exit_value(lab, uninstall=UNINSTALLED))
