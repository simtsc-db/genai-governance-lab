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
# MAGIC
# MAGIC **Where it runs:** task `inventory` of the `<prefix>_audit` job (both targets), after 20_audit_settings (which
# MAGIC registered the suite run), as the job owner (the deploying user; no `run_as`). The checks themselves are in
# MAGIC `src/lib/inventory.py`; the test IDs and descriptions are the `kind: inventory` entries of
# MAGIC `expectations/controls.yml` (P-09 … P-16, A-06, A-07, G-05, T-03 … T-06, B-10 … B-12, S-02, S-03, V-03, R-02,
# MAGIC C-03, C-04, O-04).
# MAGIC
# MAGIC **Bootstrap**, three cells: `%pip install` the pinned `databricks-sdk` and `pyyaml`; `restartPython()` so the
# MAGIC installed versions are the ones imported; then find `src/lib` (next to this notebook, in a Git folder or in the
# MAGIC bundle's deployed files), import `checks` and `inventory` and read the widgets (`catalog`, `schema`,
# MAGIC `warehouse_id`, `account_inventory`).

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
from checks import Recorder, name, q, suite_run_id, sealed_table_ids, verify_sealed_table_id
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
SEALED = sealed_table_ids(dbutils)
rec = Recorder(spark, C, S, persona="admin", run_id=RUN, ids=SEALED, workspace=w)
DETAIL = f"{T}.{inv.DETAIL_TABLE}"
verify_sealed_table_id(DETAIL, SEALED, w)          # before anything is collected: a replaced table stops the job

# COMMAND ----------
# MAGIC %md
# MAGIC ## Collect the workspace inventory — inventory (no verdict)
# MAGIC **Purpose:** read every workspace inventory item with GET requests and SELECT statements only; nothing is
# MAGIC changed. **Runs as:** the job owner; what it can't read is recorded with collection state `denied`,
# MAGIC `not_exposed` or `partial` instead of a guess.
# MAGIC
# MAGIC Account items (`inventory.ACCOUNT_CHECKS`: account settings, OAuth app connections, account IP access lists,
# MAGIC network policies, budgets) are not read here. With `account_inventory` = `shell` the runner collects them after
# MAGIC this job with your account profile; otherwise they get `not_collected` records with the note why.

# COMMAND ----------
def sql(statement):
    return [r.asDict() for r in spark.sql(statement).collect()]

results = inv.WorkspaceInventory(w, sql, str(w.get_workspace_id()), WH).collect()
if not ACCOUNT_BY_SHELL:
    for tid in inv.ACCOUNT_CHECKS:
        results[tid] = (inv.not_collected_records(tid), "account item: " + inv.ACCOUNT_NOTE)

# COMMAND ----------
# MAGIC %md
# MAGIC ## Write the inventory — inventory (no verdict)
# MAGIC **Outcomes:** one **INFO** row per check in `test_results` (summary text and evidence), never PASS / FAIL.
# MAGIC
# MAGIC **Creates / changes:** the detail records appended to `test_results_detail` and the summary rows appended to
# MAGIC `test_results`; each write comes right after a check that the table still has its sealed UC table ID (the
# MAGIC detail table was also checked once before anything was collected).

# COMMAND ----------
from pyspark.sql.types import StructType
rows = []
for tid, (records, headline) in results.items():
    text, ev = inv.summary(tid, records, headline=headline, collected_by="notebook")
    rec.record(tid, "INFO", text, ev)
    rows += inv.detail_rows(RUN, tid, records, "notebook")
if rows:
    frame = spark.createDataFrame(rows, StructType.fromDDL(inv.DETAIL_TABLE_COLS)).select(*inv.DETAIL_COLS)
    verify_sealed_table_id(DETAIL, SEALED, w)      # why again: right before the write, not only before collecting
    frame.write.mode("append").saveAsTable(DETAIL)
    print(f"Wrote {len(rows)} inventory detail rows to {DETAIL}")
rec.flush()
