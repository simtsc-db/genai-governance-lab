# Databricks notebook source
# MAGIC %md
# MAGIC # 99 · Teardown
# MAGIC Deletes **only what the lab recorded in `lab_manifest`**: the Genie Agent, vector index, experiment,
# MAGIC connections it proved it created, functions, policies, tables, a governed tag the lab created, the `USE CATALOG` and
# MAGIC `USE CONNECTION` grants it added, and the ACL entries it added to existing endpoints (only those entries; the
# MAGIC rest of each ACL is kept as it is now), the lab's registered model (with its versions) and its optional serving
# MAGIC endpoint. Probe objects from B-01 … B-05, B-04b, B-13 and B-17 are deleted by their recorded, pattern-checked names.
# MAGIC
# MAGIC * `dry_run=true` (default; `uninstall-plan`) lists what would be deleted and changes nothing.
# MAGIC * If any deletion fails the task **fails**, so uninstall stops before it removes anything else.
# MAGIC
# MAGIC Started only by the runner's uninstall (`./lab uninstall` or the RUN notebook), which then removes the persona
# MAGIC identities it holds creation receipts for, the dashboard, the jobs, the model service and the schemas.

# COMMAND ----------
# MAGIC %md
# MAGIC ## Bootstrap
# MAGIC **Purpose**: Load pinned dependencies, restart Python, locate the sibling library, and read widget values (names validated; dry_run is true unless exactly false).
# MAGIC
# MAGIC **Runs as**: The uninstall task identity; the SDK uses its workspace credentials and SQL uses its Spark session.
# MAGIC
# MAGIC **What it removes**: Nothing; initializes the client, dry-run flag (true unless explicitly false), manifest groups and sealed IDs.
# MAGIC
# MAGIC **Ownership proof required**: None for initialization; widgets and resource names are configuration, never ownership proof.
# MAGIC
# MAGIC **If proof is missing or the object changed**: No object is deleted here. Later guards keep unproven objects for review; a missing library stops execution.
# MAGIC
# MAGIC **Order**: Dependencies and restart precede imports. The following shared code cell also defines helpers and checks prerequisites.
# MAGIC

# COMMAND ----------
# MAGIC %md Pinned dependencies (one place for every notebook: `src/constraints.txt`).

# COMMAND ----------
# MAGIC %pip install -q -c ../constraints.txt databricks-sdk pyyaml

# COMMAND ----------
dbutils.library.restartPython()

# COMMAND ----------
# MAGIC %md
# MAGIC ## Dry-run and step helpers
# MAGIC **Purpose**: Build a deletion plan and classify attempted operations as successful, already gone, or failed.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity through its workspace client and Spark session.
# MAGIC
# MAGIC **What it removes**: Only operations passed to step after the caller checks proof; dry-run records the plan without calling them.
# MAGIC
# MAGIC **Ownership proof required**: The caller supplies the manifest row and its section-specific proof; step itself does not establish ownership.
# MAGIC
# MAGIC **If proof is missing or the object changed**: Callers skip unproven objects for manual review. Only structured not-found counts as gone; other errors enter failures, preserving evidence at later gates.
# MAGIC
# MAGIC **Order**: Defined before resource cleanup. Failures accumulate across resource steps; the table phase then stops before deleting evidence.
# MAGIC

# COMMAND ----------
# MAGIC %md
# MAGIC ## Protected-table prerequisites
# MAGIC **Purpose**: Read lab_manifest and check every recorded protected result table before any deletion.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity, using Spark for manifest reads and the SDK for live table IDs.
# MAGIC
# MAGIC **What it removes**: Nothing at this preflight; the protected-table helper receives a no-op drop callback.
# MAGIC
# MAGIC **Ownership proof required**: A table manifest row selects each protected name; its live immutable table ID must match the generation's sealed ID, not merely its name or manifest detail.
# MAGIC
# MAGIC **If proof is missing or the object changed**: All protected drops are withheld if any needs manual review. In a real run, preflight raises before cleanup and keeps evidence and manifest for recovery; dry-run reports it.
# MAGIC
# MAGIC **Order**: Preflight comes before workspace deletions; the same all-table decision is repeated immediately before protected drops to catch replacements.
# MAGIC

# COMMAND ----------
import os, sys, json, re, time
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
from checks import (group_identity_verdict, groups_named)
from checks import uc_drop_decision, uc_object_id
from checks import (PERSONAS, name, q, qp, principal, first_line, paginate, has_proof, genie_space_owned, lab_names,
                    is_not_found, attempt, sealed_table_ids, drop_sealed_tables)
from databricks.sdk import WorkspaceClient

for k, d in [("catalog", "main"), ("schema", "genie_governance_lab"), ("delete_governed_tag", "true"), ("dry_run", "true"),
             ("lab_groups", ""), ("resource_prefix", "lab")]:
    dbutils.widgets.text(k, d)
