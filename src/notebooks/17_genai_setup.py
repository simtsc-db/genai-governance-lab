# Databricks notebook source
# MAGIC %md
# MAGIC # 17 · GenAI surfaces beyond Genie (lab target)
# MAGIC Sets up the objects the persona probes use to show that **every** GenAI surface follows the
# MAGIC same identities and Unity Catalog permissions:
# MAGIC
# MAGIC | Surface | Object | Who gets access |
# MAGIC |---|---|---|
# MAGIC | Agent tools (MCP, T-01) | UC function `<schema>_tools.<tool_fn>` | clinicians only (EXECUTE) |
# MAGIC | External MCP (B-04) | dummy connection `<schema>_tools.<prefix>_mcp_conn` | nobody (no USE CONNECTION) |
# MAGIC | External MCP (B-04b) | dummy connection `<schema>_tools.<prefix>_mcp_conn_builders` | clinicians only (USE CONNECTION) |
# MAGIC | Vector / AI Search | index over `clinical_notes_masked` | clinicians and PII readers (SELECT) |
# MAGIC | Model serving / agents | existing endpoint (`agent_endpoint`) | clinicians only (CAN_QUERY) |
# MAGIC | MLflow traces | lab experiment with one trace | PII readers only (CAN_READ) |
# MAGIC | Classic ML model (B-13 … B-18) | UC registered model `<prefix>_risk_model` (sklearn, version 1, alias `champion`) | clinicians only (EXECUTE); optional serving endpoint: clinicians only (CAN_QUERY) |
# MAGIC
# MAGIC Names come from `resource_prefix` (`checks.lab_names`; the default `lab` keeps the historical names).
# MAGIC The Unity Gateway model service `<prefix>_chat` is a bundle resource (`resources/lab/lab_chat.model_service.yml`),
# MAGIC deployed without identities because the personas don't exist at deploy time; this notebook binds its
# MAGIC identity-dependent settings (EXECUTE for clinicians and PII readers, the clinicians' rate limit) at run time if
# MAGIC they are missing.
# MAGIC Everything created here is recorded in `lab_manifest` and removed by `99_teardown`. Existing endpoints only get
# MAGIC lab-group ACL entries added where the group had none; teardown removes exactly those entries again.

# COMMAND ----------
# MAGIC %md
# MAGIC ## Bootstrap and helpers — shared prerequisites
# MAGIC **Purpose**: Install notebook dependencies, resolve the adjacent library, validate widget values and prepare status/manifest helpers.
# MAGIC **Runs as / prerequisites**: Facilitator identity on notebook compute; prior lab setup must supply schemas, groups, status table and sealed table inventory. Names are defined by `checks.lab_names`, not by this commentary.
# MAGIC **Control**: Shared setup for all probes below; these helpers do not run persona assertions.
# MAGIC **Outcomes**: `step` records returned strings verbatim, non-string returns as `ok`, and exceptions as `error: ...`. It returns false only for an error prefix; a `skip: manual review ...` still returns true, so callers must inspect status where required. Bootstrap failures outside `step` stop execution.
# MAGIC **Creates / changes**: Package installation and Python restart; workspace/SQL reads; removal of old adopted ACL claims from the manifest, without revoking their live entries.
# MAGIC **Safety**: Validate identifiers/principals and load sealed table IDs. The ACL helper reads direct entries, resolves unique group IDs, adds only for groups without a direct entry, then receipts only entries absent before and visible after. It does not replace existing group entries.
# MAGIC **Cleanup**: `99_teardown` removes receipted ACL entries only for the same group ID/name; unowned entries remain for manual review. The manifest is retained when cleanup cannot finish.

# COMMAND ----------
# MAGIC %pip install -q -c ../constraints.txt databricks-sdk "mlflow-skinny[databricks]" scikit-learn pyyaml

# COMMAND ----------
dbutils.library.restartPython()

# COMMAND ----------
import os, sys, time, json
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
from checks import Manifest, name, q, qp, principal, suite_run_id, first_line, lab_names, \
    refresh_rows, SETUP_STATUS_COLS, sealed_table_ids, lab_synthetic_tag, groups_named, is_not_found, \
    reuse_decision, uc_object_id, plain_values, manifest_detail
from databricks.sdk import WorkspaceClient
from databricks.sdk.service.iam import AccessControlRequest, PermissionLevel

for k, d in [("catalog", "main"), ("schema", "genie_governance_lab"), ("vs_endpoint", ""), ("agent_endpoint", ""),
             ("warehouse_id", ""), ("embedding_model", "databricks-qwen3-embedding-0-6b"), ("clinicians_group", ""),
             ("pii_readers_group", ""), ("all_facilities_group", ""), ("outsiders_group", ""), ("resource_prefix", "lab"),
             ("model_serving_test", "false")]:
    dbutils.widgets.text(k, d)
N = lab_names(dbutils.widgets.get("resource_prefix"))
TOOL_FN, NRIC_GUARD = N["tool_fn"], N["nric_guard"]
C, S = name(dbutils.widgets.get("catalog")), name(dbutils.widgets.get("schema"))
T, TOOLS = f"{q(C)}.{q(S)}", f"{q(C)}.{q(S + '_tools')}"
SEALED = sealed_table_ids(dbutils)
VS, AGENT, EMB = (dbutils.widgets.get(k) for k in ("vs_endpoint", "agent_endpoint", "embedding_model"))
for v in (VS, AGENT, EMB):
    if v:
        name(v, "endpoint name")
G_CLIN, G_PII, G_OUT, G_ALL = (principal(dbutils.widgets.get(k), k) for k in ("clinicians_group", "pii_readers_group", "outsiders_group", "all_facilities_group"))
w = WorkspaceClient()
man = Manifest(spark, C, S, "17_genai_setup", suite_run_id(dbutils))
legacy = {r.key: r.value for r in spark.table(f"{T}.lab_setup_status").collect()}
status = {}

def step(key, fn):
    try:
        v = fn(); status[key] = v if isinstance(v, str) else "ok"
    except Exception as e:
        status[key] = f"error: {first_line(e)}"
    print(key, "->", status[key])
    return not str(status[key]).startswith("error")

def direct_entries(acl):
    """{(group, level)} of direct (non-inherited) group entries."""
    return {(a.group_name, p.permission_level.value) for a in (acl.access_control_list or []) if a.group_name
            for p in (a.all_permissions or []) if not p.inherited and p.permission_level}

def add_acl_entries(obj_type, obj_id, wanted, get_acl, patch):
    """Read the ACL, add (group, level) only for groups with no direct entry, read it again, and record in the
    manifest ONLY entries that were absent before and are present now. Pre-existing entries are never claimed."""
    before = direct_entries(get_acl())
    groups_before = {g for g, _ in before}
    # ACL entries name the group; the group's immutable ID is recorded too, so teardown removes an entry only while
    # the group of that name is still the same group (not renamed, not deleted and recreated).
    ids = {}
    for g, _ in wanted:
        named = groups_named(w, g)
        if len(named) == 1:
            ids[g] = named[0][0]
    add = [(g, lvl) for g, lvl in wanted if g not in groups_before and g in ids]
    if add:
        patch(add)
    after = direct_entries(get_acl())
    confirmed = [(g, lvl) for g, lvl in add if (g, lvl) in after and (g, lvl) not in before]
    for g, lvl in confirmed:
        man.add("acl_entry", f"{obj_type}|{obj_id}|group|{g}|{lvl}", {"confirmed_absent_before": True,
                                                                     "group_id": ids[g]})
    return (f"added and confirmed {len(confirmed)} of {len(add)} new entr{'y' if len(add) == 1 else 'ies'}; "
            f"{len(wanted) - len(add)} group(s) already had an entry (not claimed, kept by teardown)")

