# Databricks notebook source
# MAGIC %md
# MAGIC # 10 · Unity Catalog policies (lab target)
# MAGIC Applies the controls the deck describes in **Layer 2**, all on the sandbox schema:
# MAGIC
# MAGIC 1. **Column masks** on `nric` and `patient_name`: cleartext only for the PII readers group (D-01).
# MAGIC 2. **Row filter** on `facility`: one facility unless you're in the all-facilities group (D-02).
# MAGIC 3. **ABAC**: the system classification tag `class.phone_number` on `phone` plus one schema-level mask policy (D-03).
# MAGIC 4. **ABAC for Singapore identifiers**: one schema-level mask policy for every column that Data Classification
# MAGIC    tags `class.sg_nric`, `class.sg_fin` or `class.sg_work_permit_number` (D-08).
# MAGIC 5. **Grants**: `USE SCHEMA` on the lab and tools schemas (run time, so no identity is needed at deploy time); personas can read `patient_visits` and the masked notes, never the raw notes (D-04); each persona
# MAGIC    can write only its own results staging table.
# MAGIC
# MAGIC Outcomes go to `lab_setup_status`, which the persona probes read to tell FAIL from "not set up".
# MAGIC Everything created or granted is recorded in `lab_manifest`.
# MAGIC
# MAGIC **Where it runs:** task `uc_policies` of the `<prefix>_setup` job (lab target), after 00_setup_data; as the job
# MAGIC owner (the deploying user; no `run_as`). It records no test result itself: each step writes `ok` or
# MAGIC `error: <first line>` under its own key in `lab_setup_status`, and a failed step does not stop the others. The
# MAGIC persona probes (30) read these keys, so a test whose setup step failed can be reported as SKIP with that reason
# MAGIC (for example D-03 while `abac_policy` isn't `ok`) instead of a FAIL that would blame the control.

# COMMAND ----------
# MAGIC %md Pinned dependencies (one place for every notebook: `src/constraints.txt`).
# MAGIC
# MAGIC **Bootstrap**, three cells: `%pip install` the pinned `databricks-sdk` and `pyyaml`; `restartPython()` so the
# MAGIC freshly installed versions are the ones imported; then find `src/lib` (next to this notebook, in a Git folder or
# MAGIC in the bundle's deployed files), import the helpers from `checks.py` and read the widgets. Group names are
# MAGIC validated by `principal()`, catalog and schema by `name()`, and tag keys by `tag_key()` before they reach any
# MAGIC SQL text. `run(key, sql)` runs one statement and records its outcome under `key`.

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
from checks import Manifest, q, qp, sql_str, principal, tag_key, suite_run_id, first_line, lab_names, name, \
    refresh_rows, SETUP_STATUS_COLS, sealed_table_ids

dbutils.widgets.text("catalog", "main")
dbutils.widgets.text("schema", "genie_governance_lab")
dbutils.widgets.text("resource_prefix", "lab")
N = lab_names(dbutils.widgets.get("resource_prefix"))
MASK_FN, FILTER_FN, ABAC_FN = N["mask_fn"], N["filter_fn"], N["abac_mask_fn"]
for g in ("clinicians_group", "pii_readers_group", "all_facilities_group", "outsiders_group"):
    dbutils.widgets.text(g, "")
dbutils.widgets.text("pii_tag_key", "class.phone_number")
dbutils.widgets.text("pii_tag_value", "")
dbutils.widgets.text("nric_tag_keys", "class.sg_nric,class.sg_fin,class.sg_work_permit_number")
SEALED = sealed_table_ids(dbutils)
TAG, TAGV = tag_key(dbutils.widgets.get("pii_tag_key")), dbutils.widgets.get("pii_tag_value")
if TAGV:
    tag_key(TAGV)
SG_TAGS = [tag_key(t.strip()) for t in dbutils.widgets.get("nric_tag_keys").split(",") if t.strip()]
C, S = name(dbutils.widgets.get("catalog"), "catalog"), name(dbutils.widgets.get("schema"), "schema")
T = f"{q(C)}.{q(S)}"
G_CLIN, G_PII, G_ALL, G_OUT = (principal(dbutils.widgets.get(g), g) for g in
                               ("clinicians_group", "pii_readers_group", "all_facilities_group", "outsiders_group"))
PERSONA_GROUP = {"clinician": G_CLIN, "pii_reader": G_PII, "outsider": G_OUT}
RUN = suite_run_id(dbutils)
man = Manifest(spark, C, S, "10_uc_policies", RUN)
from databricks.sdk import WorkspaceClient
w = WorkspaceClient()                              # immutable UC IDs for the manifest (functions, policies, tables)
legacy = {r.key: r.value for r in spark.table(f"{T}.lab_setup_status").collect()} \
    if spark.catalog.tableExists(f"{C}.{S}.lab_setup_status") else {}