N = lab_names(dbutils.widgets.get("resource_prefix"))
PROBE_EP = N["probe_endpoint"]
C, S = name(dbutils.widgets.get("catalog")), name(dbutils.widgets.get("schema"))
DRY = dbutils.widgets.get("dry_run").lower() != "false"
T, TOOLS = f"{q(C)}.{q(S)}", f"{C}.{S}_tools"
LAB_GROUPS = [principal(g.strip()) for g in dbutils.widgets.get("lab_groups").split(",") if g.strip()]
SEALED = sealed_table_ids(dbutils)
manual = []   # things the lab can't prove it owns: listed for manual removal, never deleted
UC = "/api/2.1/unity-catalog"
w = WorkspaceClient()
api = w.api_client.do
plan, failures, done = [], [], []

# "Already gone" only from a STRUCTURED not-found (checks.is_not_found: SDK NotFound / ResourceDoesNotExist, a
# not-found error_code, an HTTP 404 status, a not-found Spark error class), never from message text: the same rule as
# the runner. Anything else is a failure, which keeps the manifest and the results tables (see "Tables last").
def step(what, fn):
    plan.append(what)
    if DRY:
        print("would:", what); return
    outcome, e = attempt(fn)
    if outcome == "ok":
        done.append(what); print("ok    ", what)
    elif outcome == "gone":
        done.append(what + " (already gone)"); print("gone  ", what)
    else:
        failures.append({"step": what, "error": first_line(e, 300)}); print("FAILED", what, "-", first_line(e, 200))

MAN = f"{T}.lab_manifest"
items = [r.asDict() for r in spark.table(MAN).collect()] if spark.catalog.tableExists(f"{C}.{S}.lab_manifest") else []
by = {}
for it in items:
    by.setdefault(it["kind"], []).append(it)
print(f"manifest: {len(items)} item(s):", {k: len(v) for k, v in by.items()})

RESULT_TABLES = ("test_results", "suite_runs", "test_catalogue", "lab_setup_status", "test_results_detail")
protected_t = [it["object_id"] for it in by.get("table", [])
               if it["object_id"].split(".")[-1] in RESULT_TABLES]

def protected_table_decisions(drop=lambda table: None):
    return drop_sealed_tables(protected_t, SEALED, w, drop)

def protected_manual(decisions):
    return [f"{table}: {why}" for table, action, why in decisions if action == "manual"]

# Fail before deleting anything when the generation cannot prove every live protected result table. The exact-ID
# decision is repeated immediately before the table drops to catch replacements during a long teardown.
initial_protected = protected_table_decisions()
initial_manual = protected_manual(initial_protected)
manual.extend(x for x in initial_manual if x not in manual)
if not DRY and initial_manual:
    print(json.dumps({"dry_run": DRY, "planned": len(plan), "done": len(done), "failures": failures,
                      "manual_review": manual}, indent=1))
    raise RuntimeError("teardown: protected results tables lack exact sealed-ID proof; nothing deleted. "
                       f"Review manually and rerun: {initial_manual}")

# COMMAND ----------
# MAGIC %md ## Workspace objects
# MAGIC
# MAGIC ### Workspace objects including the Genie space
# MAGIC **Purpose**: Remove recorded workspace consumers before their backing schema objects.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity via the workspace SDK.
# MAGIC
# MAGIC **What it removes**: The shared Genie space (trash), vector index, optional serving endpoint and experiment.
# MAGIC
# MAGIC **Ownership proof required**: Manifest creation marker confirmed_absent_before=true, without unproven=true, plus: Genie live lab title/description pair or recorded creation title; index recorded endpoint and source table; serving endpoint recorded immutable endpoint_id; experiment recorded immutable ID still at its recorded path.
# MAGIC
# MAGIC **If proof is missing or the object changed**: Objects failing these guards are kept and listed for manual review. Genie read errors enter failures; other ownership-read errors become manual entries. Manual entries alone do not universally preserve the manifest.
# MAGIC
# MAGIC **Order**: The serving endpoint precedes its registered model; the vector index precedes source tables. Schema and table cleanup follow.
# MAGIC

# COMMAND ----------
# Genie spaces: trashed only with independent creation provenance (manifest row with creation proof, not marked
# unproven) AND a live title/description that is a lab pair or the exact title recorded at creation. Anything else,
# including IDs adopted from lab_setup_status by earlier versions, is listed for manual review.
for it in by.get("genie_space", []):
    sid = it["object_id"]
    try:
        unproven = json.loads(it.get("detail") or "{}").get("unproven") is True
    except (TypeError, ValueError, AttributeError):
        unproven = True
    if unproven:
        manual.append(f"Genie space {sid} (marked unproven: not an exact lab title/description pair; not trashed)")
        continue
    try:
        sp = w.genie.get_space(sid)
    except Exception as e:
        if is_not_found(e):
            print("gone   Genie space", sid); continue
        # unresolved (not proven gone): the manifest and results tables are kept so a rerun can retry it
        failures.append({"step": f"read Genie space {sid}", "error": first_line(e, 300)}); continue
    if not has_proof(it.get("detail")):
        manual.append(f"Genie space {sid} {sp.title!r} (recorded without creation proof, e.g. adopted from "
                      "lab_setup_status by an earlier version; not trashed)")
        continue
    if not genie_space_owned(it.get("detail"), sp.title, sp.description):
        manual.append(f"Genie space {sid} {sp.title!r} (not a lab title/description pair or the title recorded at "
                      "creation; not trashed)")
        continue
    step(f"trash Genie Agent {sid} ({sp.title!r}, exact lab title/description)", lambda i=sid: w.genie.trash_space(i))