# Earlier lab versions recorded ACL entries without checking they were new. Those claims can't be proven,
# so they are dropped from the manifest (teardown lists lab-group entries it doesn't own for manual review).
spark.sql(f"""DELETE FROM {T}.lab_manifest WHERE kind = 'acl_entry'
              AND get_json_object(detail, '$.adopted_from') IS NOT NULL""")

# COMMAND ----------
# MAGIC %md ## Agent tool exposed through managed MCP (T-01)
# MAGIC
# MAGIC **Purpose**: Provide a synthetic UC tool for managed MCP discovery and execution.
# MAGIC **Runs as / prerequisites**: Facilitator with function creation and grant authority in the tools schema; persona groups already exist.
# MAGIC **Control**: T-01 exercises clinicians' EXECUTE and other personas' denial.
# MAGIC **Outcomes**: `tool_fn` and `tool_grant` record `ok` or `error: ...`; the grant is attempted independently of creation success. Persona probes evaluate live access; setup status is not PASS/FAIL.
# MAGIC **Creates / changes**: Replaces the named SQL function, records its UC ID after success and grants clinicians EXECUTE; no external tool call.
# MAGIC **Safety**: This section uses CREATE OR REPLACE on the configured lab name, without an ownership precheck before replacement or grant. The recorded ID protects teardown, not the preceding replacement.
# MAGIC **Cleanup**: `99_teardown` drops the function only if its live UC ID matches the manifest; its grants disappear with it.

# COMMAND ----------
if step("tool_fn", lambda: spark.sql(f"""CREATE OR REPLACE FUNCTION {TOOLS}.{q(TOOL_FN)}(facility STRING)
  RETURNS INT COMMENT 'GenAI governance lab tool: bed capacity for a facility (synthetic)'
  RETURN CASE facility WHEN 'Polyclinic North' THEN 40 WHEN 'Polyclinic East' THEN 35
                       WHEN 'General Hospital West' THEN 600 ELSE 150 END""")):
    man.record_uc("function", f"{C}.{S}_tools.{TOOL_FN}", w, replaced_now=True)
step("tool_grant", lambda: spark.sql(f"GRANT EXECUTE ON FUNCTION {TOOLS}.{q(TOOL_FN)} TO {qp(G_CLIN)}"))

# COMMAND ----------
# MAGIC %md ## Dummy MCP connection (B-03, B-04)
# MAGIC
# MAGIC **Purpose**: Supply the connection boundary for external MCP registration denial.
# MAGIC **Runs as / prerequisites**: Facilitator with connection API access and tools-schema creation rights.
# MAGIC **Control**: B-04 uses this connection, which nobody may use, to show that CREATE SERVICE without USE CONNECTION can't register an MCP service. B-03 tests CREATE CONNECTION with its own probe connection and doesn't use this one.
# MAGIC **Outcomes**: `mcp_connection` records the full name either way; for an unproven connection a manual-review note is printed, and teardown lists it. Exceptions record `error: ...`; B-04 skips a missing/skip/error connection status and otherwise tests live registration permissions.
# MAGIC **Creates / changes**: Creates an HTTP connection to a placeholder with dummy credentials; grants no USE CONNECTION. API calls manage metadata and do not contact the placeholder.
# MAGIC **Safety**: GET not-found before POST and a successful GET after establish creation proof. Existing objects are not adopted; only a proven connection may have its comment patched. Older adopted rows are marked unproven.
# MAGIC **Cleanup**: `99_teardown` drops only connections with creation proof; unproven collisions remain for manual review. Connections have no immutable-ID recheck here.
# MAGIC A schema-level HTTP connection to a placeholder host. **Nobody gets USE CONNECTION**, so B-04 shows that
# MAGIC even a group allowed to create services (clinicians, `CREATE SERVICE` on the tools schema) can't register
# MAGIC an external MCP over a connection it hasn't been given. It never sends traffic.

# COMMAND ----------
UCAPI = "/api/2.1/unity-catalog"

def lab_connection(conn_name, comment):
    """(full_name, lab_owned). A connection counts as lab-owned only with creation proof: GET 404 before this run's
    POST, present after (or such a proven row from an earlier run). An existing connection is never adopted."""
    try:
        c = w.api_client.do("GET", f"{UCAPI}/connections/{C}.{S}_tools.{conn_name}")
    except Exception as e:
        if not is_not_found(e):
            raise
    else:
        full = c["full_name"]
        owned = man.proven("connection", full)
        if owned and c.get("comment") != comment:     # only a connection the lab proved it created
            w.api_client.do("PATCH", f"{UCAPI}/connections/{full}", body={"comment": comment})
        return full, owned
    full = w.api_client.do("POST", f"{UCAPI}/connections", body={
        "name": conn_name, "connection_type": "HTTP", "parent": f"schemas/{C}.{S}_tools", "comment": comment,
        "options": {"host": "https://mcp.example.com", "port": "443", "base_path": "/mcp",
                    "bearer_token": "lab-dummy-token"}})["full_name"]
    w.api_client.do("GET", f"{UCAPI}/connections/{full}")        # present now (absent before: 404 above)
    man.record_created("connection", full)
    return full, True

# Earlier lab versions adopted connections from status/comment/owner without creation proof. Keep those rows,
# marked unproven: teardown lists them for manual review and never drops them.
for c_ in man.mark_unproven("connection", "no creation proof (adopted by an earlier lab version)"):
    print("manifest: marked unproven (manual review at teardown):", c_)

def mcp_connection():
    full, owned = lab_connection(N["mcp_conn"],
                                 "GenAI governance lab: dummy MCP connection; nobody has USE CONNECTION. Safe to drop.")
    if not owned:
        # B-04 only needs a connection nobody may use; nothing is granted on it, and teardown won't drop it.
        print(f"{full} exists without creation proof: used for B-04 as is, listed for manual review at teardown")
    return full
step("mcp_connection", mcp_connection)