status = {}

# why keep going on errors: every setup step is reported separately, so one missing privilege skips only the tests
# that need that step (SKIP with this reason) and not the whole suite
def run(key, sql, args=None):
    try:
        spark.sql(sql, args=args) if args else spark.sql(sql)
        status[key] = "ok"
    except Exception as e:  # keep going; the persona probes report SKIP with this reason
        status[key] = f"error: {first_line(e)}"
    print(key, "->", status[key])
    return status[key] == "ok"

# COMMAND ----------
# MAGIC %md ## 1–2 · Column masks and row filter (classic UC functions) — D-01, D-02
# MAGIC **Purpose:** the per-table controls the persona probes test. **Control:** the mask function returns the value
# MAGIC in cleartext only to members of the PII readers group (`is_account_group_member`), otherwise `*****` plus the
# MAGIC last character; it is set on `nric` and `patient_name`. The row filter keeps all four facilities for the
# MAGIC all-facilities group and only `Polyclinic North` for everyone else.
# MAGIC
# MAGIC **Runs as / prerequisites:** the job owner, who owns `patient_visits` (created by 00) and holds
# MAGIC `CREATE FUNCTION` on the lab schema; the group widgets are set by the runner.
# MAGIC
# MAGIC **Outcomes:** `lab_setup_status` keys `mask_fn`, `filter_fn`, `mask_nric`, `mask_name`, `row_filter`. The
# MAGIC verdicts (PASS/FAIL against `expectations/controls.yml`: D-01 masked for clinician and outsider, cleartext for
# MAGIC the PII reader; D-02 one facility vs four) are written later by the persona probes.
# MAGIC
# MAGIC **Creates / changes:** two functions (`CREATE OR REPLACE`, recorded in `lab_manifest` with their new UC IDs only
# MAGIC when the statement succeeded); a column mask on two columns and a row filter on `patient_visits`.
# MAGIC
# MAGIC **Cleanup:** teardown drops the functions while their UC IDs match the manifest; the masks and the filter go
# MAGIC with the table.

# COMMAND ----------
if run("mask_fn", f"""CREATE OR REPLACE FUNCTION {T}.{q(MASK_FN)}(v STRING) RETURNS STRING
  COMMENT 'Cleartext for the PII readers group, otherwise masked'
  RETURN CASE WHEN is_account_group_member({sql_str(G_PII)}) THEN v ELSE concat('*****', right(v, 1)) END"""):
    man.record_uc("function", f"{C}.{S}.{MASK_FN}", w, replaced_now=True)
if run("filter_fn", f"""CREATE OR REPLACE FUNCTION {T}.{q(FILTER_FN)}(f STRING) RETURNS BOOLEAN
  COMMENT 'All facilities for the all-facilities group, otherwise Polyclinic North only'
  RETURN is_account_group_member({sql_str(G_ALL)}) OR f = 'Polyclinic North'"""):
    man.record_uc("function", f"{C}.{S}.{FILTER_FN}", w, replaced_now=True)
run("mask_nric", f"ALTER TABLE {T}.patient_visits ALTER COLUMN nric SET MASK {T}.{q(MASK_FN)}")
run("mask_name", f"ALTER TABLE {T}.patient_visits ALTER COLUMN patient_name SET MASK {T}.{q(MASK_FN)}")
run("row_filter", f"ALTER TABLE {T}.patient_visits SET ROW FILTER {T}.{q(FILTER_FN)} ON (facility)")