def vs_index_owned(it):
    """None if the index may be deleted: a creation-proof row (absent before, created by the lab; not adopted) and
    the live index still on the recorded endpoint with the recorded source table. An index has no immutable ID."""
    d = json.loads(it.get("detail") or "{}")
    if not has_proof(it.get("detail")) or not d.get("endpoint") or not d.get("source_table"):
        return "recorded without creation proof (adopted, or an older setup)"
    try:
        live = w.vector_search_indexes.get_index(it["object_id"])
    except Exception as e:  # noqa: BLE001
        return "gone" if is_not_found(e) else f"couldn't read it ({first_line(e, 100)})"
    src = getattr(getattr(live, "delta_sync_index_spec", None), "source_table", None)
    if getattr(live, "endpoint_name", None) != d["endpoint"] or src != d["source_table"]:
        return f"changed since the lab created it (endpoint {getattr(live, 'endpoint_name', None)}, source {src})"
    return None

def experiment_owned(it):
    """None if the experiment may be deleted: a creation-proof row and the live experiment (immutable ID) still at the
    recorded path."""
    d = json.loads(it.get("detail") or "{}")
    if not has_proof(it.get("detail")) or not d.get("path"):
        return "recorded without creation proof (adopted, or an older setup)"
    try:
        live = w.experiments.get_experiment(it["object_id"]).experiment
    except Exception as e:  # noqa: BLE001
        return "gone" if is_not_found(e) else f"couldn't read it ({first_line(e, 100)})"
    if getattr(live, "name", None) != d["path"]:
        return f"moved or renamed since the lab created it (now {getattr(live, 'name', None)})"
    return None

for it in by.get("vs_index", []):
    [name(x) for x in it["object_id"].split(".")]
    why = vs_index_owned(it)
    if why == "gone":
        continue
    if why:
        manual.append(f"vector search index {it['object_id']}: {why}; not deleted"); continue
    step(f"delete vector search index {it['object_id']}", lambda i=it["object_id"]: w.vector_search_indexes.delete_index(i))
def model_endpoint_owned(it):
    """None if the serving endpoint may be deleted: a creation-proof row and the live endpoint (immutable ID) still the
    one the setup created."""
    d = json.loads(it.get("detail") or "{}")
    if not has_proof(it.get("detail")) or not d.get("endpoint_id"):
        return "recorded without creation proof"
    try:
        live = w.serving_endpoints.get(it["object_id"])
    except Exception as e:  # noqa: BLE001
        return "gone" if is_not_found(e) else f"couldn't read it ({first_line(e, 100)})"
    if getattr(live, "id", None) != d["endpoint_id"]:
        return f"replaced since the lab created it (ID {d['endpoint_id']}, now {getattr(live, 'id', None)})"
    return None

for it in by.get("serving_endpoint", []):           # before the model it serves
    why = model_endpoint_owned(it)
    if why == "gone":
        continue
    if why:
        manual.append(f"serving endpoint {it['object_id']}: {why}; not deleted"); continue
    step(f"delete serving endpoint {it['object_id']}", lambda n=name(it["object_id"]): w.serving_endpoints.delete(n))
for it in by.get("experiment", []):
    why = experiment_owned(it)
    if why == "gone":
        continue
    if why:
        manual.append(f"experiment {it['object_id']}: {why}; not deleted"); continue
    step(f"delete experiment {it['object_id']}", lambda i=it["object_id"]: w.experiments.delete_experiment(i))

# COMMAND ----------
# MAGIC %md ## Probe objects (B-01 … B-05, B-04b)
# MAGIC Only names recorded by the collector (unique per-run names from the persona's own evidence, pattern-checked).
# MAGIC Fixed-name probe objects from earlier lab versions carry no ownership proof: they are **listed for manual
# MAGIC removal**, never deleted.
# MAGIC
# MAGIC ### Recorded probe objects
# MAGIC **Purpose**: Clean up per-run probes without adopting old fixed names or unrecorded objects.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity via REST.
# MAGIC
# MAGIC **What it removes**: Recorded probe services, connections, models and serving endpoints whose names pass PROBE_RE.
# MAGIC
# MAGIC **Ownership proof required**: A probe_object manifest row with detail.source starting probe_log_, plus the exact persona/run-name pattern. This path checks log provenance and name shape, not an immutable ID.
# MAGIC
# MAGIC **If proof is missing or the object changed**: Rows without log provenance and legacy fixed names are listed for manual review; pattern mismatches are printed and ignored. Unrecorded services are reported only. Existence/delete errors enter failures, keeping tables for a retry.
# MAGIC
# MAGIC **Order**: Probes precede shared connections and tables. DELETE is followed by polling for structured not-found so asynchronous deletion is verified.
# MAGIC

# COMMAND ----------
PROBE_RE = re.compile(rf"^({re.escape(TOOLS)}\.probe_(clinician|pii_reader|outsider|facilitator)_[0-9a-f]{{8}}_(ms|provider|conn|mcp|mcpb)"
                      rf"|{re.escape(C)}\.{re.escape(S)}\.probe_(clinician|pii_reader|outsider|facilitator)_[0-9a-f]{{8}}_(model|msl)"
                      rf"|{re.escape(PROBE_EP)}-(clinician|pii-reader|outsider|facilitator)-[0-9a-f]{{8}})$")