# COMMAND ----------
# MAGIC %md ## Builders' MCP connection (B-04b)
# MAGIC
# MAGIC **Purpose**: Give approved builders the allowed external MCP registration path.
# MAGIC **Runs as / prerequisites**: Facilitator with connection permission and schema grant authority; uses the connection helper above.
# MAGIC **Control**: B-04b needs this connection and USE CONNECTION; the schema CREATE SERVICE grant also supports B-01/B-02.
# MAGIC **Outcomes**: Connection name or `skip: connection name collision, not lab-owned (...)`; grant returns a confirmation, already-held explanation, dependent `skip`, or `error: ...`. B-04b skips when its fixture is unavailable.
# MAGIC **Creates / changes**: Creates the separate placeholder connection, adds clinicians' USE CONNECTION if missing, and grants CREATE SERVICE on the tools schema. No placeholder traffic.
# MAGIC **Safety**: Connection creation proof is required for reuse/grant. The grant is receipted only if absent before and visible after; already-held grants are kept unclaimed unless previously recorded. No immutable connection ID is checked. The schema grant is unconditional and has no separate receipt here.
# MAGIC **Cleanup**: `99_teardown` revokes receipted connection grants before dropping proven connections; pre-existing grants remain. Schema privileges follow the lab schema lifecycle.
# MAGIC A **second** dummy connection in the tools schema, with `USE CONNECTION` for clinicians (the lab's approved
# MAGIC builders) only. B-04b shows the allowed path: `CREATE SERVICE` on the schema plus `USE CONNECTION` on the
# MAGIC connection lets a builder register an MCP service. It never sends traffic (the probe doesn't list tools).
# MAGIC The connection is recorded only if this run created it; the grant only if it was absent before and present after.
# MAGIC If a connection with this name already exists without the lab's creation proof, it is neither reused nor
# MAGIC granted on, and B-04b records SKIP (connection name collision, not lab-owned).

# COMMAND ----------
def conn_privs(full):
    """{(principal, privilege)} granted directly on a connection."""
    r = w.api_client.do("GET", f"{UCAPI}/permissions/connection/{full}") or {}
    return {(a.get("principal"), p) for a in r.get("privilege_assignments", []) or [] for p in a.get("privileges", []) or []}

def builders_connection():
    full, owned = lab_connection(N["mcp_conn_builders"], "GenAI governance lab: dummy MCP connection for approved "
                                 "builders; never sends traffic. Safe to drop.")
    if not owned:
        # Never reuse or grant on a connection the lab can't prove it created: B-04b records SKIP.
        return f"skip: connection name collision, not lab-owned ({full})"
    return full

def builders_grant():
    full = status.get("mcp_connection_builders", "")
    if not full or full.startswith(("skip", "error")):
        return f"skip: builders connection not set up ({full or 'missing'})"
    key = f"{full}|{G_CLIN}|USE_CONNECTION"
    if (G_CLIN, "USE_CONNECTION") in conn_privs(full):
        return ("ok (added by an earlier run of this lab version, recorded)" if man.has("connection_grant", key)
                else "already held; not recorded (teardown keeps it)")
    w.api_client.do("PATCH", f"{UCAPI}/permissions/connection/{full}",
                    body={"changes": [{"principal": G_CLIN, "add": ["USE_CONNECTION"]}]})
    if (G_CLIN, "USE_CONNECTION") not in conn_privs(full):
        return "error: USE CONNECTION not visible after the grant"
    man.add("connection_grant", key, {"confirmed_absent_before": True})   # absent before, present after
    return "granted and confirmed"

step("mcp_connection_builders", builders_connection)
step("mcp_connection_builders_grant", builders_grant)
# B-01/B-02: clinicians are the lab's "approved builders"; nobody else may create services here.
step("create_service_grant", lambda: spark.sql(f"GRANT CREATE SERVICE ON SCHEMA {TOOLS} TO {qp(G_CLIN)}"))

# COMMAND ----------
# MAGIC %md ## Custom NRIC guardrail function (for manual step M-04)
# MAGIC
# MAGIC **Purpose**: Make a custom sensitive-data policy function available for manual attachment.
# MAGIC **Runs as / prerequisites**: Facilitator with Python UC function creation rights and supported function environment; policy use needs compatible network settings.
# MAGIC **Control**: M-04 manually attaches/tests the policy; this cell does not attach it.
# MAGIC **Outcomes**: `nric_guard_py` records `ok` or `error: ...`; operators use the documented manual alternative when Python policies cannot run.
# MAGIC **Creates / changes**: Replaces the policy function and records its UC ID. Python service policies don't run where the serverless network policy restricts internet access (see below). No model is invoked here.
# MAGIC **Safety**: Configured lab name and CREATE OR REPLACE, without prior ownership proof; the post-create ID is teardown evidence. The detector's pattern is defined in the function below.
# MAGIC **Cleanup**: Remove manual policy attachments before cleanup as needed; `99_teardown` drops the recorded function only while its live UC ID matches.
# MAGIC Built-in sensitive-data detection in service policies has no Singapore NRIC/FIN class. This Python policy
# MAGIC function adds one. Python service policies don't run where the serverless network policy restricts internet
# MAGIC access; there, use the LLM-as-a-judge custom guardrail described in M-04 instead.

# COMMAND ----------
if step("nric_guard_py", lambda: spark.sql(r"""CREATE OR REPLACE FUNCTION %s.%s(event VARIANT, config VARIANT)
RETURNS VARIANT LANGUAGE PYTHON ENVIRONMENT (environment_version = '6')
COMMENT 'GenAI governance lab: Python service policy that denies messages containing a Singapore NRIC/FIN'
AS $$
import json, re
e = event.toPython() if event is not None else {}
msg = (e.get("context") or {}).get("message") or ""
text = msg if isinstance(msg, str) else json.dumps(msg)
if re.search(r"\b[STFGM]\d{7}[A-Z]\b", text):
    out = {"decision": {"result": "DENY", "reason": "Singapore NRIC/FIN detected"}}
else:
    out = {"decision": {"result": "ALLOW"}}
return type(event).parseJson(json.dumps(out))
$$""" % (T, q(NRIC_GUARD)))):
    man.record_uc("function", f"{C}.{S}.{NRIC_GUARD}", w, replaced_now=True)

# COMMAND ----------
# MAGIC %md ## Vector Search index over the masked notes (V-01, V-02)
# MAGIC
# MAGIC **Purpose**: Prepare a masked-note retrieval fixture with independent index and endpoint permissions.
# MAGIC **Runs as / prerequisites**: Facilitator; configured Vector Search endpoint, embedding endpoint and successful prior `notes_masking_check`.
# MAGIC **Control**: V-01/V-02 probe SELECT on the index; outsiders receive endpoint CAN_USE so the index remains the access boundary.
# MAGIC **Outcomes**: Missing endpoint or failed masking yields `skip: ...`; creation/sync and readiness can record `error: ...`. `vs_index` becomes the index name unless its own step errored; readiness has a separate `vs_ready` status. V-01/V-02 SKIP when the index name is missing or starts with skip/error; otherwise they query it, even though readiness is recorded separately.
# MAGIC **Creates / changes**: Enables source CDF, creates or syncs a triggered delta-sync index, waits for readiness, grants SELECT and adds missing endpoint ACL entries. Embedding/index operations can incur compute cost.
# MAGIC **Safety**: Masking check precedes CDF/index work. Existing indexes are reused by name without creation-proof validation; legacy status may add an adopted manifest row. New receipts store endpoint/source, since indexes have no immutable ID. SELECT grants have no fresh ownership recheck; endpoint ACL receipts use the shared only-if-absent helper.
# MAGIC **Cleanup**: `99_teardown` deletes only a creation-proven index whose live endpoint/source still match, and removes proven endpoint ACL entries for unchanged group identities. Adopted indexes stay for manual review; source CDF is not reset here.
# MAGIC Built only if `15_masked_notes` confirmed the masked notes contain no PII.

