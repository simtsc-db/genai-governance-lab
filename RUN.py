# Databricks notebook source
# MAGIC %md
# MAGIC # RUN · GenAI governance lab
# MAGIC 1. In this Git folder, before **Deploy**: in `databricks.yml` set `catalog` / `prefix` and choose the **SQL
# MAGIC    warehouse** (uncomment exactly one include line: `warehouse/existing.yml` plus its ID in that file, or
# MAGIC    `warehouse/lab_created.yml` for a dedicated lab warehouse). Then Deploy (target `audit` or `lab`; see
# MAGIC    `docs/workspace-setup.md`). The lab never picks a warehouse; preflight shows the one the deployment uses.
# MAGIC 2. Here: pick the same **target**, fill `catalog` / `prefix` (prefilled from `databricks.yml`) and, for `lab`,
# MAGIC    `account_id`.
# MAGIC 3. **action** `preflight` → read the table → **action** `run` with **confirm** `yes`.
# MAGIC
# MAGIC | action | what it does |
# MAGIC |---|---|
# MAGIC | `preflight` | the table of what `run` would do: will run / will SKIP and why / needs a manual step. Changes nothing. |
# MAGIC | `run` | preflight, then (only with confirm=yes) the whole suite; skips finished steps, resumes an unfinished suite. `lab` also creates the personas and schedules one evidence run about 24 h later |
# MAGIC | `results` | the latest suite: MISSING / PENDING spelled out, MANUAL tests with their instruction, the dashboard link |
# MAGIC | `evidence` | `lab` only, with confirm=yes: run the evidence job now for the latest finished suite (when its scheduled run didn't happen) |
# MAGIC | `uninstall-plan` | what uninstall would remove. Changes nothing. |
# MAGIC | `uninstall` | the plan, then (only with confirm=yes) export and remove everything the lab created, personas included |
# MAGIC
# MAGIC The same runner (`src/lib/runner.py`) drives `./lab` in a shell. Set **confirm** back to `no` after a run.

# COMMAND ----------
# MAGIC %pip install -q -c src/constraints.txt databricks-sdk pyyaml

# COMMAND ----------
dbutils.library.restartPython()

# COMMAND ----------
import os, sys, yaml
def _root():  # the folder holding src/lib (this Git folder, or the bundle's deployed files)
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
from runner import ACTIONS, TARGETS, WIDGETS, ConfigError, Runner, Stop, parse_config

# catalog and prefix default to what databricks.yml (the file the Deploy button used) says
try:
    _vars = yaml.safe_load(open(os.path.join(ROOT, "databricks.yml"))).get("variables") or {}
except Exception:
    _vars = {}
_defaults = {"catalog": str((_vars.get("catalog") or {}).get("default") or ""),
             "prefix": str((_vars.get("prefix") or {}).get("default") or "")}
for k, d, label in WIDGETS:
    d = _defaults.get(k) or d
    if k == "action":
        dbutils.widgets.dropdown(k, d, list(ACTIONS), label)
    elif k == "target":
        dbutils.widgets.dropdown(k, d, list(TARGETS), label)
    elif k == "confirm":
        dbutils.widgets.dropdown(k, d, ["no", "yes"], label)
    else:
        dbutils.widgets.text(k, d, label)

# COMMAND ----------
from databricks.sdk import WorkspaceClient
import databricks.sdk, pandas as pd
try:
    cfg = parse_config({k: dbutils.widgets.get(k) for k, _, _ in WIDGETS})
except ConfigError as e:
    raise RuntimeError(f"STOP: {e}") from None
lab = Runner(WorkspaceClient(), spark, cfg, display=lambda rows: display(pd.DataFrame(rows)),
             docs_dir=os.path.join(ROOT, "docs"))
print(f"action={cfg.action} target={cfg.target} schema={cfg.full_schema} prefix={cfg.prefix} "
      f"sdk={databricks.sdk.version.__version__}")

# COMMAND ----------
import json
try:
    if cfg.action == "preflight":
        out = lab.preflight()
        out = {"blockers": out["blockers"]}
        print("Nothing changed. Next: action=run with confirm=yes" if not out["blockers"] else
              "Fix the STOP rows first; nothing changed.")
    elif cfg.action == "run":
        out = {"suite_run_id": lab.run()}
    elif cfg.action == "results":
        out = {k: v for k, v in lab.results().items() if k != "rows"}
    elif cfg.action == "evidence":
        out = {k: v for k, v in lab.evidence().items() if k != "rows"}
    elif cfg.action == "uninstall-plan":
        out = lab.teardown(apply=False)
    elif cfg.action == "uninstall":
        out = lab.uninstall()
except Stop as e:
    # An expected stop condition with a clear reason (including "not confirmed"): the cell fails with it.
    raise RuntimeError(f"STOP ({cfg.action}): {e}") from None
dbutils.notebook.exit(json.dumps({"action": cfg.action, "ok": True, "result": out}, default=str)[:30000])