probes = set()
for it in by.get("probe_object", []):
    kind, _, nm = it["object_id"].partition("|")
    src = json.loads(it.get("detail") or "{}").get("source", "")
    if src.startswith("probe_log_"):          # proof: recorded from the persona's own intent/creation log
        probes.add((kind, nm))
    else:
        manual.append(f"{kind} {nm} (manifest row without probe-log proof; not deleted)")
def exists(kind, nm):
    try:
        api("GET", f"/api/2.0/serving-endpoints/{nm}" if kind == "serving-endpoints" else f"{UC}/{kind}/{nm}")
        return True
    except Exception as e:
        if is_not_found(e):
            return False
        raise
for kind, nm in sorted(probes):
    if not PROBE_RE.fullmatch(nm):
        print("ignored (not a probe name):", nm); continue
    try:
        if not exists(kind, nm):
            continue
    except Exception as e:
        failures.append({"step": f"check {kind} {nm}", "error": first_line(e)}); continue
    def delete_and_verify(k=kind, n=nm):
        api("DELETE", f"/api/2.0/serving-endpoints/{n}" if k == "serving-endpoints" else f"{UC}/{k}/{n}")
        for _ in range(24):                   # verify absence: GET must return 404
            if not exists(k, n):
                return
            time.sleep(5)
        raise RuntimeError(f"{k} {n} still exists after DELETE")
    step(f"delete probe {kind} {nm} (verify GET -> 404)", delete_and_verify)
# Legacy fixed names (earlier lab versions): report only.
KIND_SUFFIX = {"model-services": "ms", "model-provider-services": "provider", "connections": "conn", "mcp-services": "mcp"}
for p in PERSONAS:
    legacy_names = [(k, f"{TOOLS}.probe_{p}_{suf}") for k, suf in KIND_SUFFIX.items()] + \
                   [("serving-endpoints", f"{PROBE_EP}-{p.replace('_', '-')}")]
    for kind, nm in legacy_names:
        try:
            if exists(kind, nm):
                manual.append(f"{kind} {nm} (fixed-name probe object from an earlier lab version; no ownership record)")
        except Exception as e:
            manual.append(f"{kind} {nm} (couldn't check: {first_line(e, 100)})")

recorded_attach_services = {it["object_id"] for it in by.get("attach_mcp", [])}
# Report (don't delete) anything probe-like left in the tools schema that isn't recorded.
for kind in ("model-services", "model-provider-services", "mcp-services"):
    try:
        listed = paginate(api, f"{UC}/{kind}", kind.replace("-", "_"), {"parent": f"schemas/{TOOLS}"})
    except Exception as e:
        listed = []; print("could not list", kind, "-", first_line(e, 150))
    for x in listed:
        n = x.get("full_name") or x.get("name", "")
        if (kind, n) not in probes and not (kind == "mcp-services" and n in recorded_attach_services):
            print(f"NOT deleted (not recorded by the lab): {kind} {n}")

# COMMAND ----------
# MAGIC %md
# MAGIC ## A-09 fixture and receipted ACL cleanup
# MAGIC **Purpose**: Undo recorded direct ACL additions before trashing the disposable attach agent.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity through permissions and Genie APIs.
# MAGIC
# MAGIC **What it removes**: Only recorded group/permission pairs from current direct ACLs, then the attach_agent fixture.
# MAGIC
# MAGIC **Ownership proof required**: acl_entry manifest rows need the before/after marker and group_identity_verdict against the recorded group_id, current name lookup and ID lookup. attach_agent needs the creation marker checked by delete_fixture; it is trashed by recorded space ID without an additional live-title check.
# MAGIC
# MAGIC **If proof is missing or the object changed**: Unproven ACL rows or changed/unreadable group identities are kept and listed for review. Fixture proof errors become failed steps, retaining evidence and manifest for a retry.
# MAGIC
# MAGIC **Order**: Receipted ACL removal precedes fixture trashing; rebuilding the ACL retains other current direct entries and leaves inherited permissions to their parent.
# MAGIC

# COMMAND ----------
# Remove receipted ACL entries before trashing the dedicated agent.
from genie_attach import delete_fixture, intent_absent

def proven(it):
    """Only rows with the proof marker (absent before, present after; not marked unproven) are acted on."""
    return has_proof(it.get("detail"))

def remove_acl_entries(obj_type, obj_id, entries):
    """Remove exactly the recorded (group, level) entries; every other direct entry stays as it is now."""
    from databricks.sdk.service.iam import AccessControlRequest, PermissionLevel
    perms = w.permissions.get(obj_type, obj_id)
    keep = []
    for a in perms.access_control_list or []:
        for p in a.all_permissions or []:
            # why: inherited permissions belong to the parent, not this direct ACL rewrite.
            if p.inherited:
                continue
            lvl = p.permission_level.value if p.permission_level else None
            if a.group_name and (a.group_name, lvl) in entries:
                continue
            keep.append(AccessControlRequest(user_name=a.user_name, group_name=a.group_name,
                                             service_principal_name=a.service_principal_name,
                                             permission_level=p.permission_level))
    w.permissions.set(obj_type, obj_id, access_control_list=keep)