# COMMAND ----------
IDX = f"{C}.{S}.{N['vs_index']}"
if VS and legacy.get("notes_masking_check") != "ok":
    status["vs_index"] = f"skip: masked notes failed the leak check ({legacy.get('notes_masking_check')})"
elif VS:
    step("cdf", lambda: spark.sql(f"ALTER TABLE {T}.clinical_notes_masked SET TBLPROPERTIES (delta.enableChangeDataFeed = true)"))
    def make_index():
        from databricks.sdk.service.vectorsearch import (DeltaSyncVectorIndexSpecRequest, EmbeddingSourceColumn,
                                                          PipelineType, VectorIndexType)
        try:
            w.vector_search_indexes.get_index(IDX)
            if legacy.get("vs_index") == IDX and not man.has("vs_index", IDX):
                # ownership evidence: the index is inside the lab's own (bundle-managed) schema
                man.add("vs_index", IDX, {"adopted_from": "lab_setup_status", "evidence": "in the lab schema"})
            try:
                w.vector_search_indexes.sync_index(IDX)
            except Exception as e:
                if "currently running" not in str(e).lower():
                    raise
                return "exists, sync already running"
            return "exists, sync triggered"
        except Exception as e:
            if "does not exist" not in str(e).lower() and "not found" not in str(e).lower():
                raise
        w.vector_search_indexes.create_index(
            name=IDX, endpoint_name=VS, primary_key="visit_id", index_type=VectorIndexType.DELTA_SYNC,
            delta_sync_index_spec=DeltaSyncVectorIndexSpecRequest(
                source_table=f"{C}.{S}.clinical_notes_masked", pipeline_type=PipelineType.TRIGGERED,
                embedding_source_columns=[EmbeddingSourceColumn(name="note", embedding_model_endpoint_name=EMB)],
                columns_to_sync=["visit_id", "facility", "note"]))
        # absent before (structured not-found above) and created by this run: the creation proof teardown requires,
        # with the endpoint and source table it is checked against (an index has no immutable ID)
        man.record_created("vs_index", IDX, {"endpoint": VS, "source_table": f"{C}.{S}.clinical_notes_masked"})
        return "created"
    step("vs_index", make_index)
    def wait_ready():
        for _ in range(60):
            st = w.vector_search_indexes.get_index(IDX).status
            if st and st.ready:
                return f"ready ({st.indexed_row_count} rows)"
            time.sleep(20)
        return "error: index not ready after 20 min"
    step("vs_ready", wait_ready)
    for g in (G_CLIN, G_PII):
        step(f"vs_select_{g}", lambda g=g: spark.sql(f"GRANT SELECT ON TABLE {T}.{q(N['vs_index'])} TO {qp(g)}"))
    def vs_endpoint_acl():
        ep_id = w.vector_search_endpoints.get_endpoint(VS).id
        wanted = [(g, "CAN_USE") for g in (G_CLIN, G_PII, G_OUT)]
        note = add_acl_entries("vector-search-endpoints", ep_id, wanted,
            lambda: w.permissions.get("vector-search-endpoints", ep_id),
            lambda add: w.permissions.update("vector-search-endpoints", ep_id, access_control_list=[
                AccessControlRequest(group_name=g, permission_level=PermissionLevel(lvl)) for g, lvl in add]))
        print("vector search endpoint ACL:", note)
        return ep_id
    step("vs_endpoint_id", vs_endpoint_acl)
    status["vs_index"] = IDX if not str(status.get("vs_index", "")).startswith("error") else status["vs_index"]
else:
    status["vs_index"] = "skip: vs_endpoint not set"

# COMMAND ----------
# MAGIC %md ## Serving / agent endpoint ACL (S-01)
# MAGIC
# MAGIC **Purpose**: Prepare query authority on an existing synthetic agent endpoint.
# MAGIC **Runs as / prerequisites**: Facilitator with endpoint ACL authority; optional `agent_endpoint` selected by the runner.
# MAGIC **Control**: S-01 tests clinicians' query access and other personas' denial.
# MAGIC **Outcomes**: `agent_endpoint_id` is the live ID, `skip: agent_endpoint not set`, a skip when the synthetic tag is gone, or `error: ...`. The configured name is recorded when supplied; S-01 SKIPs for a missing/skip/error endpoint ID and otherwise invokes the endpoint.
# MAGIC **Creates / changes**: Adds clinicians CAN_QUERY only when they have no direct entry; creates no endpoint. Subsequent probe inference may cost money.
# MAGIC **Safety**: Reads the live endpoint and requires `lab_synthetic=true` before ACL work. Shared helper receipts only absent-before/present-after entries with group IDs; existing entries are untouched. This is tag-based authorization, not manifest creation proof for the endpoint.
# MAGIC **Cleanup**: `99_teardown` removes owned ACL entries subject to group identity checks; it does not delete this supplied endpoint.

# COMMAND ----------
if AGENT:
    def agent_acl():
        from databricks.sdk.service.serving import ServingEndpointAccessControlRequest, ServingEndpointPermissionLevel
        ep = w.serving_endpoints.get(AGENT)
        # Re-checked on the live endpoint right before its ACL changes: the runner picks only endpoints tagged
        # lab_synthetic=true, and a tag removed since then means the endpoint is no longer the lab's to touch.
        if lab_synthetic_tag(ep) != "true":
            return "skip: the endpoint is no longer tagged lab_synthetic=true; its ACL was not changed"
        wanted = [(G_CLIN, "CAN_QUERY")]
        note = add_acl_entries("serving-endpoints", ep.id, wanted,
            lambda: w.serving_endpoints.get_permissions(ep.id),
            lambda add: w.serving_endpoints.update_permissions(ep.id, access_control_list=[
                ServingEndpointAccessControlRequest(group_name=g, permission_level=ServingEndpointPermissionLevel(lvl))
                for g, lvl in add]))
        print("agent endpoint ACL:", note)
        return ep.id
    step("agent_endpoint_id", agent_acl)
    status["agent_endpoint"] = AGENT
else:
    status["agent_endpoint_id"] = "skip: agent_endpoint not set"

# COMMAND ----------
# MAGIC %md ## MLflow experiment and trace (X-01)
# MAGIC
# MAGIC **Purpose**: Seed one identifiable synthetic trace for visibility checks.
# MAGIC **Runs as / prerequisites**: Facilitator with MLflow tracking and experiment ACL authority in their own workspace user folder.
# MAGIC **Control**: X-01 compares access to the stored trace ID across personas.
# MAGIC **Outcomes**: Records `trace_id` during creation and `experiment_id` on completion, or `error: ...` on failure. X-01 SKIPs for a missing/skip/error experiment ID; with a readable experiment it fails if the seeded trace is not returned, including when its ID is missing.
# MAGIC **Creates / changes**: Creates or reuses the named experiment, emits a synthetic trace and updates PII readers' CAN_READ directly.
# MAGIC **Safety**: Creation receipt requires absence by name before `set_experiment`; existing experiments can be reused without proof. Legacy status can produce an adopted row. This ACL update does not use only-if-absent receipts or a fresh ownership check.
# MAGIC **Cleanup**: `99_teardown` deletes only creation-proven experiments still at the recorded path/ID (MLflow soft delete); adopted or moved experiments remain for manual review.
# MAGIC One synthetic trace; its ID is stored so X-01 can check that the allowed persona gets exactly it back.

