# Databricks notebook source
# MAGIC %md
# MAGIC # 16 · Genie Agent (lab target)
# MAGIC Creates (or updates) the lab Genie Agent over `patient_visits` and `clinical_notes_masked`
# MAGIC and sets its permissions, the controls from the deck's **Layer 4a**:
# MAGIC
# MAGIC * clinicians and PII readers: **CAN RUN**
# MAGIC * outsiders: **no permission** (test A-03)
# MAGIC
# MAGIC Note what is *not* configured here: no masking, filtering or PII rules. Genie runs SQL as the
# MAGIC asking user, so the Unity Catalog policies from step 10 do all of that.
# MAGIC
# MAGIC **Where it runs:** task `genie_agent` of the `<prefix>_setup` job (lab target), after 15_masked_notes, as the job
# MAGIC owner (the deploying user; no `run_as`). It records no test result; the persona probes (30) ask this agent the
# MAGIC questions behind A-01 … A-04.

# COMMAND ----------
# MAGIC %md Pinned dependencies (one place for every notebook: `src/constraints.txt`).
# MAGIC
# MAGIC **Bootstrap**, three cells: `%pip install` the pinned `databricks-sdk` and `pyyaml`; `restartPython()` so the
# MAGIC installed versions are the ones imported; then one cell that finds `src/lib`, imports the helpers and does the
# MAGIC whole job (described below).

# COMMAND ----------
# MAGIC %pip install -q -c ../constraints.txt databricks-sdk pyyaml

# COMMAND ----------
dbutils.library.restartPython()

# COMMAND ----------
# MAGIC %md
# MAGIC ## Create or update the Genie Agent and set CAN RUN — A-01, A-02, A-03, A-04 setup
# MAGIC **Purpose:** one lab Genie Agent the personas can ask. **Control:** access is the agent's sharing ACL (CAN RUN);
# MAGIC data protection is only Unity Catalog's, applied because Genie runs SQL as the asking user.
# MAGIC
# MAGIC **Runs as / prerequisites:** the job owner, with access to the SQL warehouse `warehouse_id` and to the lab tables.
# MAGIC Widgets `catalog`, `schema`, `warehouse_id`, `clinicians_group`, `pii_readers_group` (set by the runner).
# MAGIC `lab_setup_status` from steps 10 and 15.
# MAGIC
# MAGIC **What the cell does, in order:**
# MAGIC 1. Data sources: `patient_visits`, plus `clinical_notes_masked` only when `notes_masking_check` is `ok`.
# MAGIC 2. Ownership: walks the manifest's `genie_space` rows in reverse collection order; chronological order is not
# MAGIC    guaranteed. A space is updated in place only if it passes `genie_space_owned`: it requires creation proof and
# MAGIC    either a matching lab title/description pair or the exact title recorded at creation.
# MAGIC    A recorded space that fails this is marked unproven, left untouched and listed for manual review at teardown.
# MAGIC    A space ID named only in `lab_setup_status` is never adopted.
# MAGIC 3. Update the owned space (same ID); if there is none, or the update fails, create a new space and record it as
# MAGIC    created, with the title the workspace actually gave it.
# MAGIC 4. Permissions: CAN RUN for the clinicians and PII readers groups; the outsiders group gets no entry (A-03).
# MAGIC 5. `lab_setup_status` key `genie_space_id` (delete + insert, each after the sealed-ID check), read by the probes (30).
# MAGIC
# MAGIC **Creates / changes:** at most one Genie space, its ACL entries, one `lab_setup_status` key, manifest rows.
# MAGIC
# MAGIC **Cleanup:** teardown trashes the space only with the same proof: it requires creation proof and either a
# MAGIC matching lab title/description pair or the exact title recorded at creation;
# MAGIC anything else is listed for manual review.

# COMMAND ----------
import os, sys, json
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
from checks import Manifest, name, q, principal, suite_run_id, genie_space_owned, has_proof, LAB_GENIE_TITLE, \
    LAB_GENIE_DESCRIPTION, sealed_table_ids, guarded_sql_write
from databricks.sdk import WorkspaceClient
from databricks.sdk.service.iam import AccessControlRequest, PermissionLevel

for k, d in [("catalog", "main"), ("schema", "genie_governance_lab"), ("warehouse_id", ""),
             ("clinicians_group", ""), ("pii_readers_group", "")]:
    dbutils.widgets.text(k, d)
C, S, WH = (dbutils.widgets.get(k) for k in ("catalog", "schema", "warehouse_id"))
name(C, "catalog"); name(S, "schema"); name(WH, "warehouse_id")
TITLE = LAB_GENIE_TITLE   # fixed: ownership checks compare the exact (title, description) pair
T = f"{q(C)}.{q(S)}"
SEALED = sealed_table_ids(dbutils)
w = WorkspaceClient()
man = Manifest(spark, C, S, "16_genie_agent", suite_run_id(dbutils))