def group_by_id(gid):
    """(id, displayName) of the live group; None after a structured not-found; {'error': ...} otherwise."""
    try:
        g = w.groups.get(str(gid))
        return str(g.id), g.display_name
    except Exception as e:
        return None if is_not_found(e) else {"error": first_line(e, 120)}

acl = {}
for it in by.get("acl_entry", []):
    obj_type, obj_id, ptype, who, lvl = it["object_id"].split("|")
    if not proven(it):
        manual.append(f"{obj_type} {obj_id}: {who} {lvl} (recorded without before/after proof; not revoked)")
        continue
    # Before any ACL change: the group the entry names must still be the group recorded when it was added.
    try:
        gid = (json.loads(it.get("detail") or "{}") or {}).get("group_id")
    except (TypeError, ValueError):
        gid = None
    try:
        why = group_identity_verdict(gid, who, groups_named(w, who), group_by_id(gid) if gid else None)
    except Exception as e:
        why = f"couldn't look up group {who}: {first_line(e, 100)}"
    if why:
        manual.append(f"{obj_type} {obj_id}: {who} {lvl} not revoked ({why})")
        continue
    acl.setdefault((obj_type, obj_id), set()).add((who, lvl))
for (obj_type, obj_id), entries in acl.items():
    step(f"remove lab ACL entries {sorted(entries)} from {obj_type} {obj_id}",
         lambda t=obj_type, i=obj_id, e=entries: remove_acl_entries(t, i, e))

for item in by.get("attach_agent", []):
    step(f"trash disposable attach agent {item['object_id']} (creation proof)",
         lambda it=item: delete_fixture(w, it, "attach_agent"))

# COMMAND ----------
# MAGIC %md
# MAGIC ## Attachment connection blockers and unfinished intents
# MAGIC **Purpose**: Resolve creation intents and remove attachment grants and MCP services before their source connections.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity via delete_fixture and intent_absent.
# MAGIC
# MAGIC **What it removes**: Receipted MCP EXECUTE grants and attachment MCP services; intent resolution itself deletes nothing.
# MAGIC
# MAGIC **Ownership proof required**: Manifest creation markers authorize fixture cleanup; MCP GET must still reference the recorded source connection, and post-delete GET must prove absence. Intents resolve through proven rows, resolved_absent records, exact GET not-found, or complete visible-space title listing for legacy title intents.
# MAGIC
# MAGIC **If proof is missing or the object changed**: Unresolved intents enter manual review and failures, preserving the manifest and blocking any recorded source connection. Failed or changed MCP fixtures keep their connection blocker; teardown can resume after recovery.
# MAGIC
# MAGIC **Order**: Grant removal (with verification) runs before MCP removal; a failed grant step is recorded but does not stop MCP removal. A connection is unblocked only after delete_fixture confirms the MCP service is gone.
# MAGIC

# COMMAND ----------
# A-09 objects are separate from the shared lab agent. Its receipted ACL entries and agent were removed
# above. Services go before their source connections.
blocked_attach_connections = {json.loads(it.get("detail") or "{}").get("connection")
                              for it in by.get("attach_mcp", [])}
def remove_attach(item, kind):
    delete_fixture(w, item, kind)
    if kind == "attach_mcp":
        # why: release the source connection only after MCP absence has been verified.
        blocked_attach_connections.discard(json.loads(item["detail"])["connection"])

# Intents make a crash between create and proof visible, but never authorize deletion by title/name alone.
resolved_intents = {it["object_id"] for k in ("connection", "attach_mcp") for it in by.get(k, [])
                    if has_proof(it.get("detail"))}
resolved_intents.update(json.loads(it.get("detail") or "{}").get("intent")
                        for it in by.get("attach_agent", []) if has_proof(it.get("detail")))
resolved_intents.update(it["object_id"] for it in by.get("attach_intent_absent", [])
                        if json.loads(it.get("detail") or "{}").get("state") == "resolved_absent")
for item in by.get("attach_intent", []):
    detail = json.loads(item.get("detail") or "{}")
    if detail.get("operation") == "create connection" and any(
            it["object_id"].casefold() == item["object_id"].casefold() and has_proof(it.get("detail"))
            for it in by.get("connection", [])):
        resolved_intents.add(item["object_id"])  # UC normalizes connection full_name casing
    if item["object_id"] not in resolved_intents and intent_absent(w, item):
        resolved_intents.add(item["object_id"])  # exact GET 404 or complete title listing: delete nothing
    if item["object_id"] not in resolved_intents:
        manual.append(f"unfinished A-09 creation intent {item['object_id']}: inspect for leaked fixture; no deletion proof")
        failures.append({"step": f"resolve A-09 creation intent {item['object_id']}",
                         "error": "creation proof missing; preserve manifest for manual recovery"})
        detail = json.loads(item.get("detail") or "{}")
        if detail.get("connection"):
            blocked_attach_connections.add(detail["connection"])

for attach_kind in ("attach_grant", "attach_mcp"):
    for item in by.get(attach_kind, []):
        step(f"remove {attach_kind} {item['object_id']} (creation proof)",
             lambda it=item, k=attach_kind: remove_attach(it, k))