# COMMAND ----------
def make_experiment():
    import mlflow
    me = w.current_user.me().user_name
    path = f"/Users/{me}/{N['experiment']}"
    mlflow.set_tracking_uri("databricks")
    existed = mlflow.get_experiment_by_name(path)
    exp = mlflow.set_experiment(path)
    if existed is None:
        man.record_created("experiment", exp.experiment_id, {"path": path})   # absent before: created by this run
    elif legacy.get("experiment_id") == exp.experiment_id and not man.has("experiment", exp.experiment_id):
        # ownership evidence: the lab's fixed name in the deployer's own folder, recorded by an earlier lab run
        man.add("experiment", exp.experiment_id, {"path": path, "adopted_from": "lab_setup_status",
                                                  "evidence": "lab path in the deployer's folder"})
    with mlflow.start_span(name="lab_trace") as span:
        span.set_inputs({"question": "synthetic: visits per facility"}); span.set_outputs({"answer": "500"})
        tid = getattr(span, "trace_id", None) or getattr(span, "request_id", None)
    status["trace_id"] = str(tid or "")
    from databricks.sdk.service.ml import ExperimentAccessControlRequest, ExperimentPermissionLevel
    w.experiments.update_permissions(exp.experiment_id, access_control_list=[
        ExperimentAccessControlRequest(group_name=G_PII, permission_level=ExperimentPermissionLevel.CAN_READ)])
    return exp.experiment_id
step("experiment_id", make_experiment)

# COMMAND ----------
# MAGIC %md ## Classic ML model (B-13 … B-18)
# MAGIC
# MAGIC **Purpose**: Isolate model EXECUTE from input-table SELECT and record exact expected predictions.
# MAGIC **Runs as / prerequisites**: Facilitator with table/model creation and grants, MLflow registry access and installed training dependencies; optional serving requires endpoint creation rights.
# MAGIC **Control**: B-14 and B-15 use the champion version and the stored model_source and model_expected (B-15 also reads the feature table). B-18 uses the optional endpoint. B-13, B-16 and B-17 don't depend on these fixtures.
# MAGIC **Outcomes**: Feature setup returns `ok`; model/endpoint success returns their names. Ownership ambiguity returns `skip: manual review: ...`; failures record `error: ...`. Feature failure/skip prevents model setup, and absent model/off toggle skips endpoint setup. Only B-14, B-15 and B-18 skip for unavailable fixtures or manual review; setup is not a test verdict.
# MAGIC **Creates / changes**: Synthetic feature table and SELECT grants; small local tree training, UC model version/alias and clinicians EXECUTE. Optional Small scale-to-zero serving endpoint grants clinicians CAN_QUERY and takes ~10+ min (setup waits up to 45 min), with serving cost.
# MAGIC **Safety**: `reuse_decision` requires manifest creation proof plus matching immutable ID, or verified absence for plain creation. Recheck table ID immediately before each grant; recheck model ID before registration, alias and grant. Resuming an unaliased model requires all versions traceable to the lab experiment. Endpoint reuse and a fresh read immediately before ACL update must match the recorded endpoint ID. No foreign collision is adopted.
# MAGIC **Cleanup**: `99_teardown` checks recorded live IDs before deleting the optional endpoint, model versions/model and feature table; replaced/unproven resources remain for manual review.
# MAGIC What still works for ML models when nobody holds `CREATE MODEL` or `CREATE SERVICE` on the lab schema? The
# MAGIC facilitator trains a tiny scikit-learn tree on a synthetic feature table and registers it as the UC model
# MAGIC `<schema>.<prefix>_risk_model` (version 1, alias `champion`). **EXECUTE on the model: clinicians only.** Every
# MAGIC persona gets SELECT on the feature table, so a scoring denial can only come from the model. The expected
# MAGIC predictions are read back from the registered version and stored in `lab_setup_status` (`model_expected`).
# MAGIC The feature table, the model and the endpoint are each created only if absent (a plain create), recorded with
# MAGIC their immutable ID at creation, and reused, granted on or changed only while the live ID is the recorded one
# MAGIC (`checks.reuse_decision`). Anything else (foreign, adopted, replaced) is left alone for manual review and the
# MAGIC only B-14, B-15 and B-18 SKIP with the reason; teardown deletes them only while their ID matches.
# MAGIC
# MAGIC Optional (`model_serving_test=true`, default off: ~10+ min and serving cost): the serving endpoint
# MAGIC `<prefix>-risk-model` (scale to zero) for that version, CAN QUERY for clinicians only (B-18).

# COMMAND ----------
MODEL = f"{C}.{S}.{N['model']}"
FEATURES = f"{T}.model_features"

def manifest_row(kind, obj):
    """The object's manifest row detail (None: no row)."""
    return next((r["detail"] for r in man.items(kind) if r["object_id"] == obj), None)

def live_or_none(get):
    """The live immutable ID from get(); None only for a structured not-found."""
    try:
        return get()
    except Exception as e:  # noqa: BLE001
        if is_not_found(e):
            return None
        raise

FEATURES_FULL = f"{C}.{S}.model_features"
def model_features():
    # Created only if absent (plain CREATE: fails if the name appears meanwhile), reused only while its live table ID is
    # the one recorded at creation; anything else is left alone (no grants); only B-14, B-15 and B-18 skip for this fixture.
    act, why = reuse_decision(manifest_row("table", FEATURES_FULL), uc_object_id(w, "table", FEATURES_FULL))
    if act == "manual":
        return f"skip: manual review: {FEATURES_FULL} {why}; not changed or granted"
    if act == "create":
        # 24 synthetic rows (no patient data); DOUBLE features, so the model signature has typed columns
        spark.sql(f"""CREATE TABLE {FEATURES} AS
            SELECT id, x1, x2, CAST(x1 > x2 AS INT) AS label
            FROM (SELECT id, CAST(round(((id * 7) % 13) / 13.0, 4) AS DOUBLE) AS x1,
                         CAST(round(((id * 5) % 11) / 11.0, 4) AS DOUBLE) AS x2 FROM range(1, 25) AS r(id))""")
        man.record_created("table", FEATURES_FULL, {"uc_id": uc_object_id(w, "table", FEATURES_FULL)})
    for g in (G_CLIN, G_PII, G_OUT):
        # immediately before EACH grant: the live table ID must still be the recorded one (a table replaced after an
        # earlier grant gets nothing more); the step stops for manual review
        act, why = reuse_decision(manifest_row("table", FEATURES_FULL), uc_object_id(w, "table", FEATURES_FULL))
        if act != "reuse":
            return f"skip: manual review: {FEATURES_FULL} {why}; granting stopped before {g}"
        spark.sql(f"GRANT SELECT ON TABLE {FEATURES} TO {qp(g)}")
    return "ok"

def model_id():
    return (w.api_client.do("GET", f"{UCAPI}/models/{MODEL}") or {}).get("id") or None