# COMMAND ----------
# MAGIC %md ## 3 · ABAC: governed tag + one policy for every tagged column — D-03
# MAGIC Governed tags are account-level objects. If the lab can't create one (no permission, or the
# MAGIC account's tag limit is reached), set the bundle variables `pii_tag_key` / `pii_tag_value` to an
# MAGIC existing governed tag and rerun this task. System tags (`class.*`) are never created or deleted.
# MAGIC
# MAGIC **Purpose:** show that one schema-level policy masks a column because of its tag, with no mask on the table
# MAGIC itself. **Control:** the policy `COLUMN MASK ... TO account users EXCEPT <PII readers> ... MATCH COLUMNS
# MAGIC has_tag(<key>)` (or `has_tag_value` when `pii_tag_value` is set), applied to `phone` through the tag.
# MAGIC
# MAGIC **Runs as / prerequisites:** the job owner; creating a non-system governed tag needs the account-level tag
# MAGIC policy permission. The default key `class.phone_number` is a system tag, so nothing is created at account level.
# MAGIC
# MAGIC **Outcomes:** `lab_setup_status` keys `governed_tag`, `abac_mask_fn`, `tag_phone`, `abac_policy`; the D-03 verdict
# MAGIC comes from the persona probes.
# MAGIC
# MAGIC **Creates / changes:** a governed tag policy only if the key isn't listed yet and isn't `class.*` (recorded as
# MAGIC created, proof: absent in the list just before); the ABAC mask function; the tag on `patient_visits.phone`; the
# MAGIC schema policy.
# MAGIC
# MAGIC **Cleanup:** teardown deletes the policy and function while their UC IDs match the manifest, and the governed tag
# MAGIC only when its manifest row has the creation proof (and its `delete_governed_tag` widget is `true`, the default);
# MAGIC a tag adopted from an earlier lab version's `lab_setup_status` is never deleted, only listed for manual review.

# COMMAND ----------
from databricks.sdk import WorkspaceClient
from databricks.sdk.service.tags import TagPolicy, Value
w = WorkspaceClient()
try:
    existing = {t.tag_key for t in w.tag_policies.list_tag_policies()}
    # why list first: the listing is the proof that the tag was absent, so teardown may delete only a tag this run made
    if TAG not in existing and not TAG.startswith("class."):
        w.tag_policies.create_tag_policy(TagPolicy(tag_key=TAG, description="GenAI governance lab: PII class",
                                                   values=[Value(name=TAGV)] if TAGV else None))
        man.record_created("governed_tag", TAG)          # absent before (listed above), created by this run
    elif legacy.get("governed_tag_created_by_lab") == TAG:
        man.add("governed_tag", TAG, {"adopted_from": "lab_setup_status"})
    status["governed_tag"] = "ok"
except Exception as e:
    status["governed_tag"] = f"error: {first_line(e)}"
print("governed_tag ->", status["governed_tag"])

MATCH = f"has_tag_value('{TAG}', '{TAGV}')" if TAGV else f"has_tag('{TAG}')"
if run("abac_mask_fn", f"""CREATE OR REPLACE FUNCTION {T}.{q(ABAC_FN)}(v STRING) RETURNS STRING
  RETURN concat('*****', right(v, 1))"""):
    man.record_uc("function", f"{C}.{S}.{ABAC_FN}", w, replaced_now=True)
run("tag_phone", f"ALTER TABLE {T}.patient_visits ALTER COLUMN phone SET TAGS ('{TAG}' = '{TAGV}')" if TAGV
    else f"ALTER TABLE {T}.patient_visits ALTER COLUMN phone SET TAGS ('{TAG}')")
if run("abac_policy", f"""CREATE OR REPLACE POLICY {q(N["abac_policy"])} ON SCHEMA {T}
  COMMENT 'GenAI governance lab: mask every column tagged {TAG}, except for PII readers'
  COLUMN MASK {T}.{q(ABAC_FN)}
  TO `account users` EXCEPT {qp(G_PII)}
  FOR TABLES
  MATCH COLUMNS {MATCH} AS c
  ON COLUMN c"""):
    man.record_uc("policy", f"{C}.{S}:{N['abac_policy']}", w, replaced_now=True)

# COMMAND ----------
# MAGIC %md ## 4 · ABAC for Singapore identifiers (Data Classification tags)
# MAGIC Data Classification tags NRIC, FIN and work permit numbers with `class.sg_nric`, `class.sg_fin` and
# MAGIC `class.sg_work_permit_number` (SG-region workspaces). One policy masks every such column in the schema.
# MAGIC Data Classification needs cross-Geo processing in the Asia Geo (Designated Services), so with in-Geo
# MAGIC enforcement on it is unavailable and tags nothing. The documented fallback is to apply the same tags by
# MAGIC hand, so the lab sets `class.sg_nric` **manually** on one column of a separate table,
# MAGIC `sg_identifiers_simulated`, and labels it SIMULATED everywhere (table comment, manifest, D-08 evidence).
# MAGIC If Unity Catalog refuses to set the system tag by hand, nothing is faked and D-08 reports that.
# MAGIC
# MAGIC **Control (D-08):** every column tagged with one of `nric_tag_keys` is covered by a schema mask policy, cleartext
# MAGIC only for the PII readers group. **Outcomes:** `lab_setup_status` keys `abac_sg_policy` (and, on the per-tag
# MAGIC fallback, `abac_sg_policy_combined` with the combined statement's error and `abac_sg_policy_<n>`), `sg_sim_table`,
# MAGIC `sg_tag_simulated`. The D-08 verdict is written by 25_platform_probe (PASS when every tagged column is covered;
# MAGIC INFO when classification isn't enabled or no tags exist).
# MAGIC
# MAGIC **Creates / changes:** one combined policy, or one policy per tag key when the combined `OR` match is refused;
# MAGIC the table `sg_identifiers_simulated` (20 synthetic rows from `patient_visits`) and its hand-set tag, recorded
# MAGIC with `simulated: true`. **Cleanup:** teardown deletes the policies and the table while their UC IDs match the
# MAGIC manifest.