# COMMAND ----------
# MAGIC %md ## Connections and the grants the lab added on them
# MAGIC After the probe objects, so no lab MCP service still depends on a connection.
# MAGIC
# MAGIC ### Connections and added grants
# MAGIC **Purpose**: Undo only recorded connection grants and connections created by the lab.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity via UC REST.
# MAGIC
# MAGIC **What it removes**: Proven connection_grant privilege entries first, then proven connection rows not blocked by attachment cleanup.
# MAGIC
# MAGIC **Ownership proof required**: Each manifest row needs the before/after creation or grant marker. Connection deletion uses the recorded name, not a live immutable-ID comparison; grant absence and connection GET not-found are verified afterward.
# MAGIC
# MAGIC **If proof is missing or the object changed**: Unproven rows, unrecorded lab-group grants and blocked connections are kept and listed for review. Revoke/drop step failures retain tables and manifest for retry; manual-only entries do not force retention.
# MAGIC
# MAGIC **Order**: After probes and attachment services, so a source connection is not removed while its recorded MCP consumer remains unresolved.
# MAGIC

# COMMAND ----------
# Connections: first the USE CONNECTION grants the lab added (proven rows only; verified absent), then the
# connections the lab proved it created (verified: GET -> 404). Unproven connection rows (e.g. adopted by an
# earlier lab version) are listed for manual review and never dropped. Lab-group grants on lab connections that the manifest doesn't
# own are listed for manual review.
def conn_privs(full):
    r = api("GET", f"{UC}/permissions/connection/{full}") or {}
    return {(a.get("principal"), p) for a in r.get("privilege_assignments", []) or [] for p in a.get("privileges", []) or []}

def conn_exists(full):
    try:
        api("GET", f"{UC}/connections/{full}"); return True
    except Exception as e:
        if is_not_found(e):
            return False
        raise

owned_conn_grants = set()
for it in by.get("connection_grant", []):
    conn, who, priv = it["object_id"].split("|")
    [name(x) for x in conn.split(".")]
    if not proven(it):
        manual.append(f"connection {conn}: {priv} for {who} (recorded without before/after proof; not revoked)")
        continue
    owned_conn_grants.add((conn, who, priv))
    def revoke_conn_grant(c=conn, g=principal(who), pv=priv):
        if not conn_exists(c):
            return  # structured 404 (e.g. dropped by an earlier, partly failed teardown): its grants went with it
        api("PATCH", f"{UC}/permissions/connection/{c}", body={"changes": [{"principal": g, "remove": [pv]}]})
        if (g, pv) in conn_privs(c):
            raise RuntimeError(f"{pv} for {g} still granted on {c} after REVOKE")
    step(f"revoke {priv} on connection {conn} from {who} (verify absent)", revoke_conn_grant)
for it in by.get("connection", []):
    if not LAB_GROUPS:
        break
    try:
        for who, pv in conn_privs(it["object_id"]):
            if who in LAB_GROUPS and (it["object_id"], who, pv) not in owned_conn_grants:
                manual.append(f"connection {it['object_id']}: {pv} for {who} (not recorded as added by the lab)")
    except Exception as e:
        if not is_not_found(e):
            manual.append(f"connection {it['object_id']}: couldn't read grants ({first_line(e, 100)})")
for it in by.get("connection", []):
    # why: an unresolved MCP consumer still needs its source connection for recovery.
    if it["object_id"] in blocked_attach_connections:
        manual.append(f"connection {it['object_id']}: MCP absence not verified; kept")
        continue
    [name(x) for x in it["object_id"].split(".")]
    if not proven(it):
        manual.append(f"connection {it['object_id']} (recorded without creation proof; not dropped)")
        continue
    def drop_conn(i=it["object_id"]):
        api("DELETE", f"{UC}/connections/{i}")
        for _ in range(12):                   # verify absence: GET must return 404
            if not conn_exists(i):
                return
            time.sleep(5)
        raise RuntimeError(f"connection {i} still exists after DELETE")
    step(f"drop connection {it['object_id']} (verify GET -> 404)", drop_conn)

# COMMAND ----------
# MAGIC %md ## ACL entries and grants the lab added
# MAGIC
# MAGIC ### Other added ACL entries and catalog grants
# MAGIC **Purpose**: Report unreceipted endpoint ACLs and revoke receipted catalog access.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity using permissions reads and Spark SQL.
# MAGIC
# MAGIC **What it removes**: Only USE CATALOG grants with proven catalog_grant rows; endpoint ACL removal already ran in the fixture section.
# MAGIC
# MAGIC **Ownership proof required**: Catalog rows require the before/after marker. Endpoint IDs from lab_setup_status support inspection only, not deletion authority; unrecorded direct lab-group entries are reported.
# MAGIC
# MAGIC **If proof is missing or the object changed**: Unproven grants and unrecorded ACLs stay in place and enter manual review. Failed revocations preserve evidence for retry; manual reporting alone does not guarantee manifest retention.
# MAGIC
# MAGIC **Order**: Runs after connection cleanup and before schema drops; catalog-grant revocation follows workspace ACL handling.
# MAGIC

# COMMAND ----------
# Lab-group entries on endpoints the setup used but that the manifest doesn't own: list for manual review.
status = {r.key: r.value for r in spark.table(f"{T}.lab_setup_status").collect()} \
    if spark.catalog.tableExists(f"{C}.{S}.lab_setup_status") else {}