def lab_versions_only(client, versions):
    """True if every version of the model was logged from the lab's own experiment (an interrupted setup's), so setup
    may resume initialising the model; False if any version came from elsewhere or can't be traced."""
    import mlflow
    exp = mlflow.get_experiment_by_name(f"/Users/{w.current_user.me().user_name}/{N['experiment']}")
    if exp is None:
        return not versions
    for v in versions:
        try:
            if not v.run_id or client.get_run(v.run_id).info.experiment_id != exp.experiment_id:
                return False
        except Exception:  # noqa: BLE001 - an untraceable version isn't the lab's
            return False
    return True

def init_model(client, live):
    """Train the tree and register it as a new version of the lab's model, then alias it champion; `live` is the model
    ID verified against the manifest just before. None (nothing aliased) if the live ID isn't `live` right before
    registering or right before the alias."""
    import mlflow
    from mlflow.models import infer_signature
    from sklearn.tree import DecisionTreeClassifier
    pdf = spark.table(FEATURES).orderBy("id").toPandas()
    X, y = pdf[["x1", "x2"]], pdf["label"]
    clf = DecisionTreeClassifier(max_depth=3, random_state=0).fit(X, y)
    mlflow.set_experiment(f"/Users/{w.current_user.me().user_name}/{N['experiment']}")
    if live_or_none(model_id) != live:                   # right before a version is added
        return None
    with mlflow.start_run(run_name=N["model"]):
        info = mlflow.sklearn.log_model(clf, name="model", signature=infer_signature(X, clf.predict(X)),
                                        registered_model_name=MODEL)
    if live_or_none(model_id) != live:                   # right before the alias
        return None
    client.set_registered_model_alias(MODEL, "champion", info.registered_model_version)
    return info.registered_model_version

def lab_model():
    import mlflow
    from mlflow import MlflowClient
    mlflow.set_tracking_uri("databricks"); mlflow.set_registry_uri("databricks-uc")
    client = MlflowClient()
    act, why = reuse_decision(manifest_row("registered_model", MODEL), live_or_none(model_id))
    if act == "manual":
        return f"skip: manual review: {MODEL} {why}; not changed or granted"
    if act == "reuse":
        try:
            version = client.get_model_version_by_alias(MODEL, "champion").version   # created by an earlier run
        except Exception as e:  # noqa: BLE001
            if not is_not_found(e) and "alias" not in str(e).lower():
                raise
            # an earlier setup stopped between recording the empty model and setting the alias: resume, but only on
            # the lab's own model (same ID) holding no versions or only versions from the lab's experiment
            if not lab_versions_only(client, list(w.model_versions.list(MODEL))):
                return f"skip: manual review: {MODEL} has no champion alias and versions the lab didn't log; not changed"
            # right before anything is added: the live ID must still be the recorded one; that verified ID is carried
            # through registration and aliasing
            act, why = reuse_decision(manifest_row("registered_model", MODEL), live_or_none(model_id))
            if act != "reuse":
                return f"skip: manual review: {MODEL} {why}; nothing added or granted"
            version = init_model(client, manifest_detail(manifest_row("registered_model", MODEL))["uc_id"])
            if version is None:
                return f"skip: manual review: {MODEL} changed while it was initialised; not aliased or granted"
    else:
        # the empty model first (fails if the name appears meanwhile), recorded with its ID; then version 1 into it
        w.api_client.do("POST", f"{UCAPI}/models", body={"catalog_name": C, "schema_name": S, "name": N["model"],
                        "comment": "GenAI governance lab: synthetic classic model (B-13 … B-18). Safe to drop."})
        live = model_id()
        if not live:
            raise RuntimeError(f"{MODEL} has no Unity Catalog ID right after it was created")
        man.record_created("registered_model", MODEL, {"uc_id": str(live)})      # 404 before, created by this run
        version = init_model(client, str(live))
        if version is None:
            return f"skip: manual review: {MODEL} changed while it was initialised; not aliased or granted"
    status["model_version"] = str(version)
    status["model_source"] = client.get_model_version(MODEL, str(version)).source
    # what the registry serves: the exact predictions of the registered version on every seeded row
    pdf = spark.table(FEATURES).orderBy("id").toPandas()
    pred = plain_values(mlflow.pyfunc.load_model(f"models:/{MODEL}@champion").predict(pdf[["x1", "x2"]]))
    if len({json.dumps(p) for p in pred}) < 2:
        raise RuntimeError("the registered model predicts one class only: exact predictions would prove little")
    status["model_expected"] = json.dumps({"ids": plain_values(pdf["id"]), "predictions": pred})
    # Immediately before the grant, on both paths: the live model ID must still be the recorded one (a model replaced
    # during the registry reads and loading above gets nothing). A registered model is a UC function securable
    # (GRANT ... ON MODEL doesn't parse on every SQL version).
    act, why = reuse_decision(manifest_row("registered_model", MODEL), live_or_none(model_id))
    if act != "reuse":
        status.pop("model_expected", None)
        return f"skip: manual review: {MODEL} {why}; not granted"
    spark.sql(f"GRANT EXECUTE ON FUNCTION {T}.{q(N['model'])} TO {qp(G_CLIN)}")
    grants = w.api_client.do("GET", f"{UCAPI}/permissions/function/{MODEL}") or {}
    held = {(a.get("principal"), p) for a in grants.get("privilege_assignments", []) or [] for p in a.get("privileges", []) or []}
    if (G_CLIN, "EXECUTE") not in held:
        raise RuntimeError(f"EXECUTE for {G_CLIN} not visible on {MODEL} after the grant")
    if any(g in (G_PII, G_OUT) for g, _ in held):
        raise RuntimeError(f"PII readers or outsiders hold privileges on {MODEL}; B-15 would be wrong (not changed)")
    return MODEL

if step("model_features", model_features) and status["model_features"] == "ok":
    step("model", lab_model)
else:
    status["model"] = f"skip: feature table not set up ({status['model_features']})"

MODEL_EP = N["model_endpoint"]
def model_endpoint():
    from datetime import timedelta
    from databricks.sdk.service.serving import (EndpointCoreConfigInput, ServedEntityInput,
                                                ServingEndpointAccessControlRequest, ServingEndpointPermissionLevel)
    act, why = reuse_decision(manifest_row("serving_endpoint", MODEL_EP),
                              live_or_none(lambda: w.serving_endpoints.get(MODEL_EP).id), "endpoint_id")
    if act == "manual":
        return f"skip: manual review: serving endpoint {MODEL_EP} {why}; not changed or granted"
    if act == "create":                     # absent (structured 404): create fails if the name appears meanwhile
        w.serving_endpoints.create(name=MODEL_EP, config=EndpointCoreConfigInput(name=MODEL_EP, served_entities=[ServedEntityInput(
            entity_name=MODEL, entity_version=status["model_version"], workload_size="Small",
            scale_to_zero_enabled=True)]))
        man.record_created("serving_endpoint", MODEL_EP, {"endpoint_id": w.serving_endpoints.get(MODEL_EP).id,
                                                          "model": MODEL})
    ep = w.serving_endpoints.wait_get_serving_endpoint_not_updating(MODEL_EP, timeout=timedelta(minutes=45))
    act, why = reuse_decision(manifest_row("serving_endpoint", MODEL_EP), ep.id, "endpoint_id")
    if act != "reuse":                      # re-checked right before the ACL changes
        return f"skip: manual review: serving endpoint {MODEL_EP} {why}; not granted"
    if not str(getattr(ep.state, "ready", "")).endswith("READY") or str(ep.state.ready).endswith("NOT_READY"):
        return f"error: endpoint {MODEL_EP} not ready ({ep.state})"
    # immediately before the ACL change: a fresh read of the live endpoint ID must still be the recorded one
    live = live_or_none(lambda: w.serving_endpoints.get(MODEL_EP).id)
    act, why = reuse_decision(manifest_row("serving_endpoint", MODEL_EP), live, "endpoint_id")
    if act != "reuse":
        return f"skip: manual review: serving endpoint {MODEL_EP} {why}; not granted"
    # the lab's own endpoint (that verified ID): its ACL goes with it
    w.serving_endpoints.update_permissions(live, access_control_list=[ServingEndpointAccessControlRequest(
        group_name=G_CLIN, permission_level=ServingEndpointPermissionLevel.CAN_QUERY)])
    return MODEL_EP