# COMMAND ----------
SG_MATCH = " OR ".join(f"has_tag('{t}')" for t in SG_TAGS)
sg_ok = run("abac_sg_policy", f"""CREATE OR REPLACE POLICY {q(N["sg_policy"])} ON SCHEMA {T}
  COMMENT 'GenAI governance lab: mask every column Data Classification tags as a Singapore NRIC, FIN or work permit number, except for PII readers'
  COLUMN MASK {T}.{q(ABAC_FN)}
  TO `account users` EXCEPT {qp(G_PII)}
  FOR TABLES
  MATCH COLUMNS {SG_MATCH} AS c
  ON COLUMN c""")
if sg_ok:
    man.record_uc("policy", f"{C}.{S}:{N['sg_policy']}", w, replaced_now=True)
else:  # older runtimes: one policy per tag key
    # why: keep the combined statement's error under its own key; abac_sg_policy is "ok" only if every per-tag one is
    status["abac_sg_policy_combined"] = status["abac_sg_policy"]
    oks = []
    for i, t in enumerate(SG_TAGS):
        pname = f"{N['sg_policy']}_{i + 1}"
        if run(f"abac_sg_policy_{i + 1}", f"""CREATE OR REPLACE POLICY {q(pname)} ON SCHEMA {T}
              COMMENT 'GenAI governance lab: mask columns tagged {t}, except for PII readers'
              COLUMN MASK {T}.{q(ABAC_FN)} TO `account users` EXCEPT {qp(G_PII)}
              FOR TABLES MATCH COLUMNS has_tag('{t}') AS c ON COLUMN c"""):
            man.record_uc("policy", f"{C}.{S}:{pname}", w, replaced_now=True)
            oks.append(pname)
    status["abac_sg_policy"] = "ok" if len(oks) == len(SG_TAGS) else status["abac_sg_policy"]

if run("sg_sim_table", f"""CREATE OR REPLACE TABLE {T}.sg_identifiers_simulated
    COMMENT 'SIMULATED classification: the lab set class.sg_nric on nric by hand because Data Classification is not available here. Synthetic data.'
    AS SELECT visit_id, nric FROM {T}.patient_visits WHERE visit_id <= 20"""):
    man.record_uc("table", f"{C}.{S}.sg_identifiers_simulated", w, replaced_now=True)
    if run("sg_tag_simulated", f"ALTER TABLE {T}.sg_identifiers_simulated ALTER COLUMN nric SET TAGS ('{SG_TAGS[0]}')"):
        man.add("tag_assignment", f"{C}.{S}.sg_identifiers_simulated.nric", {"tag": SG_TAGS[0], "simulated": True})

# COMMAND ----------
# MAGIC %md ## 5 · Grants — D-01, D-02, D-03, D-04 prerequisites
# MAGIC `USE CATALOG` is granted only where a group doesn't already hold it, and recorded, so teardown revokes
# MAGIC only what the lab added. Each persona gets SELECT + MODIFY on **its own** staging results table only.
# MAGIC
# MAGIC **Purpose:** give each persona group exactly the access the tests assume, and take back what earlier lab versions
# MAGIC granted too widely. **Control (D-04, the raw half):** `clinical_notes_raw` is never granted to anyone; the
# MAGIC masked copy is granted by 15_masked_notes only after it passes its leak check.
# MAGIC
# MAGIC **Runs as / prerequisites:** the job owner, who can grant on the catalog, the lab and tools schemas and the lab
# MAGIC tables; the persona group widgets.
# MAGIC
# MAGIC **Creates / changes:** for each persona group: `USE SCHEMA` on the lab and the tools schema (unless already held
# MAGIC directly); `USE CATALOG` only if not held; `SELECT` on `patient_visits`; `SELECT, MODIFY` on its own
# MAGIC `test_results_<persona>` and `probe_log_<persona>`; `REVOKE` of any access to the shared `test_results` and of
# MAGIC `MODIFY` on the other personas' staging tables; finally `SELECT` on `lab_setup_status`. Then `lab_setup_status`
# MAGIC is refreshed in place (same UC table ID) with every key of this run.
# MAGIC
# MAGIC **Cleanup:** teardown revokes a `USE CATALOG` grant only when its manifest row has the before/after proof; a
# MAGIC lab group's `USE CATALOG` without that proof is kept and listed for manual review. Grants on the lab tables and
# MAGIC schemas go when uninstall removes them.