for obj_type, key in (("vector-search-endpoints", "vs_endpoint_id"), ("serving-endpoints", "agent_endpoint_id")):
    oid = status.get(key, "")
    if not oid or oid.startswith(("skip", "error")) or not LAB_GROUPS:
        continue
    try:
        for a in w.permissions.get(obj_type, oid).access_control_list or []:
            for pm in a.all_permissions or []:
                lvl = pm.permission_level.value if pm.permission_level else None
                if a.group_name in LAB_GROUPS and not pm.inherited and (a.group_name, lvl) not in acl.get((obj_type, oid), set()):
                    manual.append(f"{obj_type} {oid}: {a.group_name} {lvl} (not recorded as added by the lab)")
    except Exception as e:
        manual.append(f"{obj_type} {oid}: couldn't read ACL ({first_line(e, 100)})")

owned_cat = {it["object_id"] for it in by.get("catalog_grant", []) if proven(it)}
for it in by.get("catalog_grant", []):
    if not proven(it):
        manual.append(f"catalog grant {it['object_id']} (recorded without before/after proof; not revoked)")
try:
    for r in spark.sql(f"SHOW GRANTS ON CATALOG {q(C)}").collect():
        if r.Principal in LAB_GROUPS and r.ActionType.replace("_", " ").upper() == "USE CATALOG" \
                and f"{C}|{r.Principal}|USE CATALOG" not in owned_cat:
            manual.append(f"catalog {C}: USE CATALOG for {r.Principal} (not recorded as added by the lab)")
except Exception as e:
    manual.append(f"catalog {C}: couldn't read grants ({first_line(e, 100)})")

for it in [x for x in by.get("catalog_grant", []) if proven(x)]:
    cat, who, priv = it["object_id"].split("|")
    step(f"revoke {priv} on catalog {cat} from {who}",
         lambda c=cat, g=who: spark.sql(f"REVOKE USE CATALOG ON CATALOG {q(c)} FROM {qp(principal(g))}"))

# COMMAND ----------
# MAGIC %md ## Schema objects (policies, functions, tables) and the governed tag
# MAGIC
# MAGIC ### Schema policies, functions, tables and governed tag
# MAGIC **Purpose**: Define guarded UC deletion and remove schema dependencies before tables.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity via Spark SQL and the UC SDK.
# MAGIC
# MAGIC **What it removes**: Policies, functions, registered model versions and their model; optionally the governed tag. Table deletion uses the same guard later.
# MAGIC
# MAGIC **Ownership proof required**: Policy/function/model/table rows require detail.uc_id equal to the live immutable UC ID; this guard does not additionally call has_proof. Tag rows instead require the creation marker and delete_governed_tag=true; no live tag-ID check is made.
# MAGIC
# MAGIC **If proof is missing or the object changed**: Missing/mismatched/unreadable UC IDs enter kept_uc for manual review and later prevent manifest deletion. Unproven tags are listed only; failed drop steps preserve evidence for retry.
# MAGIC
# MAGIC **Order**: Policies precede functions; serving endpoints were removed before models, whose versions precede the model. Tables wait until the next phase.
# MAGIC

# COMMAND ----------
kept_uc = []   # manifest policies / functions / tables whose live UC ID doesn't match the record: kept, manual review

def drop_owned(kind, it, drop):
    """THE guarded drop of a manifest policy / function / table: only while the live object still has the immutable
    Unity Catalog ID the setup recorded right after creating it (uc_drop_decision). A row without an ID (an older
    setup), a replaced object or an unreadable ID: kept, listed, and the manifest stays (teardown resumable)."""
    try:
        live = uc_object_id(w, kind, it["object_id"])
    except Exception as e:  # noqa: BLE001 - an unreadable ID proves nothing
        kept_uc.append(f"{kind} {it['object_id']}: couldn't read its Unity Catalog ID ({first_line(e, 120)})")
        return
    act, why = uc_drop_decision(it.get("detail"), live)
    if act == "gone":
        print("gone  ", kind, it["object_id"]); return
    if act != "drop":
        kept_uc.append(f"{kind} {it['object_id']}: {why}"); return
    step(f"drop {kind} {it['object_id']} ({why})", drop)

for it in by.get("policy", []):
    sch, _, pol = it["object_id"].partition(":")
    c, s = sch.split(".")
    # DROP POLICY has no IF EXISTS; a policy that is already gone is reported by step() as "already gone".
    drop_owned("policy", it, lambda c=c, s=s, p=name(pol): spark.sql(f"DROP POLICY {q(p)} ON SCHEMA {q(c)}.{q(s)}"))
for it in by.get("function", []):
    c, s, f = it["object_id"].split(".")
    drop_owned("function", it, lambda c=c, s=s, f=f: spark.sql(f"DROP FUNCTION {q(c)}.{q(s)}.{q(f)}"))
for it in by.get("registered_model", []):
    # UC refuses to delete a model that still has versions: its versions first, then the model, all only while the
    # model's live UC ID is the recorded one (drop_owned)
    [name(x) for x in it["object_id"].split(".")]
    drop_owned("registered_model", it, lambda m=it["object_id"]: (
        [w.model_versions.delete(m, int(v.version)) for v in list(w.model_versions.list(m))],
        w.registered_models.delete(m)))