if dbutils.widgets.get("model_serving_test").strip().lower() != "true":
    status["model_endpoint"] = "skip: off (bundle variable model_serving_test=false; ~10+ min and serving cost)"
elif status.get("model") != MODEL:
    status["model_endpoint"] = f"skip: lab model not set up ({status.get('model')})"
else:
    step("model_endpoint", model_endpoint)

# COMMAND ----------
# MAGIC %md ## Unity Gateway model service: identity bindings (G-01, G-03)
# MAGIC
# MAGIC **Purpose**: Bind runtime persona identities to the bundle-managed chat service after group creation.
# MAGIC **Runs as / prerequisites**: Facilitator with service grant/config authority, deployed bundle service and runner-supplied `sealed_chat_service` from sealed inventory.
# MAGIC **Control**: G-01 through G-03 rely on `chat_grants` and `chat_rate_limit`; unsuccessful/missing setup status makes those probes SKIP with the reason (unless the probe is given `gateway_endpoint`).
# MAGIC **Outcomes**: `ok (...)` describes grants added/already held or a rate limit added/already set. Unproven or unreadable ownership returns `skip: manual review: ...`; verification/API failures outside the ownership check yield `error: ...`. These are setup readiness records, not PASS/FAIL.
# MAGIC **Creates / changes**: Adds missing EXECUTE for the intended groups and a missing clinicians rate limit via metadata APIs. Does not create the service or invoke a model; later inference may cost money. The fallback config update preserves the just-read config fields.
# MAGIC **Safety**: `chat_unproven` reads live metadata even if no change is needed, normalizes UC case/quoting, requires consistent API name/full_name, and matches both sealed `model_services.lab_chat` ID and configured full name. It repeats immediately before each grant/update attempt. Existing grants/limits remain; outsider EXECUTE is reported as error, not revoked. These bundle-owned changes have no separate only-if-absent teardown receipts.
# MAGIC **Cleanup**: Bundle-managed service removal follows the sealed bundle lifecycle; `99_teardown` does not independently undo these identity bindings using manifest receipts.
# MAGIC EXECUTE for clinicians and PII readers and the clinicians' 2-per-minute rate limit. The bundle deploys the
# MAGIC service without identities (the personas don't exist at deploy time), so this step adds what is missing (and
# MAGIC verifies it). Outsiders never get EXECUTE. Nothing else in the service changes:
# MAGIC the update sends only the rate limits (or, if the API needs the whole config, the config read just before).
# MAGIC Each change only after proving the service is the lab's own: the live service ID must be the
# MAGIC `model_services.lab_chat` ID of this deployment's sealed bundle inventory (passed by the runner) and its name
# MAGIC `<catalog>.<schema>.<prefix>_chat`. Otherwise nothing is changed and G-01 … G-03 SKIP with the reason (unless the probe is given `gateway_endpoint`).

# COMMAND ----------
CHAT = f"{C}.{S}.{N['chat']}"
dbutils.widgets.text("sealed_chat_service", "")
SEALED_CHAT = dbutils.widgets.get("sealed_chat_service").strip()

def chat_unproven():
    """'' when the live model service CHAT is provably the lab's own (read now): its ID equals the sealed
    inventory's model_services.lab_chat ID and its full name is CHAT (UC names: case-insensitive). Else why not.
    The API returns name = "model-services/<catalog>.<schema>.<service>" (no full_name); a full_name, if present,
    must agree with it."""
    uc = lambda n: str(n or "").replace("`", "").strip().lower()
    if not SEALED_CHAT:
        return "has no sealed model_services.lab_chat ID for this deployment (run it with ./lab run)"
    try:
        svc = w.api_client.do("GET", f"{UCAPI}/model-services/{CHAT}") or {}
    except Exception as e:
        return f"couldn't be read ({first_line(e, 150)})"
    raw = str(svc.get("name") or "")
    named = raw[len("model-services/"):] if raw.startswith("model-services/") else ""
    full = str(svc.get("full_name") or "") or named
    if not full or (named and uc(named) != uc(full)):
        return f"has no consistent name (name {raw or '(none)'}, full_name {svc.get('full_name') or '(none)'})"
    if uc(full) != uc(SEALED_CHAT):
        return f"has the live ID {full}, not the sealed {SEALED_CHAT}"
    if uc(full) != uc(CHAT):
        return f"has the full name {full}, not {CHAT}"
    return ""

def chat_grants():
    path = f"{UCAPI}/permissions/model_service/{CHAT}"
    def privs():
        r = w.api_client.do("GET", path) or {}
        return {(a.get("principal"), p) for a in r.get("privilege_assignments", []) or [] for p in a.get("privileges", []) or []}
    if why := chat_unproven():              # first, even with nothing to grant: G-01 … G-03 then SKIP
        return f"skip: manual review: model service {CHAT} {why}; EXECUTE not checked or granted"
    # why: preserve existing authority; only missing intended grants belong in this patch.
    held = privs()
    add = [g for g in (G_CLIN, G_PII) if (g, "EXECUTE") not in held]
    if add:
        if again := chat_unproven():        # again, immediately before the grant: read live
            return f"skip: manual review: model service {CHAT} {again}; EXECUTE not granted"
        w.api_client.do("PATCH", path, body={"changes": [{"principal": g, "add": ["EXECUTE"]} for g in add]})
    after = privs()
    if any((g, "EXECUTE") not in after for g in (G_CLIN, G_PII)):
        return "error: EXECUTE not visible after the grant"
    if (G_OUT, "EXECUTE") in after:
        return "error: outsiders hold EXECUTE on the model service (G-01 would fail); not changed by the lab"
    return f"ok (added {len(add)}, {2 - len(add)} already held)"

