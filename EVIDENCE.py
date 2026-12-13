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

# COMMAND ----------
EVIDENCE = steps.evidence(lab, globals().get("CHECK"))

# COMMAND ----------
dbutils.notebook.exit(steps.exit_value(lab, evidence=EVIDENCE))