status = {r.key: r.value for r in spark.table(f"{T}.lab_setup_status").collect()}
# The masked notes are attached only if 15_masked_notes validated them (no NRIC, phone or name left).
NOTES_OK = status.get("notes_masking_check") == "ok"
tables = ([{"identifier": f"{C}.{S}.clinical_notes_masked"}] if NOTES_OK else []) + [{"identifier": f"{C}.{S}.patient_visits"}]
print("masked notes attached:", NOTES_OK, "| check:", status.get("notes_masking_check"))
serialized = json.dumps({
    "version": 2,
    "data_sources": {"tables": tables},
    "config": {"sample_questions": [
        {"id": "a1b2c3d4e5f60718293a4b5c6d7e8f90", "question": ["List 5 diabetes patients with their NRIC, name and facility"]},
        {"id": "b1b2c3d4e5f60718293a4b5c6d7e8f90", "question": ["How many visits per facility?"]}]}})

# Only a space whose title AND description are exactly a pair a lab version set (LAB_GENIE_PAIRS) is updated in
# place or adopted. A recorded space that no longer matches is not touched: its manifest row is marked unproven
# (teardown lists it for manual review) and a new lab space is created.
def detail_of(m):
    try:
        d = json.loads(m.get("detail") or "{}")
        return d if isinstance(d, dict) else {}
    except (TypeError, ValueError):
        return {}

space_id, keep_title = None, None
for m in reversed(man.items("genie_space")):
    if detail_of(m).get("unproven"):
        continue
    try:
        sp = w.genie.get_space(m["object_id"])
    except Exception as e:
        print("recorded space not readable:", m["object_id"], str(e)[:200])
        continue
    if genie_space_owned(m.get("detail"), sp.title, sp.description):
        space_id = sp.space_id
        ct = detail_of(m).get("created_title")
        keep_title = sp.title if ct and sp.title == ct else None
        break
    why = ("recorded without creation proof (e.g. adopted by an earlier lab version)" if not has_proof(m.get("detail"))
           else "title/description is not a lab pair or the title recorded at creation")
    man.mark_row_unproven("genie_space", m["object_id"], m.get("detail"), f"{why}; not updated or trashed by the lab")
    print(f"recorded space {m['object_id']} ({sp.title!r}): {why}: not updated, listed for manual review at teardown")
# A space ID that only lab_setup_status names (earlier lab versions) has no independent creation provenance: its
# title/description pair can be copied by anyone, so it is never adopted. It is listed for manual review instead.
legacy_id = status.get("genie_space_id")
if legacy_id and not man.has("genie_space", legacy_id):
    print(f"Genie space {legacy_id} is named only in lab_setup_status (no creation proof): not adopted, not changed; "
          "review it by hand. A new lab space is created.")
if space_id:
    try:
        # in place, same space ID: also brings an existing space to the current title and description
        # (a space whose title the workspace made unique at creation keeps that exact recorded title)
        w.genie.update_space(space_id, serialized_space=serialized, title=keep_title or TITLE,
                             description=LAB_GENIE_DESCRIPTION, warehouse_id=WH)
    except Exception as e:
        # why create instead of stopping: the probes need an agent; the old one keeps its manifest row for teardown
        print("could not update", space_id, "-", str(e)[:200], "; creating a new one")
        space_id = None
if not space_id:
    space_id = w.genie.create_space(warehouse_id=WH, serialized_space=serialized, title=TITLE,
        description=LAB_GENIE_DESCRIPTION).space_id
    # The workspace may make the title unique (timestamp) if another deployment uses it: record what it really is.
    created_title = w.genie.get_space(space_id).title
    man.record_created("genie_space", space_id, {"title": TITLE, "created_title": created_title})
    if created_title != TITLE:
        print(f"the workspace titled the new space {created_title!r} (title already in use); recorded as created")
print("Genie Agent:", space_id)

acl = [AccessControlRequest(group_name=principal(dbutils.widgets.get(g)), permission_level=PermissionLevel.CAN_RUN)
       for g in ("clinicians_group", "pii_readers_group") if dbutils.widgets.get(g)]
w.permissions.update("genie", space_id, access_control_list=acl)

guarded_sql_write(spark, f"{T}.lab_setup_status",
                  f"DELETE FROM {T}.lab_setup_status WHERE key = 'genie_space_id'", SEALED, w)
guarded_sql_write(spark, f"{T}.lab_setup_status",
                  f"INSERT INTO {T}.lab_setup_status VALUES ('genie_space_id', :v)", SEALED, w, {"v": space_id})
host = w.config.host.rstrip("/")
displayHTML(f'<a href="{host}/genie/rooms/{space_id}">Open the lab Genie Agent</a>')
