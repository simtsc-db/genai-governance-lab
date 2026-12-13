# Databricks notebook source
# MAGIC %md
# MAGIC # 22 · Configuration inventory (read-only; both targets)
# MAGIC Records how the workspace is configured, without judging it: every row is **INFO** (no expected value, no
# MAGIC PASS / FAIL). One summary row per check goes to `test_results`, the records to `test_results_detail` (scope,
# MAGIC object, API and key, explicit and effective value, inheritance, collection state). Unknown values stay empty.
# MAGIC
# MAGIC Workspace items are read with the credentials of the identity running this job (reads only: GET requests and
# MAGIC SELECT statements). Account items (account settings, OAuth app connections, account IP access lists, network
# MAGIC policies, budgets) need an account login: they are collected only from the shell,
# MAGIC `./lab run --account-profile <profile>`. Without it they are recorded as `not_collected`.
# MAGIC No user names or e-mail addresses are recorded: users appear only as their type.

# COMMAND ----------
# MAGIC %pip install -q -c ../constraints.txt databricks-sdk pyyaml

# COMMAND ----------
dbutils.library.restartPython()

# COMMAND ----------
import os, sys
def _lab_lib():  # src/lib next to this notebook, in a Git folder or in the bundle's deployed files
    here = [os.getcwd()]
    try:
        nb = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
        here.append(os.path.dirname(nb if nb.startswith("/Workspace") else "/Workspace" + nb))
    except Exception:
        pass
    for d in (os.path.normpath(os.path.join(h, "..", "lib")) for h in here):
        if os.path.isfile(os.path.join(d, "checks.py")):
            return d
    raise RuntimeError(f"src/lib/checks.py not found next to this notebook (looked in {here})")
sys.path.insert(0, _lab_lib())
from checks import Recorder, load_person_names, name, q, suite_run_id, sealed_table_ids, verify_sealed_table_id
import inventory as inv
from databricks.sdk import WorkspaceClient

for k, d in [("catalog", "main"), ("schema", "genie_governance_lab"), ("warehouse_id", ""), ("account_inventory", "")]:
    dbutils.widgets.text(k, d)
C, S = name(dbutils.widgets.get("catalog")), name(dbutils.widgets.get("schema"))
WH = dbutils.widgets.get("warehouse_id")
# "shell": the runner collects the account items itself after this job (./lab run --account-profile)
ACCOUNT_BY_SHELL = dbutils.widgets.get("account_inventory").strip().lower() == "shell"
T = f"{q(C)}.{q(S)}"
RUN = suite_run_id(dbutils)
w = WorkspaceClient()
# the account's user names, in memory only: what is stored is checked against them (personal names -> <name>)
print("personal-name redaction:", load_person_names(lambda p, q: w.api_client.do("GET", p, query=q)))
SEALED = sealed_table_ids(dbutils)
rec = Recorder(spark, C, S, persona="admin", run_id=RUN, ids=SEALED, workspace=w)
DETAIL = f"{T}.{inv.DETAIL_TABLE}"
verify_sealed_table_id(DETAIL, SEALED, w)          # before anything is collected: a replaced table stops the job

# COMMAND ----------
def sql(statement):
    return [r.asDict() for r in spark.sql(statement).collect()]

results = inv.WorkspaceInventory(w, sql, str(w.get_workspace_id()), WH).collect()
if not ACCOUNT_BY_SHELL:
    for tid in inv.ACCOUNT_CHECKS:
        results[tid] = (inv.not_collected_records(tid), "account item: " + inv.ACCOUNT_NOTE)

# COMMAND ----------
from pyspark.sql.types import StructType
rows = []
for tid, (records, headline) in results.items():
    text, ev = inv.summary(tid, records, headline=headline, collected_by="notebook")
    rec.record(tid, "INFO", text, ev)
    rows += inv.detail_rows(RUN, tid, records, "notebook")
if rows:
    frame = spark.createDataFrame(rows, StructType.fromDDL(inv.DETAIL_TABLE_COLS)).select(*inv.DETAIL_COLS)
    verify_sealed_table_id(DETAIL, SEALED, w)
    frame.write.mode("append").saveAsTable(DETAIL)
    print(f"Wrote {len(rows)} inventory detail rows to {DETAIL}")
rec.flush()