# COMMAND ----------
def direct_privs(securable: str, obj: str) -> set:
    return {(r.Principal, r.ActionType.replace("_", " ").upper())
            for r in spark.sql(f"SHOW GRANTS ON {securable} {obj}").collect()}

# Earlier lab versions recorded USE CATALOG grants without checking they were new: drop those unproven claims.
spark.sql(f"""DELETE FROM {T}.lab_manifest WHERE kind = 'catalog_grant'
              AND get_json_object(detail, '$.adopted_from') IS NOT NULL""")
# USE SCHEMA on the lab and tools schemas. The lab target deploys without any identity, so this run-time grant is
# what gives the personas schema access.
for sch in (S, f"{S}_tools"):
    try:
        held = direct_privs("SCHEMA", f"{q(C)}.{q(sch)}")
    except Exception as e:
        status[f"use_schema_{sch}"] = f"error: {first_line(e)}"; continue
    for p, g in PERSONA_GROUP.items():
        if (g, "USE SCHEMA") not in held and (g, "ALL PRIVILEGES") not in held:
            run(f"use_schema_{sch}_{p}", f"GRANT USE SCHEMA ON SCHEMA {q(C)}.{q(sch)} TO {qp(g)}")
cat_privs = direct_privs("CATALOG", q(C))
for p, g in PERSONA_GROUP.items():
    held = {a for (pr, a) in cat_privs if pr == g}
    if not held & {"USE CATALOG", "ALL PRIVILEGES"}:
        # why re-read the grants after the GRANT: only "absent before, present after" lets teardown revoke it later
        if run(f"use_catalog_{p}", f"GRANT USE CATALOG ON CATALOG {q(C)} TO {qp(g)}") and \
                (g, "USE CATALOG") in direct_privs("CATALOG", q(C)):
            # proof: absent before this run's GRANT, present after
            man.add("catalog_grant", f"{C}|{g}|USE CATALOG", {"confirmed_absent_before": True})
    elif man.has("catalog_grant", f"{C}|{g}|USE CATALOG"):
        status[f"use_catalog_{p}"] = "ok (added by an earlier run of this lab version, recorded)"
    else:
        status[f"use_catalog_{p}"] = "already held; not recorded (teardown keeps it)"
    run(f"select_visits_{p}", f"GRANT SELECT ON TABLE {T}.patient_visits TO {qp(g)}")
    run(f"results_staging_{p}", f"GRANT SELECT, MODIFY ON TABLE {T}.test_results_{p} TO {qp(g)}")
    run(f"probe_log_{p}", f"GRANT SELECT, MODIFY ON TABLE {T}.probe_log_{p} TO {qp(g)}")
    # Earlier lab versions let every persona MODIFY the shared results table; take that back.
    run(f"revoke_shared_results_{p}", f"REVOKE SELECT, MODIFY ON TABLE {T}.test_results FROM {qp(g)}")
    for other, og in PERSONA_GROUP.items():
        if other != p and og != g:
            run(f"revoke_staging_{other}_from_{p}", f"REVOKE MODIFY ON TABLE {T}.test_results_{other} FROM {qp(g)}")
            run(f"revoke_probe_log_{other}_from_{p}", f"REVOKE MODIFY ON TABLE {T}.probe_log_{other} FROM {qp(g)}")

# Keep keys written by later steps (e.g. genie_space_id) so a rerun updates the same Genie Agent.
for k, v in legacy.items():
    if not k.startswith(("use_catalog_", "select_status_", "modify_results_", "select_setup_status_")):
        status.setdefault(k, v)
# why last: the persona probes read this table, so it is written only after every step above has its outcome
refresh_rows(spark, f"{T}.lab_setup_status", SETUP_STATUS_COLS,
             [(k, str(v)) for k, v in status.items()], SEALED)   # same table ID
man.record_uc("table", f"{C}.{S}.lab_setup_status", w, replaced_now=False)   # refreshed in place, same ID
for p, g in PERSONA_GROUP.items():
    run(f"select_setup_status_{p}", f"GRANT SELECT ON TABLE {T}.lab_setup_status TO {qp(g)}")
display(spark.table(f"{T}.lab_setup_status"))