if dbutils.widgets.get("delete_governed_tag") == "true":
    for it in by.get("governed_tag", []):
        if not has_proof(it.get("detail")):      # adopted (lab_setup_status) or an older setup: never deleted
            manual.append(f"governed tag {it['object_id']}: recorded without creation proof; not deleted"); continue
        step(f"delete governed tag {it['object_id']} (created by the lab)", lambda t=it["object_id"]: w.tag_policies.delete_tag_policy(t))

# COMMAND ----------
# MAGIC %md ## Tables last
# MAGIC Data tables first, then the results / suite tables, then the manifest, and **only if every step above
# MAGIC succeeded**, so a failed teardown keeps the evidence and the record of what is still to delete.
# MAGIC
# MAGIC ### Tables last and evidence preservation
# MAGIC **Purpose**: Remove recorded tables in dependency order while retaining recovery evidence when guarded cleanup fails.
# MAGIC
# MAGIC **Runs as**: The uninstall task identity through Spark SQL with live SDK ID checks.
# MAGIC
# MAGIC **What it removes**: Data tables, staging result tables, protected results, then lab_manifest; no schema-wide drop occurs here.
# MAGIC
# MAGIC **Ownership proof required**: Ordinary table and manifest rows need a matching live immutable uc_id. Protected tables selected from manifest rows instead require matching sealed generation IDs, rechecked together before any protected drop.
# MAGIC
# MAGIC **If proof is missing or the object changed**: Failures before each phase stop later drops. Protected-ID issues keep protected tables and manifest; kept_uc issues prevent manifest deletion, although earlier table phases may already have run. Other manual entries alone do not block deletion. The final manifest drop is itself ID-guarded for resumable recovery.
# MAGIC
# MAGIC **Order**: Data precedes staging results, then protected evidence, then manifest. Each table is dropped by name only after its ID guard; no schema-level CASCADE drop happens here.
# MAGIC

# COMMAND ----------
tables = [it["object_id"] for it in by.get("table", []) if it["object_id"] != f"{C}.{S}.lab_manifest"]
data_t = [t for t in tables if t.split(".")[-1] not in RESULT_TABLES and not t.split(".")[-1].startswith("test_results_")]
result_t = [t for t in tables if t not in data_t]
staging_result_t = [t for t in result_t if t not in protected_t]
table_rows = {it["object_id"]: it for it in by.get("table", [])}
# why: Each table is dropped by name only after its ID guard; no schema-level CASCADE drop happens here.
def drop_tables(ts):
    for t in ts:
        c, s_, tb = t.split(".")
        drop_owned("table", table_rows[t], lambda c=c, s_=s_, tb=tb: spark.sql(f"DROP TABLE {q(c)}.{q(s_)}.{q(tb)}"))

summary = lambda: {"dry_run": DRY, "planned": len(plan), "done": len(done), "failures": failures,
                   "manual_review": manual}
if not DRY and failures:
    print(json.dumps(summary(), indent=1))
    raise RuntimeError(f"teardown: {len(failures)} step(s) failed; tables and manifest kept. Fix and rerun: {failures}")
drop_tables(data_t)
if not DRY and failures:
    raise RuntimeError(f"teardown: dropping data tables failed; results and manifest kept: {failures}")
drop_tables(staging_result_t)
if not DRY and failures:
    raise RuntimeError(f"teardown: dropping results tables failed; manifest kept: {failures}")

latest_protected = protected_table_decisions(
    lambda table: step(f"drop protected table {table} (sealed UC table ID matches)",
                       lambda table=table: spark.sql(f"DROP TABLE {'.'.join(q(x) for x in table.split('.'))}")))
latest_manual = protected_manual(latest_protected)
manual.extend(x for x in latest_manual if x not in manual)
if not DRY and latest_manual:
    print(json.dumps(summary(), indent=1))
    raise RuntimeError("teardown: protected results tables changed during teardown; they and the manifest were kept "
                       f"for manual review: {latest_manual}")
if not DRY and failures:
    raise RuntimeError(f"teardown: dropping protected results tables failed; manifest kept: {failures}")
manual.extend(x for x in kept_uc if x not in manual)
if not DRY and kept_uc:
    print(json.dumps(summary(), indent=1))
    raise RuntimeError("teardown: these manifest objects don't match their recorded Unity Catalog ID and were kept "
                       "for manual review (the manifest is kept too, so teardown can resume once they are resolved): "
                       + "; ".join(kept_uc))
man_row = table_rows.get(f"{C}.{S}.lab_manifest") or {"object_id": f"{C}.{S}.lab_manifest", "detail": "{}"}
drop_owned("table", man_row, lambda: spark.sql(f"DROP TABLE {MAN}"))
manual.extend(x for x in kept_uc if x not in manual)

print(json.dumps(summary(), indent=1))
if manual:
    print("\nMANUAL REVIEW (not deleted, no ownership record):\n  " + "\n  ".join(manual))
if DRY:
    dbutils.notebook.exit(json.dumps({"dry_run": True, "plan": plan, "manual_review": manual, "failures": failures}))
if failures:
    raise RuntimeError(f"teardown: dropping the manifest failed: {failures}")
dbutils.notebook.exit(json.dumps(summary()))