def chat_rate_limit():
    if why := chat_unproven():              # first, even with nothing to change: G-01 … G-03 then SKIP
        return f"skip: manual review: model service {CHAT} {why}; rate limit not checked or changed"
    svc = w.api_client.do("GET", f"{UCAPI}/model-services/{CHAT}")
    cfg = svc.get("config") or {}
    limits = cfg.get("rate_limits") or []
    def has_limit(ls):
        return any(l.get("key") == "RATE_LIMIT_KEY_USER_GROUP" and l.get("principal") == G_CLIN for l in ls or [])
    # why: a configured group limit is left intact rather than resetting operator policy.
    if has_limit(limits):
        return "ok (already set)"
    want = limits + [{"key": "RATE_LIMIT_KEY_USER_GROUP", "principal": G_CLIN, "requests": 2,
                      "renewal_period": "RATE_LIMIT_RENEWAL_PERIOD_MINUTE"}]
    errors = []
    for mask, body in (("config.rate_limits", {"config": {"rate_limits": want}}),
                       ("config", {"config": {**cfg, "rate_limits": want}})):
        if again := chat_unproven():        # again, immediately before the update: read live
            return f"skip: manual review: model service {CHAT} {again}; rate limit not changed"
        try:
            w.api_client.do("PATCH", f"{UCAPI}/model-services/{CHAT}", query={"update_mask": mask}, body=body)
        except Exception as e:
            errors.append(f"{mask}: {first_line(e, 150)}"); continue
        after = (w.api_client.do("GET", f"{UCAPI}/model-services/{CHAT}").get("config") or {})
        if has_limit(after.get("rate_limits")) and len(after.get("service_policies") or []) == len(cfg.get("service_policies") or []):
            return f"ok (added, update_mask={mask})"
        errors.append(f"{mask}: not visible after the update")
    return "error: " + "; ".join(errors)

step("chat_grants", chat_grants)
step("chat_rate_limit", chat_rate_limit)

# COMMAND ----------
# MAGIC %md ## A-09 · Disposable MCP attachment fixture (signed-in tool use is checked separately)
# MAGIC
# MAGIC **Purpose**: Prepare a disposable MCP service and Genie Agent with a stable facilitator baseline.
# MAGIC **Runs as / prerequisites**: Facilitator with connection/service/agent creation, ACL and table access; warehouse widget and prior lab data. Helper safety contracts live in `genie_attach`.
# MAGIC **Control**: A-09 attachment authorization; signed-in tool execution is a separate check.
# MAGIC **Outcomes**: `attach_fixture` stores JSON identifiers, holders and baseline on success or `error: ...`; registration/discovery/preview failures become dependent persona SKIPs.
# MAGIC **Creates / changes**: Unique connection, MCP service and Genie Agent, persona ACL entries and clinicians EXECUTE. Includes masked notes only after the leak check; uses workspace/service APIs to prepare the fixture.
# MAGIC **Safety**: Random names avoid overwriting previous fixtures. Intent records precede creation; connection and agent require creation proof. Service/grant helpers enforce their own receipt checks. Shared ACL helper records only new confirmed entries. Reads baseline twice through the outsider-visible projection to detect changes while capturing it.
# MAGIC **Cleanup**: `99_teardown` trashes the agent by its creation-proven ID; the MCP service needs creation proof and a live source connection matching the receipt, then verified deletion before its connection may be dropped. Intents alone never authorize deletion; unresolved intents preserve evidence for review/retry. Connection grants/connections and ACL receipts use their respective guarded cleanup paths.

# COMMAND ----------
from genie_attach import (create_service, create_agent, execute_holders, grant_execute, snapshot, outsider_get,
                          resolve_failed_intent, table_baseline)

def attach_fixture():
    # New names each setup: never overwrite a prior run's fixture, even after interrupted cleanup.
    import uuid
    suffix = uuid.uuid4().hex[:8]
    man.add("attach_intent", f"{C}.{S}_tools.attach_{suffix}_conn", {"operation": "create connection"})
    try:
        connection, owned = lab_connection(f"attach_{suffix}_conn", "Governance lab disposable A-09 connection")
    except Exception:
        resolve_failed_intent(w, man, f"{C}.{S}_tools.attach_{suffix}_conn", {"operation": "create connection"})
        raise
    if not owned:
        raise ValueError("attach connection lacks creation proof")
    service = f"{C}.{S}_tools.attach_{suffix}_mcp"
    create_service(w, man, service, connection)
    sources = ([{"identifier": f"{C}.{S}.clinical_notes_masked"}]
               if legacy.get("notes_masking_check") == "ok" else []) + [{"identifier": f"{C}.{S}.patient_visits"}]
    serialized = json.dumps({"version": 2, "data_sources": {"tables": sources}})
    sid = create_agent(w, man, serialized, dbutils.widgets.get("warehouse_id"))
    if not man.proven("attach_agent", sid):
        raise ValueError("attach agent lacks creation proof")
    add_acl_entries("genie", sid, [(G_CLIN, "CAN_EDIT"), (G_PII, "CAN_EDIT"), (G_OUT, "CAN_RUN")],
                    lambda: w.permissions.get("genie", sid),
                    lambda entries: w.permissions.update("genie", sid, access_control_list=[
                        AccessControlRequest(group_name=g, permission_level=PermissionLevel(lvl)) for g, lvl in entries]))
    grant_execute(w, man, service, G_CLIN)
    service_id, holders = execute_holders(w.api_client.do, service)  # pii_reader can't read its own grants
    plain = outsider_get(w, sid)  # the outsider's unchanged-state fields must be readable (update_time)
    baseline, baseline_etag = snapshot(w.api_client.do, sid)  # builder etag: a content hash of the definition
    if outsider_get(w, sid) != plain:
        raise ValueError("agent changed while recording facilitator baseline")
    return json.dumps({"space_id": sid, "service": service, "service_id": service_id, "execute_holders": holders,
                       "pii_groups": [G_PII, G_ALL],
                       "baseline_serialized_space": json.dumps(table_baseline(baseline)), "baseline_etag": baseline_etag})

step("attach_fixture", attach_fixture)  # registration/discovery/preview failures become persona SKIPs

# COMMAND ----------
# MAGIC %md
# MAGIC ## Setup-status persistence — shared probe readiness
# MAGIC **Purpose**: Publish this run's setup results while preserving keys owned by earlier setup notebooks.
# MAGIC **Runs as / prerequisites**: Facilitator with access to the existing status table and sealed table inventory.
# MAGIC **Control**: Dependent persona notebooks read these readiness keys before running their own assertions.
# MAGIC **Outcomes**: Merges current strings (`ok`, object IDs/names, `skip: ...`, `skip: manual review: ...`, `error: ...` and section-specific detail) over prior rows. Each consumer decides whether its fixture is usable; this table is not PASS/FAIL. Write/display failures propagate outside `step`.
# MAGIC **Creates / changes**: Rows are overwritten in place with the merged set (compatible columns may be added); the table ID is unchanged. Displays `lab_setup_status` afterward.
# MAGIC **Safety**: `refresh_rows` uses the sealed inventory and workspace client to retain/check the same table ID. Only keys produced in `status` replace their prior values.
# MAGIC **Cleanup**: `99_teardown` removes status/results tables through its protected-table ID checks, after resource cleanup; unresolved cleanup keeps evidence for retry.

# COMMAND ----------
merged = {r.key: r.value for r in spark.table(f"{T}.lab_setup_status").collect()}
# why: earlier notebooks own other readiness keys that this setup must preserve.
merged.update({k: str(v) for k, v in status.items()})
refresh_rows(spark, f"{T}.lab_setup_status", SETUP_STATUS_COLS, list(merged.items()), SEALED, w)   # same table ID
display(spark.table(f"{T}.lab_setup_status"))
