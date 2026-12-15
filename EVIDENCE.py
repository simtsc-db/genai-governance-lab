# Databricks notebook source
# MAGIC %md
# MAGIC # EVIDENCE · GenAI governance lab (lab target, the next day)
# MAGIC The RUN notebook schedules one evidence run about 24 hours after the suite (audit logs and gateway usage arrive
# MAGIC within about a day). Use this notebook only if that scheduled run didn't happen: it runs the evidence job now for
# MAGIC the latest finished suite and writes only that suite's evidence results.
# MAGIC
# MAGIC | cell | what it does |
# MAGIC |---|---|
# MAGIC | setup, detect | as in RUN (lab target only). Nothing to fill in |
# MAGIC | check | which suite the evidence run covers. Changes nothing |
# MAGIC | evidence | runs the evidence job for exactly the suite the check cell showed, then shows the results |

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
# MAGIC As in RUN; stops unless the deployment is the `lab` target.

# COMMAND ----------
lab = steps.detect(dbutils, spark, display, ROOT, purpose="evidence")

# COMMAND ----------
# MAGIC %md
# MAGIC ### Check
# MAGIC Which finished suite the evidence run covers. Changes nothing.

# COMMAND ----------
CHECK = steps.evidence_check(lab)

# COMMAND ----------
# MAGIC %md
# MAGIC ### Evidence
# MAGIC Runs the evidence job for exactly the suite the check cell showed in this session.
# MAGIC
# MAGIC **Creates / changes:** one run of the `<prefix>_evidence` job (40_collect, then 50_evidence), which appends the
# MAGIC O-01, O-02, O-03 and G-04 rows for that suite. **Outcomes:** PASS, FAIL, SKIP, or PENDING while the logs haven't
# MAGIC arrived (run this notebook again later); then the results are shown.

# COMMAND ----------
EVIDENCE = steps.evidence(lab, globals().get("CHECK"))

# COMMAND ----------
# The exit value (a job run's output): the deployment found plus each step's result, as JSON
dbutils.notebook.exit(steps.exit_value(lab, evidence=EVIDENCE))
