"""Every destructive or modifying call the lab makes, and the ownership proof it needs.

CALL_SITES is the complete inventory: test_g_every_change_is_guarded scans runner.py, notebook_steps.py, lab_cli.py,
genie_attach.py and the four Git-folder notebooks RUN, RUN_AUDIT, UNINSTALL and EVIDENCE (AST; see SCANNED) for every
call that deletes, trashes, drops, updates, sets permissions on, creates, writes or runs something, and fails if a site
is missing from CALL_SITES or if its proof isn't checked in that function BEFORE the call. Raw bundle state is never a
proof on its own: bundle resources must also be in the SEALED inventory (Runner.require_sealed / own_job), identities
need this run's proof (require_identity, from a receipt, the lab marker or the verified manual fallback), tables their
sealed IDs / creation record / marker.
Run through: python3 src/lib/test_checks.py (no Databricks needed)."""
import ast
import json
import os
import re
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner as R  # noqa: E402
from testsupport_fakes import ROOT, fixture_inventory, make, raises, unseal_fixture  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

# function -> (resource, proof, tokens that must appear in that function before the call). The tokens are the
# proof checks themselves; PRIMITIVE = a low-level helper only the listed functions call (scanned as their callers).
PRIMITIVE = ()
CALL_SITES = {
    "update_attach": ("disposable agent MCP sources", "only MCP list differs; builder etag (persona GET, or setup content-hash etag for the outsider)", ("if expected != proposed or not etag:",)),
    "restore_attach": ("disposable agent baseline", "fresh GET etag; own marker or exact whole-definition markerless match", ("if not marked and not exact_markerless:",)),
    "create_service": ("disposable MCP service", "exact-name GET 404, proven connection", ("if not is_not_found(e):", 'man.proven("connection", connection)', 'man.add("attach_intent", full')),
    "create_agent": ("disposable agent", "validated inputs; intent before create; server-assigned ID", ("if not warehouse", 'man.add("attach_intent", title')),
    "grant_execute": ("MCP EXECUTE entry", "creation-proof service; absent before, read back and receipted", ('man.proven("attach_mcp", service)', "if held():")),
    "delete_fixture": ("disposable agent / MCP / EXECUTE receipt", "creation proof; MCP still on recorded connection", {
        "trash_space": ('if not has_proof(item.get("detail")):',),
        "do(DELETE)": ('if not has_proof(item.get("detail")):', 'detail["connection"]'),
        "do(PATCH)": ('if not has_proof(item.get("detail")):', 'elif kind == "attach_grant":')}),
    # SQL transport and the table primitives: each caller below is listed with its own proof
    "WarehouseSql.run": ("SQL statement (transport)", "only the statements of the callers below", PRIMITIVE),
    "Tables.create": ("table (primitive)", "callers below", PRIMITIVE),
    "Tables.insert": ("table rows (primitive)", "callers below", PRIMITIVE),
    "Tables.insert_many": ("table rows, one statement (primitive)", "callers below", PRIMITIVE),
    "Tables.update": ("table rows (primitive)", "callers below", PRIMITIVE),
    "Tables.drop": ("table (primitive)", "callers below", PRIMITIVE),
    "Tables.add_columns": ("table columns (primitive, additive only)", "callers below", PRIMITIVE),
    # identity store (two tables in the lab schema)
    "IdentityStore.open": ("identity store tables", "created only when neither the creation record nor the tables "
                           "exist; then the record (table IDs, store marker) is written",
                           ("if any(exists.values()):", "if not create:")),
    "IdentityStore.add_receipt": ("receipt row", "store verified this run (creation record, IDs, markers)",
                                  ("self.require_verified(",)),
    "IdentityStore.set_receipt_state": ("receipt row", "store verified this run", ("self.require_verified(",)),
    "IdentityStore.set_binding": ("binding row", "store verified this run", ("self.require_verified(",)),
    "IdentityStore.drop": ("identity store tables", "verified store; each table's ID and marker = creation record",
                           ("self.require_verified(", 'self.record["tables"].get(k)')),
    # workspace files the runner writes
    "Runner._ws_write": ("runner record / checkpoint / export file", "path inside <bound root>/runner/ or the "
                         "home export folder", ("self.require_record_path(",)),
    # jobs: update (run_as, parameters, schedule), run_now, delete
    "Runner.job_write": ("job", "own_job: in the bound bundle state AND the sealed inventory, bundle-deployed from "
                         "the bound root", ("self.own_job(job_id)",)),
    "Runner.run_job": ("job run (cancel on timeout)", "the run this call started through job_write",
                       ('started = self.job_write("run_now"',)),
    # protected results tables
    "Runner._create_and_seal": ("results tables (all of a new generation, or the ones added later)", "recorded "
                                "absence before the first writer; IDs sealed after creation", ("if bad:",)),
    "Runner.guarded_results_insert": ("results table rows", "sealed table ID verified right before the write",
                                      ("verify_sealed_table_id(",)),
    "Runner.guarded_results_insert_many": ("results table rows (inventory detail)", "sealed table ID verified "
                                           "right before the write", ("verify_sealed_table_id(",)),
    "Runner.guarded_results_update": ("results table rows (the run register)", "sealed table ID verified right "
                                      "before the write", ("verify_sealed_table_id(",)),
    "Runner.evolve_register": ("suite_runs columns (added, never removed or retyped)", "sealed table ID verified "
                               "right before the ALTER; incompatible types stop", ("verify_sealed_table_id(full, ids",
                                                                                   "if bad:")),
    "Runner.teardown_audit_results": ("results tables (drop)", "exact sealed / live table ID match",
                                      ("self.audit_results_decisions(",)),
    # step log
    "Runner.ensure_steps_table": ("lab_runner_steps", "created only if absent; else its runner marker",
                                  ("if self.tables.exists(t):",)),
    "Runner.record_step": ("lab_runner_steps rows", "runner marker verified this run", ("self._steps_ok",)),
    # identities
    "Runner._automated_personas": ("service principals, account groups, group workspace assignment",
                                   "create only after every name was looked up and decided (absent: create with "
                                   "receipt; else receipt or lab marker); assignment only of proven groups",
                                   {"service_principals.create": ("decide_identity(", 'if act == "create":'),
                                    "api(POST)": ("decide_identity(", 'if act == "create":'),
                                    "api(PUT)": ('self.require_identity("group"',)}),
    "Runner._ensure_entitlements": ("service principal entitlements", "require_identity (receipt / marker / "
                                    "verified fallback)", ('self.require_identity("service_principal"',)),
    "Runner._add_member": ("group membership", "require_identity for the group and the service principal",
                           ('self.require_identity("group"', 'self.require_identity("service_principal"')),
    "Runner._grant_sp_user": ("Service Principal User role rule set", "require_identity of the application ID",
                              ('self.require_identity("app"',)),
    "Runner.teardown_identities": ("account identities (delete)", "creation receipt, exact live match "
                                   "(identity_teardown_action)", ("self._receipt_decision(",)),
    "Runner._unassign_service_principal": ("workspace SP assignment (delete)", "receipt, live ID / name / app ID match",
                                           ('live.display_name != rec.get("display_name")',)),
    # ACLs
    "Runner.grant_warehouse_use": ("warehouse ACL entry (CAN_USE)", "the sealed audit job's warehouse; only where "
                                   "absent; before/after receipt", ('self.own_job(self.bound_dep().jobs.get("lab_audit"))',
                                                                    "if before:")),
    "Runner.grant_source_read": ("notebook folder ACL entry (CAN_READ)", "the sealed audit job's notebook folder; only "
                                 "where absent; receipt", ('self.own_job(self.bound_dep().jobs.get("lab_audit"))',
                                                           "if before:")),
    "Runner._remove_acl_entry": ("ACL entry (remove)", "receipt; the live entry is still exactly the recorded one",
                                 ("self.acl_owner_check(rec)", "if mine != [want]:")),
    # bundle resources (uninstall)
    "Runner._destroy_model_service": ("model service", "sealed inventory (with no recorded inference-table ID, its "
                                      "inference table is first decided by the live ownership proof, while it exists)",
                                      ('self.require_sealed("model_services", rid, cp)',)),
    "Runner._destroy_dashboard": ("results dashboard (trash)", "sealed inventory + inside the deployment folder",
                                  ('self.require_sealed("dashboards", rid, cp)', "bundle_dashboard_check(")),
    "Runner._destroy_sql_warehouse": ("the lab's own SQL warehouse", "sealed inventory + the lab's name and tag",
                                      ('self.require_sealed("sql_warehouses", rid, cp)', "lab_warehouse_delete_check(")),
    "Runner._destroy_runner_tables": ("runner tables (step log, identity store)", "sealed lab schema; the inference "
                                      "table decided before any drop; step-log marker; store creation record "
                                      "(IdentityStore.drop)",
                                      ('self.require_sealed("schemas", rid, cp)', "self._inference_table_decision(cp)",
                                       'get(KIND_PROP) != "steps"')),
    "Runner._drop_inference_table": ("the model service's inference table (DROP TABLE, never CASCADE)",
                                     "_inference_table_decision, path recorded in the checkpoint: recorded_id "
                                     "(preferred: recorded absent before the first run, its UC table ID recorded when "
                                     "it appeared, live ID equal; decided before any drop of the runner_tables step) "
                                     "or, with no recorded ID, ownership (inference_ownership_decision, read live "
                                     "right before the drop in the model service step: sealed service with its live "
                                     "ID, the table its own inference-table configuration names, in the sealed lab "
                                     "schema, owned by the deployer, created no earlier than the service); then, "
                                     "immediately before the DROP, a fresh read must still have the decided UC table "
                                     "ID and owner, in the sealed schema (inference_drop_recheck; else no drop, "
                                     "manual review)",
                                     ("self._inference_table_decision(cp)", 'if decision != "drop":',
                                      "inference_drop_recheck(full, self.cfg.full_schema, proof, "
                                      "self.w.tables.get(full))", "if why:")),
    "Runner._destroy_schema": ("lab schema (Unity Catalog API delete, never force)", "sealed inventory + empty",
                               ('self.require_sealed("schemas", rid, cp)', "schema_leftovers(")),
    "Runner._destroy_bundle_folder": ("deployment folder objects", "the bound root; the sealed folder inventory",
                                      ("same_root(rid, self.bound_root())", "self.folder_inventory(rid, cp)")),
}
SCANNED = ("src/lib/runner.py", "src/lib/notebook_steps.py", "src/lib/lab_cli.py", "RUN.py", "RUN_AUDIT.py", "UNINSTALL.py",
           "EVIDENCE.py", "src/lib/genie_attach.py")
WRITE_ATTRS = {"delete", "trash", "create", "patch", "update", "set", "put", "run_now", "submit", "reset", "upload",
               "mkdirs", "create_space", "trash_space", "update_rule_set", "drop", "insert", "cancel_run", "import_", "update_permissions",
               "set_permissions", "start", "stop", "edit", "update_rule_set", "rmtree", "remove", "unlink",
               "add_columns", "insert_many"}
RECV = re.compile(r"^(self\.)?(r\.)?(w|tables|acp|shutil|os)(\.|$)")
SQL_W = re.compile(r"^\s*(DROP|CREATE|INSERT|UPDATE|DELETE|MERGE|GRANT|REVOKE|ALTER|TRUNCATE)\b", re.I)


def _lit(n):
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return n.value
    if isinstance(n, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in n.values)
    return None


def scan(path: str) -> list:
    """[(line, Class.method (outermost method), call)] of every destructive / modifying call in a file."""
    tree = ast.parse(open(os.path.join(REPO, path)).read())
    out = []

    def visit(node, stack):
        for ch in ast.iter_child_nodes(node):
            st = stack + [ch.name] if isinstance(ch, (ast.FunctionDef, ast.ClassDef)) else stack
            if isinstance(ch, ast.Call):
                f, kind = ch.func, None
                if isinstance(f, ast.Attribute):
                    recv = ast.unparse(f.value)
                    if f.attr in WRITE_ATTRS and RECV.search(recv):
                        kind = f"{recv}.{f.attr}"
                    elif f.attr in ("api", "do") and ch.args and _lit(ch.args[0]) in ("POST", "PUT", "PATCH", "DELETE"):
                        kind = f"{recv}.{f.attr}({_lit(ch.args[0])})"
                    elif f.attr in ("run", "sql") and ch.args and _lit(ch.args[0]) and SQL_W.match(_lit(ch.args[0])):
                        kind = f"{recv}.{f.attr}({SQL_W.match(_lit(ch.args[0])).group(1).upper()})"
                elif isinstance(f, ast.Call) and isinstance(f.func, ast.Name) and f.func.id == "getattr" and \
                        f.args and ast.unparse(f.args[0]).endswith(".jobs"):
                    kind = f"getattr({ast.unparse(f.args[0])}, op)"
                if kind:
                    cls = next((s for s in st if s[0].isupper()), "")
                    meth = next((s for s in st if not s[0].isupper()), "<module>")
                    out.append((ch.lineno, f"{cls}.{meth}" if cls else meth, kind))
            visit(ch, st)
    visit(tree, [])
    return out


def _function_source(path: str, qual: str) -> tuple:
    """(first line, source lines) of Class.method in path."""
    cls, meth = qual.split(".") if "." in qual else ("", qual)
    tree = ast.parse(open(os.path.join(REPO, path)).read())
    for node in tree.body:
        if not cls and isinstance(node, ast.FunctionDef) and node.name == meth:
            lines = open(os.path.join(REPO, path)).read().splitlines()
            return node.lineno, lines[node.lineno - 1:node.end_lineno]
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for f in node.body:
                if isinstance(f, ast.FunctionDef) and f.name == meth:
                    lines = open(os.path.join(REPO, path)).read().splitlines()
                    return f.lineno, lines[f.lineno - 1:f.end_lineno]
    raise AssertionError(f"{qual} not found in {path}")


def call_site_table() -> list:
    """The inventory as rows (call site, resource, proof): printed in the PR / report."""
    rows = []
    for path in SCANNED:
        for line, qual, call in scan(path):
            if call.startswith(("shutil.", "os.")):
                continue
            res, proof, _ = CALL_SITES.get(qual, ("?", "?", ()))
            rows.append((f"{path}:{line} {qual}", call, res, proof))
    return rows


def test_g_every_change_is_guarded():
    found = {}
    for path in SCANNED:
        for line, qual, call in scan(path):
            if not call.startswith(("shutil.", "os.")):          # lab_cli's local files: checked at the end
                found.setdefault(qual, []).append((path, line, call))
    undocumented = sorted(set(found) - set(CALL_SITES))
    assert not undocumented, f"destructive/modifying calls without a documented proof: {undocumented}"
    stale = sorted(set(CALL_SITES) - set(found))
    assert not stale, f"documented call sites that no longer exist: {stale}"
    for qual, sites in found.items():
        for path, line, call in sites:
            tokens = CALL_SITES[qual][2]
            if isinstance(tokens, dict):              # per call: {part of the call: tokens}
                tokens = next(v for k, v in tokens.items() if k in call)
            start, src = _function_source(path, qual)
            before = "\n".join(src[:line - start])
            for tok in tokens:
                assert tok in before, f"{path}:{line} {qual} {call}: proof {tok!r} is not checked before the call"
    # the primitives are reached only through documented callers
    for path in SCANNED:
        text = open(os.path.join(REPO, path)).read()
        if path != "src/lib/runner.py":
            continue
        for prim in ("tables.create(", "tables.insert(", "tables.update(", "tables.drop(", "tables.add_columns(",
                     "tables.insert_many("):
            for m in re.finditer(re.escape(prim), text):
                line = text.count("\n", 0, m.start()) + 1
                qual = next((q for ln, q, _ in scan(path) if ln == line), None)
                assert qual in CALL_SITES, f"{path}:{line}: {prim} outside a documented call site"
    # the Git-folder notebooks, notebook_steps and lab_cli make no API change themselves
    for path in SCANNED:
        if path in ("src/lib/runner.py", "src/lib/genie_attach.py"):
            continue
        assert not [s for s in scan(path) if not s[2].startswith(("shutil.", "os."))], (path, scan(path))
    # lab_cli's only side effects: the confirmed `bundle validate/deploy` and its own local files
    cli = scan("src/lib/lab_cli.py")
    assert {(q, c) for _, q, c in cli} == {("install", "shutil.rmtree"), ("main", "shutil.rmtree")}, cli
    src = open(os.path.join(REPO, "src", "lib", "lab_cli.py")).read()
    assert src.count("shutil.rmtree(") == 2 and src.count('os.path.join(root, ".databricks", "bundle", target)') == 2
    assert "run(cmd, cwd=root)" in src and 'confirmer(args)(f"deploy the {target} target as shown above?")' in src


def _sealed_lab(**kinds):
    """A lab runner whose REAL sealed inventory (sealed generation record) proves the fixture deployment."""
    r, w, tables, fs, calls = make()
    unseal_fixture(r)
    for k, v in kinds.items():
        setattr(r._dep, k, v)
    r.generation(r._dep, create=True)
    sealed = fixture_inventory(r._dep)
    r.update_generation(r._dep, lambda rec: rec.__setitem__("bundle_inventory", sealed))
    return r, w, tables, fs, calls


def test_g_tampered_state_naming_another_model_service_deletes_nothing():
    r, w, tables, fs, calls = _sealed_lab()
    assert r.require_sealed("model_services", "cat.lab_s.labtest_chat") == "lab_chat"      # sealed: proven
    # the bundle state is tampered: lab_chat now names an unrelated service in the same lab schema
    r._dep.model_services = {"lab_chat": "cat.lab_s.someone_elses_service"}
    for act in (lambda: r.teardown(apply=False), lambda: r.teardown(apply=True), lambda: r.uninstall()):
        msg = raises(act, R.Unproven)
        assert "someone_elses_service" in msg and "not in the sealed bundle inventory" in msg
    assert not [c for c in calls if c[0] in ("DELETE", "POST", "PUT", "PATCH")]      # nothing deleted or changed
    assert not [c for c in calls if "someone_elses_service" in c[1]]                  # not even read
    cp = {}
    assert "not in the sealed" in raises(lambda: r._destroy("model_service", "cat.lab_s.someone_elses_service", cp,
                                                            None), R.Unproven)
    assert "inference_tables" not in cp and not calls                                # its inference table not queued
    # no seal at all: raw bundle state is never enough
    r2, w2, *_ = make()
    unseal_fixture(r2)
    assert "no sealed bundle inventory" in raises(
        lambda: r2._destroy("model_service", "cat.lab_s.labtest_chat", {}, None), R.Unproven)


def test_g_tampered_state_naming_another_warehouse_deletes_nothing():
    """Even a warehouse with the lab's name and tag is never deleted when the seal doesn't name its ID."""
    r, w, tables, fs, calls = _sealed_lab(sql_warehouses={"lab_warehouse": "whlab"})
    deleted = []
    lookalike = NS(id="whother", name=R.lab_warehouse_name("labtest", "lab"), state=NS(value="RUNNING"),
                   tags=NS(custom_tags=[NS(key=R.LAB_WAREHOUSE_TAG, value="labtest_lab")]))
    w.warehouses = NS(get=lambda i: lookalike, delete=lambda i: deleted.append(i))
    r._dep.sql_warehouses = {"lab_warehouse": "whother"}                            # tampered
    for act in (lambda: r.teardown(apply=True), lambda: r.teardown(apply=False),
                lambda: r._destroy("sql_warehouse", "whother", {}, None)):
        assert "whother" in raises(act, R.Unproven) and not deleted
    # and a job: run and uninstall stop before any job write when the state names an unsealed job
    r._dep.sql_warehouses = {"lab_warehouse": "whlab"}
    r._dep.jobs["lab_audit"] = "99"
    assert "not in the sealed" in raises(lambda: r.own_job("99"), R.Unproven)


def test_g_previous_version_seal_is_never_extended_by_confirmation():
    doc = {"id": "dep-1", "seq": 3, "files": [{"local_path": "src/a.py", "is_notebook": False}]}
    res = {"jobs": {"lab_audit": "2"}, "schemas": {"lab": "cat.s"}, "dashboards": {"lab_results": "d1"}}
    live = R.inventory_from(doc, res)
    legacy = R.project_inventory(live, R.LEGACY_KINDS)                    # what the previous version sealed
    assert "kinds" not in legacy and R.covered_kinds(legacy) == R.LEGACY_KINDS and R.is_legacy_seal(legacy)
    assert R.inventory_sha(legacy) == legacy["sha256"]                    # its checksum still verifies
    st, why = R.inventory_change(legacy, live)
    assert st == "partial_seal" and "unproven until ./lab install redeploys" in why
    assert R.sealed_key("dashboards", "d1", res["dashboards"], legacy) == "lab_results"
    assert "doesn't cover jobs" in raises(lambda: R.sealed_key("jobs", "2", res["jobs"], legacy), R.Unproven)
    assert R.upgrade_unproven(res, legacy) == [("jobs", "lab_audit", "2"), ("schemas", "lab", "cat.s")]
    assert R.upgrade_unproven(res, live) == [] and R.upgrade_unproven(res, None) == []
    other = R.inventory_from(doc, {**res, "dashboards": {"lab_results": "d9"}})
    assert R.inventory_change(legacy, other)[0] == "tampered"            # a real change is never "an upgrade"
    left = [("model_services", "lab_chat", "c.s.x"), ("jobs", "lab_audit", "2"), ("schemas", "lab", "c.s")]
    assert R.without_unproven([("model_service", "c.s.x"), ("dashboard", "d1"), ("runner_tables", "c.s"),
                               ("schema", "c.s"), ("job", "2"), ("bundle_folder", "/r")], left, None) == \
        [("dashboard", "d1")]                                             # and the folder stays: its state is the record


def _legacy_lab(substitute=True):
    """A lab runner whose REAL seal is a previous-version one (dashboard only), and whose bundle state names, as
    lab_chat, an unrelated service (substitute=True)."""
    r, w, tables, fs, calls = make()
    r.fs = fs
    unseal_fixture(r)
    r._dep.dashboards = {"lab_results": "d1"}
    r.generation(r._dep, create=True)
    legacy = R.project_inventory(fixture_inventory(r._dep), R.LEGACY_KINDS)
    r.update_generation(r._dep, lambda rec: rec.__setitem__("bundle_inventory", legacy))
    if substitute:
        r._dep.model_services = {"lab_chat": "cat.lab_s.someone_elses_service"}
    trashed, job_writes = [], []
    w.lakeview = NS(get=lambda i: NS(lifecycle_state=NS(value="ACTIVE" if not trashed else "TRASHED"),
                                     parent_path=ROOT[len("/Workspace"):] + "/resources"),
                    trash=lambda i: trashed.append(i))
    w.jobs.delete = w.jobs.update = w.jobs.run_now = lambda *a, **k: job_writes.append((a, k))
    return r, w, calls, trashed, job_writes


def test_g_legacy_seal_substituted_service_is_never_sealed_or_deleted():
    r, w, calls, trashed, job_writes = _legacy_lab()
    sha = "0" * 64
    # 1. no confirmation can seal it: the reseal path of `run` refuses under a previous-version seal
    assert "previous version" in raises(lambda: r.reseal_inventory(r._dep, "confirmed", confirmed_sha=sha), R.Unproven)
    assert R.is_legacy_seal(r.generation_record(r._dep)["bundle_inventory"])       # nothing was sealed
    # 2. run stops: every job is unproven
    assert "previous version" in raises(lambda: r.own_job(r._dep.jobs["lab_audit"]), R.Unproven)
    # 3. uninstall: removes only what the old seal proves (the dashboard), leaves the rest for manual review
    msg = raises(lambda: r.teardown(apply=True), R.Unproven)
    assert "left these for manual review" in msg and "someone_elses_service" in msg and "Redeploy to upgrade" in msg
    assert trashed == ["d1"]                                                       # proven by the old seal
    assert not [c for c in calls if c[0] in ("DELETE", "POST", "PUT", "PATCH")]   # service untouched, not read
    assert not [c for c in calls if "someone_elses_service" in c[1]] and not job_writes
    cps = [R.unseal(v, "cp") for k, v in r.fs.files.items() if "teardown-checkpoint" in k]
    assert cps and all(not cp.get("complete") for cp in cps)                      # resumable, not complete
    assert all(("bundle_folder", ROOT) not in [tuple(x) for x in cp["bundle_resources"]] for cp in cps)
    assert all(any("someone_elses_service" in x for x in map(str, cp["left_for_manual_review"])) for cp in cps)
    # 4. the plan lists them, proposes no seal and doesn't run the (unproven) teardown job
    r2, *_ = _legacy_lab()
    plan = r2.teardown(apply=False)
    assert "someone_elses_service" in json.dumps(plan["left_for_manual_review"])
    assert "proposed_inventory_sha" not in plan and "not run" in str(plan.get("lab_teardown"))
    # 5. ./lab install's own verified deploy is the one way to extend the seal (by_install)
    r3, *_ = _legacy_lab(substitute=False)
    r3.proposed_inventory = lambda dep: {"state": "partial_seal", "detail": "", "live": fixture_inventory(dep),
                                         "delta": [], "refused": [], "sha256": fixture_inventory(dep)["sha256"]}
    import runner as _R
    orig = _R.source_mismatches
    _R.source_mismatches = lambda *a, **k: []
    try:
        r3.reseal_inventory(r3._dep, "./lab install", confirmed_sha=fixture_inventory(r3._dep)["sha256"],
                            by_install=True)
    finally:
        _R.source_mismatches = orig
    sealed = r3.generation_record(r3._dep)["bundle_inventory"]
    assert not R.is_legacy_seal(sealed) and r3.require_sealed("model_services", "cat.lab_s.labtest_chat")


def test_g_identities_and_files_need_this_runs_proof():
    r, w, *_ = make()
    patched = []
    w.service_principals = NS(patch=lambda *a, **k: patched.append(a))
    assert "not proven" in raises(lambda: r._ensure_entitlements("501", "x"), R.Unproven) and not patched
    assert "not proven" in raises(lambda: r._add_member("601", "501", "g", "sp"), R.Unproven)
    assert "not proven" in raises(lambda: r._grant_sp_user("app-1", "sp"), R.Unproven)
    r.prove_identity("service_principal", "501", "created by this run (receipt)")
    assert r.require_identity("service_principal", "501")
    assert "refusing to write" in raises(lambda: r.require_record_path("/Workspace/Users/someone/elsewhere/x.json"),
                                         R.Unproven)
    assert "refusing to write" in raises(lambda: r.require_record_path(ROOT + "/runner/../files/x.py"), R.Unproven)
    r.require_record_path(ROOT + "/runner/generation.json")
    r.require_record_path("/Workspace/Users/someone/" + R.EXPORT_DIR + "/e.csv")
    st = R.IdentityStore(r, r._dep, "b", "gen")
    for act in (lambda: st.add_receipt("group", "x", "n", "1", "", {}), lambda: st.drop(),
                lambda: st.set_binding("group", "x", "n", "1", "", "created")):
        assert "not verified by this run" in raises(act, R.Unproven)


def test_g_call_site_table_is_complete():
    rows = call_site_table()
    assert rows and all(res != "?" for _, _, res, _ in rows)
    assert len({r[0] for r in rows}) == len(rows)
    print("\n".join(f"{a} | {b} | {c} | {d}" for a, b, c, d in rows)) if os.environ.get("LAB_PRINT_SITES") else None


# ---------------------------------------------------------------------------------------------- 3. inference table
def _inference_lab():
    r, w, tables, fs, calls = make()
    r.generation(r._dep, create=True)
    full = r.inference_table_full()
    assert full == "cat.lab_s.labtest_chat_payload"
    return r, tables, full


def test_g_inference_table_dropped_only_with_its_recorded_id():
    r, tables, full = _inference_lab()
    r.record_inference_absence(r._dep)                                      # before any request: absent
    rec = r.generation_record(r._dep)["inference_table"]
    assert rec == {**rec, "table": full, "absent_before": True, "table_id": None}
    r.seal_inference_table(r._dep)                                         # not there yet: nothing recorded
    assert r.generation_record(r._dep)["inference_table"]["table_id"] is None
    tables.t[full] = {"rows": [], "props": {}, "id": "inf-1", "owner": "someone"}
    r.seal_inference_table(r._dep)                                         # appears: its ID is recorded, once
    tables.t[full]["id"] = "inf-2"
    r.seal_inference_table(r._dep)
    assert r.generation_record(r._dep)["inference_table"]["table_id"] == "inf-1"   # never overwritten
    cp = {"deployment": r._dep.as_dict(), "inference_table": r.generation_record(r._dep)["inference_table"]}
    # replaced since (another ID now): kept, manual review, nothing dropped
    assert "kept for manual review" in raises(lambda: r._drop_inference_table(cp)) and full in tables.t
    tables.t[full]["id"] = "inf-1"
    r._drop_inference_table(cp)                                            # exact ID: dropped
    assert full not in tables.t
    r._drop_inference_table(cp)                                            # already gone: fine


def test_g_inference_table_that_existed_before_or_has_no_record_is_kept():
    r, tables, full = _inference_lab()
    tables.t[full] = {"rows": [], "props": {}, "id": "foreign", "owner": "someone"}
    r.record_inference_absence(r._dep)                                      # it existed before the first run
    r.seal_inference_table(r._dep)
    rec = r.generation_record(r._dep)["inference_table"]
    assert rec["absent_before"] is False and rec["table_id"] is None
    for cp in ({"inference_table": rec}, {"inference_table": None}, {}):  # existed before / earlier version / none
        cp["deployment"] = r._dep.as_dict()
        assert "kept for manual review" in raises(lambda: r._drop_inference_table(cp)) and full in tables.t
    # and the model service step no longer queues anything from the service's live configuration
    src = open(os.path.join(REPO, "src", "lib", "runner.py")).read()
    body = src.split("    def _destroy_model_service(", 1)[1].split("\n    def ", 1)[0]
    assert "inference_tables" not in body and "table_name_prefix" not in body


OWN_SVC, OWN_INF, OWN_SCH = "cat.lab_s.labtest_chat", "cat.lab_s.labtest_chat_payload", "cat.lab_s"
OWN_T0 = 1765000000000                                                           # the service's create_time (epoch ms)


def _svc(**over):
    svc = {"name": OWN_SVC, "create_time": "2025-12-06T05:46:40.000Z",
           "config": {"inference_table": {"table": f"tables/{OWN_INF}", "table_name_prefix": "labtest_chat"}}}
    svc.update(over)
    return svc


def _info(**over):
    info = dict(full_name=OWN_INF, catalog_name="cat", schema_name="lab_s", table_id="inf-1", owner="someone",
                created_at=OWN_T0 + 5)
    info.update(over)
    return NS(**info)


def test_g_inference_ownership_decision_all_conditions():
    dec = lambda svc=None, info=None, deployer="someone", start=None: R.inference_ownership_decision(  # noqa: E731
        OWN_INF, OWN_SVC, OWN_SCH, deployer, _svc() if svc is None else svc, _info() if info is None else info, start)
    action, why = dec()
    assert action == "drop" and "create_time" in why and "someone" in why
    assert dec(info=_info(created_at=OWN_T0))[0] == "drop"                                 # same millisecond: not earlier
    assert dec(svc=_svc(name=f"model-services/{OWN_SVC}"))[0] == "drop"                   # resource-name form
    failing = {
        "(a) another service": dict(svc=_svc(name="cat.lab_s.someone_elses")),
        "(a) no live ID": dict(svc=_svc(name=None)),
        "(b) config names another table": dict(svc=_svc(config={"inference_table": {"table": "tables/cat.lab_s.x"}})),
        "(b) inference table deleted": dict(svc=_svc(config={"inference_table": {"table": f"tables/{OWN_INF}",
                                                                                   "is_deleted": True}})),
        "(b) no inference-table config": dict(svc=_svc(config={})),
        "(b) live table is another": dict(info=_info(full_name="cat.lab_s.other")),
        "(c) other schema": dict(info=_info(schema_name="elsewhere")),
        "(d) other owner": dict(info=_info(owner="another_admin")),
        "(d) no deployer recorded": dict(deployer=None),
        "(e) created before the service": dict(info=_info(created_at=OWN_T0 - 1)),
        "(e) table time unreadable": dict(info=_info(created_at=None)),
        "(e) no table ID": dict(info=_info(table_id=None)),
    }
    for case, kw in failing.items():
        assert dec(**kw)[0] == "manual", case
    # (c) the expected table outside the sealed schema
    assert R.inference_ownership_decision(OWN_INF, OWN_SVC, "cat.other", "someone", _svc(), _info())[0] == "manual"
    # the service exposes no create_time: the generation start instead (said in the proof); none: manual
    nots = _svc(create_time=None)
    action, why = dec(svc=nots, start="2025-12-06 05:46:40.000000+00:00")
    assert action == "drop" and "generation start" in why
    assert dec(svc=nots, start="2025-12-06 05:46:41+00:00")[0] == "manual"            # table older than the start
    assert dec(svc=nots)[0] == "manual" and dec(svc=nots, start="2025-12-06 05:46:40")[0] == "manual"   # no zone
    assert R.epoch_ms("2025-12-06T05:46:40.123456789Z") == OWN_T0 + 123 and R.epoch_ms(str(OWN_T0)) == OWN_T0


def _ownership_lab(svc=None, info=None, recorded=None):
    """The uninstall with fakes: the sealed lab, its live service (GET until deleted) and the live inference table."""
    from testsupport_fakes import NotFound
    r, w, tables, fs, calls = _sealed_lab()
    tables.t[OWN_INF] = {"rows": [], "props": {}, "id": "inf-1", "owner": "someone"}
    live = {"svc": True}
    reads = {"svc": svc or _svc(), "info": info or _info()}

    def get_table(full):
        if full not in tables.t:
            raise NotFound(full)
        if callable(reads["info"]):
            return reads["info"]()
        return reads["info"] if full == OWN_INF else NS(table_id=tables.t[full]["id"], owner=tables.t[full]["owner"])

    def api(method, path, query=None, body=None):
        if path.endswith(f"/model-services/{OWN_SVC}"):
            if method == "DELETE":
                live["svc"] = False
                return {}
            if not live["svc"]:
                raise NotFound(OWN_SVC)
            return reads["svc"]() if callable(reads["svc"]) else reads["svc"]
        return {}
    w.tables.get, r.api = get_table, api
    saved = []
    r.save_checkpoint = lambda cp, dep, root_too=True: saved.append(json.loads(json.dumps(cp, default=str)))
    gen = r.generation_record(r._dep)
    cp = {"deployment": r._dep.as_dict(), "bundle_inventory": gen["bundle_inventory"],
          "generation_origin": {"by": gen["created_by"], "at": gen["created_at"]},
          "inference_table": recorded or {"table": OWN_INF, "absent_before": False, "table_id": None}}
    tables.t["cat.lab_s.lab_runner_steps"] = {"rows": [], "props": {R.KIND_PROP: "steps"}, "id": "s", "owner": "x"}
    st = NS(full={"receipts": "cat.lab_s.lab_identity_receipts"}, drop=lambda: None)
    return r, tables, cp, saved, live, reads, st


def test_g_uninstall_drops_the_inference_table_on_the_ownership_proof():
    r, tables, cp, saved, live, _, st = _ownership_lab()
    r._destroy("model_service", OWN_SVC, cp, st)
    assert OWN_INF not in tables.t and ("drop", OWN_INF) in tables.ops and not live["svc"]   # table dropped, then the service
    assert cp["inference_table_proof"]["path"] == "ownership" and cp["inference_table_proof"]["table_id"] == "inf-1"
    assert saved and saved[-1]["inference_table_proof"]["path"] == "ownership"        # recorded before the drop
    r._destroy("runner_tables", OWN_SCH, cp, st)                                          # already gone: nothing left
    assert not cp.get("left_for_manual_review")


def test_g_inference_table_kept_when_any_ownership_condition_fails_or_is_unreadable():
    from testsupport_fakes import PermissionDenied
    cases = {"(a)": dict(svc=_svc(name="cat.lab_s.other")),
             "(b)": dict(svc=_svc(config={"inference_table": {"table": "tables/cat.lab_s.x"}})),
             "(c)": dict(info=_info(schema_name="elsewhere")),
             "(d)": dict(info=_info(owner="another_admin")),
             "(e)": dict(info=_info(created_at=OWN_T0 - 1)),
             "unreadable table": dict(info=lambda: (_ for _ in ()).throw(PermissionDenied("denied")))}
    for case, kw in cases.items():
        r, tables, cp, saved, live, _, st = _ownership_lab(**kw)
        r._destroy("model_service", OWN_SVC, cp, st)
        assert OWN_INF in tables.t and ("drop", OWN_INF) not in tables.ops, case              # kept
        assert cp["inference_table_proof"]["path"] is None and cp["inference_table_proof"]["kept"], case
        r._destroy("runner_tables", OWN_SCH, cp, st)                                     # left for manual review
        assert cp["left_for_manual_review"] == [["tables", "inference_table", OWN_INF]], case
        assert "ownership not proven" in cp["left_reasons"][OWN_INF] and OWN_INF in tables.t, case
    # the service unreadable right before the drop (its first read worked): kept too
    r, tables, cp, saved, live, reads, st = _ownership_lab()
    first = iter([_svc()])
    reads["svc"] = lambda: next(first, None) or (_ for _ in ()).throw(PermissionDenied("denied"))
    r._destroy("model_service", OWN_SVC, cp, st)
    assert OWN_INF in tables.t and "unreadable" in cp["inference_table_proof"]["kept"]
    # the service already gone (a resumed uninstall): no live proof, so only the recorded ID could drop it
    r, tables, cp, saved, live, _, st = _ownership_lab()
    live["svc"] = False
    r._destroy("model_service", OWN_SVC, cp, st)
    r._destroy("runner_tables", OWN_SCH, cp, st)
    assert OWN_INF in tables.t and cp["left_for_manual_review"] == [["tables", "inference_table", OWN_INF]]


def test_g_inference_table_replaced_or_reowned_between_decision_and_drop_is_kept():
    """The decision proves one table; the DROP re-reads it right before and requires the same table ID and owner."""
    from testsupport_fakes import PermissionDenied
    swaps = {"replaced": lambda i: _info(table_id="inf-2"), "owner changed": lambda i: _info(owner="another_admin"),
             "moved schema": lambda i: _info(schema_name="elsewhere"),
             "unreadable": lambda i: (_ for _ in ()).throw(PermissionDenied("denied"))}
    for case, swap in swaps.items():
        r, tables, cp, saved, live, reads, st = _ownership_lab()
        n = {"reads": 0}

        def info(swap=swap):                         # the decision's read, then the recheck's
            n["reads"] += 1
            return _info() if n["reads"] == 1 else swap(n)
        reads["info"] = info
        r._destroy("model_service", OWN_SVC, cp, st)
        assert OWN_INF in tables.t and ("drop", OWN_INF) not in tables.ops, case
        kept = cp["inference_table_proof"]
        assert kept["path"] is None and kept["decided"]["table_id"] == "inf-1" and kept["decided"]["owner"], case
        r._destroy("runner_tables", OWN_SCH, cp, st)
        assert OWN_INF in tables.t and cp["left_for_manual_review"] == [["tables", "inference_table", OWN_INF]], case
    # the recorded-ID path: replaced between its decision and the drop -> kept, manual review
    r, tables, cp, saved, live, reads, st = _ownership_lab(
        recorded={"table": OWN_INF, "absent_before": True, "table_id": "inf-1"})
    n = {"reads": 0}

    def get(full, orig=r.w.tables.get):
        if full == OWN_INF:
            n["reads"] += 1
            return NS(table_id="inf-1" if n["reads"] == 1 else "inf-2", owner="someone")
        return orig(full)
    r.w.tables.get = get
    r._destroy("runner_tables", OWN_SCH, cp, st)
    assert OWN_INF in tables.t and cp["left_for_manual_review"] == [["tables", "inference_table", OWN_INF]]
    assert "not the decided inf-1" in cp["left_reasons"][OWN_INF]
    assert R.inference_drop_recheck(OWN_INF, OWN_SCH, {"table_id": "inf-1", "owner": "Someone"}, _info()) is None
    assert R.inference_drop_recheck(OWN_INF, OWN_SCH, {}, _info())                      # nothing decided: no drop


def test_g_inference_ownership_names_owners_and_timestamps():
    dec = lambda table=OWN_INF, svc=None, info=None, deployer="someone", start=None: (  # noqa: E731
        R.inference_ownership_decision(table, OWN_SVC, OWN_SCH, deployer, _svc() if svc is None else svc,
                                       _info() if info is None else info, start))
    # backticked / case variants of the same UC names and owners: still the same table
    assert dec(svc=_svc(config={"inference_table": {"table": "tables/`cat`.`LAB_S`.`LabTest_Chat_Payload`"}}))[0] == "drop"
    assert dec(info=_info(full_name="CAT.lab_s.LABTEST_chat_payload", catalog_name="Cat", schema_name="LAB_S"))[0] == "drop"
    assert dec(table="`cat`.`lab_s`.`labtest_chat_payload`")[0] == "drop"
    assert dec(svc=_svc(name="CAT.LAB_S.labtest_chat"))[0] == "drop"
    assert dec(info=_info(owner="SomeOne"))[0] == "drop" and dec(deployer="SOMEONE")[0] == "drop"
    assert dec(info=_info(owner="someone_else"))[0] == "manual" and dec(info=_info(owner=""))[0] == "manual"
    # malformed timestamps: manual review, never an exception
    for bad in ("2025-13-45T00:00:00Z", "not a time", "2025-12-06T05:46:40", float("nan"), float("inf"), [1]):
        assert R.epoch_ms(bad) is None, bad
        assert dec(svc=_svc(create_time=bad))[0] == "manual", bad                    # present, unreadable: no fallback
        assert dec(info=_info(created_at=bad))[0] == "manual", bad
    # present but unreadable never falls back to the generation start; missing (absent / null / empty) does
    assert dec(svc=_svc(create_time="garbage"), start="2025-12-06 05:46:40+00:00")[0] == "manual"
    for missing in (None, ""):
        action, why = dec(svc=_svc(create_time=missing), start="2025-12-06 05:46:40+00:00")
        assert action == "drop" and "generation start" in why
    nokey = _svc()
    nokey.pop("create_time")
    assert dec(svc=nokey, start="2025-12-06 05:46:40+00:00")[0] == "drop"
    assert dec(svc=nokey, start="malformed")[0] == "manual"


def test_g_recorded_inference_id_is_still_the_preferred_proof():
    rec = {"table": OWN_INF, "absent_before": True, "table_id": "inf-1"}
    r, tables, cp, saved, live, _, st = _ownership_lab(recorded=dict(rec))
    r._destroy("model_service", OWN_SVC, cp, st)                    # recorded ID: the service step doesn't decide it
    assert OWN_INF in tables.t and "inference_table_proof" not in cp and not live["svc"]
    r._destroy("runner_tables", OWN_SCH, cp, st)
    assert OWN_INF not in tables.t and cp["inference_table_proof"]["path"] == "recorded_id"
    # a recorded ID that no longer matches is never overridden by the ownership proof (all its conditions hold)
    r, tables, cp, saved, live, _, st = _ownership_lab(recorded=dict(rec, table_id="inf-old"))
    r._destroy("model_service", OWN_SVC, cp, st)
    r._destroy("runner_tables", OWN_SCH, cp, st)
    assert OWN_INF in tables.t and cp["left_for_manual_review"] == [["tables", "inference_table", OWN_INF]]
    assert "differs from the sealed inf-old" in cp["left_reasons"][OWN_INF]


# ---------------------------------------------------------------------------------------------- 2. manifest UC IDs
class _ManifestSpark:
    """Just enough Spark for checks.Manifest: one lab_manifest table in memory."""

    def __init__(self):
        self.rows = []

    def sql(self, stmt, args=None):
        a = args or {}
        s = " ".join(stmt.split())
        if s.startswith("CREATE TABLE IF NOT EXISTS"):
            return None
        if s.startswith("SELECT 1"):
            n = sum(1 for r in self.rows if r["kind"] == a["k"] and r["object_id"] == a["o"])
            return NS(count=lambda: n)
        if s.startswith("INSERT"):
            self.rows.append({"kind": a["k"], "object_id": a["o"], "detail": a["d"], "created_by": a["s"],
                              "run_id": a["r"]})
        elif s.startswith("UPDATE"):
            for r in self.rows:
                if r["kind"] == a["k"] and r["object_id"] == a["o"]:
                    r["detail"] = a["d"]
        elif s.startswith("DELETE"):
            self.rows = [r for r in self.rows if not (r["kind"] == a["k"] and r["object_id"] == a["o"])]
        return None

    def table(self, name):
        return NS(collect=lambda: [NS(asDict=lambda r=r: dict(r)) for r in self.rows])


def _uc(ids: dict):
    """w with tables / functions / policies .get returning the IDs in `ids` ({object: id}); absent: NotFound."""
    from testsupport_fakes import NotFound

    def get(key, field):
        if key not in ids:
            raise NotFound(f"{key} does not exist")
        return NS(**{field: ids[key]})
    return NS(tables=NS(get=lambda full: get(full, "table_id")),
              functions=NS(get=lambda full: get(full, "function_id")),
              policies=NS(get_policy=lambda t, sch, p: get(f"{sch}:{p}", "id")))


def test_g_manifest_records_the_uc_id_at_creation():
    import checks as C
    spark, ids = _ManifestSpark(), {"c.s.t": "t1", "c.s.f": "f1", "c.s:pol": "p1"}
    man = C.Manifest(spark, "c", "s", "setup", "run-1")
    w = _uc(ids)
    assert man.record_uc("table", "c.s.t", w, replaced_now=False) == "t1"
    man.record_uc("function", "c.s.f", w, replaced_now=True)
    man.record_uc("policy", "c.s:pol", w, replaced_now=True)
    det = {r["object_id"]: C.manifest_detail(r["detail"])["uc_id"] for r in spark.rows}
    assert det == {"c.s.t": "t1", "c.s.f": "f1", "c.s:pol": "p1"}
    ids["c.s.t"] = "t2"                                        # replaced by someone else; this run used IF NOT EXISTS
    man.record_uc("table", "c.s.t", w, replaced_now=False)
    assert C.manifest_detail(spark.rows[0]["detail"])["uc_id"] == "t1"       # the record is never moved to it
    man.record_uc("table", "c.s.t", w, replaced_now=True)                    # this run's CREATE OR REPLACE: moved
    assert C.manifest_detail(spark.rows[0]["detail"])["uc_id"] == "t2"
    spark.rows.append({"kind": "table", "object_id": "c.s.old", "detail": "{}", "created_by": "x", "run_id": "0"})
    ids["c.s.old"] = "o1"
    man.record_uc("table", "c.s.old", w, replaced_now=False)                 # an older row without ID stays without
    assert "uc_id" not in C.manifest_detail(spark.rows[-1]["detail"])
    del ids["c.s.f"]
    assert "isn't visible" in raises(lambda: man.record_uc("function", "c.s.f", w, True), RuntimeError)


def test_g_uc_drop_decision():
    import checks as C
    d = json.dumps({"uc_id": "t1"})
    assert C.uc_drop_decision(d, "t1")[0] == "drop"
    assert C.uc_drop_decision(d, None)[0] == "gone"
    assert C.uc_drop_decision(d, "t2") == ("manual", "replaced since the lab recorded it (ID t1, now t2): not dropped, "
                                                     "manual review")
    assert "older setup" in C.uc_drop_decision("{}", "t1")[1] and C.uc_drop_decision("not json", "t1")[0] == "manual"
    assert C.uc_object_id(_uc({}), "table", "c.s.gone") is None
    assert C.uc_object_id(_uc({"c.s:p": "p9"}), "policy", "c.s:p") == "p9"


def _notebook_function(nb: str, fn: str, env: dict):
    """Run one top-level function of a job notebook (its exact source) in `env`."""
    src = open(os.path.join(REPO, "src", "notebooks", nb)).read()
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == fn)
    exec(compile(ast.get_source_segment(src, node), nb, "exec"), env)
    return env[fn]



def test_g_lab_connection_only_creates_after_structured_get_not_found():
    import checks as C

    full = "cat.lab_tools.conn"

    def http_error(status):
        error = RuntimeError("connection request failed")
        error.response = NS(status_code=status)
        return error

    # GET text is never absence evidence; even a structured PATCH 404 must propagate.
    cases = [("GET", RuntimeError(text), True, None)
             for text in ("not found", "404", "does not exist", "RESOURCE_DOES_NOT_EXIST")]
    cases += [("GET", http_error(403), True, None),
              ("GET", http_error(404), True, ["GET", "POST", "GET"]),
              ("PATCH", http_error(404), True, None),
              ("PATCH", RuntimeError("not found: 404"), True, None),
              (None, None, False, ["GET"]),
              (None, None, True, ["GET", "PATCH"])]
    for fail_method, error, owned, expected in cases:
        calls, recorded = [], []

        def do(method, path, **kwargs):
            calls.append(method)
            if method == fail_method and len(calls) <= 2:
                raise error
            return {"full_name": full, "comment": "old comment"}

        env = {"w": NS(api_client=NS(do=do)), "UCAPI": "/api/2.1/unity-catalog", "C": "cat", "S": "lab",
               "is_not_found": C.is_not_found,
               "man": NS(proven=lambda *args: owned, record_created=lambda *args: recorded.append(args))}
        connection = _notebook_function("17_genai_setup.py", "lab_connection", env)
        if expected is None:
            try:
                connection("conn", "new comment")
            except RuntimeError as caught:
                assert caught is error
            else:
                raise AssertionError("expected the original connection failure")
            assert calls == (["GET", "PATCH"] if fail_method == "PATCH" else ["GET"])
            assert not recorded
        else:
            assert connection("conn", "new comment") == (full, owned)
            assert calls == expected
            assert recorded == ([("connection", full)] if "POST" in expected else [])


def test_g_teardown_notebook_drops_only_objects_with_their_recorded_id():
    import checks as C
    ids = {"c.s.t": "t1", "c.s.f": "f1", "c.s:pol": "p1"}
    steps, kept = [], []
    env = {"w": _uc(ids), "uc_object_id": C.uc_object_id, "uc_drop_decision": C.uc_drop_decision,
           "first_line": C.first_line, "kept_uc": kept, "step": lambda what, fn: steps.append(what)}
    drop_owned = _notebook_function("99_teardown.py", "drop_owned", env)
    row = lambda oid, uc: {"object_id": oid, "detail": json.dumps({"uc_id": uc} if uc else {})}
    drop_owned("table", row("c.s.t", "t1"), lambda: None)               # normal path: removed
    drop_owned("function", row("c.s.f", "f1"), lambda: None)
    drop_owned("policy", row("c.s:pol", "p1"), lambda: None)
    assert len(steps) == 3 and not kept
    steps.clear()
    ids.update({"c.s.t": "t2", "c.s.f": "f2", "c.s:pol": "p2"})         # replaced since the manifest recorded them
    for kind, oid, uc in (("table", "c.s.t", "t1"), ("function", "c.s.f", "f1"), ("policy", "c.s:pol", "p1")):
        drop_owned(kind, row(oid, uc), lambda: None)
    drop_owned("table", row("c.s.t", None), lambda: None)               # an older setup's row without an ID
    assert not steps and len(kept) == 4 and all("not dropped" in k for k in kept)
    kept.clear()
    del ids["c.s.t"]
    drop_owned("table", row("c.s.t", "t1"), lambda: None)               # already gone: nothing, nothing kept
    assert not steps and not kept
    # the notebook keeps the manifest and fails (resumable) when anything was kept; its drops all go through drop_owned
    src = open(os.path.join(REPO, "src", "notebooks", "99_teardown.py")).read()
    assert src.index("if not DRY and kept_uc:") < src.index('drop_owned("table", man_row')
    for stmt in ("DROP POLICY", "DROP FUNCTION", "DROP TABLE {q(c)}.{q(s_)}.{q(tb)}", "DROP TABLE {MAN}"):
        line = next(ln for ln in src.splitlines() if stmt in ln and not ln.lstrip().startswith("#"))
        assert "drop_owned(" in line, line


def test_g_teardown_notebook_index_and_experiment_need_creation_proof():
    import checks as C
    from testsupport_fakes import NotFound
    live = {"idx": NS(endpoint_name="ep", delta_sync_index_spec=NS(source_table="c.s.notes"))}
    w = NS(vector_search_indexes=NS(get_index=lambda n: live[n] if n in live else (_ for _ in ()).throw(NotFound(n))),
           experiments=NS(get_experiment=lambda i: NS(experiment=NS(name="/Users/u/lab_exp"))))
    env = {"w": w, "json": json, "has_proof": C.has_proof, "is_not_found": C.is_not_found, "first_line": C.first_line}
    vs_owned = _notebook_function("99_teardown.py", "vs_index_owned", env)
    exp_owned = _notebook_function("99_teardown.py", "experiment_owned", env)
    proof = {"confirmed_absent_before": True}
    ok_row = {"object_id": "idx", "detail": json.dumps({**proof, "endpoint": "ep", "source_table": "c.s.notes"})}
    assert vs_owned(ok_row) is None
    for d in ({"endpoint": "ep", "source_table": "c.s.notes"},                     # an older setup / adopted
              {**proof, "endpoint": "other", "source_table": "c.s.notes"}):         # moved to another endpoint
        assert vs_owned({"object_id": "idx", "detail": json.dumps(d)}) not in (None, "gone")
    assert vs_owned({"object_id": "nope", "detail": ok_row["detail"]}) == "gone"
    assert exp_owned({"object_id": "1", "detail": json.dumps({**proof, "path": "/Users/u/lab_exp"})}) is None
    assert exp_owned({"object_id": "1", "detail": json.dumps({"path": "/Users/u/lab_exp", "adopted_from": "x"})})
    assert exp_owned({"object_id": "1", "detail": json.dumps({**proof, "path": "/Users/u/other"})})


# ---------------------------------------------------------------------------------------------- notebook call sites
NB_SQL = re.compile(r"^\s*(DROP|REVOKE|DELETE|TRUNCATE|ALTER\b[\s\S]*?\b(SET|UNSET|DROP)\b)", re.I)
NB_SDK = {"delete", "trash", "delete_index", "delete_tag_policy", "trash_space", "delete_experiment", "delete_endpoint"}
# helpers that carry the proof themselves (their bodies are checked below): a call inside them is guarded
NB_GUARDS = {"drop_owned": ("99_teardown.py", "uc_drop_decision(", "step("),
             "attempt": ("30_persona_probe.py", "create()", "delete()"),
             "guarded_sql_write": ("src/lib/checks.py", "verify_sealed_table_id(", "spark.sql(")}
# every other destructive / modifying notebook call: (file, text on its line) -> (proof, tokens checked within the
# 40 lines before it, up to the end of its statement)
NOTEBOOK_SITES = {
    ("10_uc_policies.py", "ALTER COLUMN nric SET MASK"): ("the lab's sandbox table, (re)created in this suite; its "
                                                         "mask function created just above", ("MASK_FN",)),
    ("10_uc_policies.py", "ALTER COLUMN patient_name SET MASK"): ("as above", ("MASK_FN",)),
    ("10_uc_policies.py", "SET ROW FILTER"): ("the lab's sandbox table; its filter function created just above",
                                              ("FILTER_FN",)),
    ("10_uc_policies.py", "sg_identifiers_simulated ALTER COLUMN nric SET TAGS"): (
        "the simulated table this run just created (CREATE OR REPLACE)", ('run("sg_sim_table"',)),
    ("10_uc_policies.py", "DELETE FROM {T}.lab_manifest WHERE kind = 'catalog_grant'"): (
        "its own manifest: only adopted (unproven) claims, never an object", ("adopted_from",)),
    ("10_uc_policies.py", "REVOKE SELECT, MODIFY ON TABLE {T}.test_results"): (
        "least privilege on the lab's own results table, for the lab's persona groups only", ("PERSONA_GROUP",)),
    ("10_uc_policies.py", "REVOKE MODIFY ON TABLE {T}.test_results_{other}"): ("as above", ("PERSONA_GROUP",)),
    ("10_uc_policies.py", "REVOKE MODIFY ON TABLE {T}.probe_log_{other}"): ("as above", ("PERSONA_GROUP",)),
    ("15_masked_notes.py", "REVOKE SELECT ON TABLE {T}.clinical_notes_masked"): (
        "the lab's own masked table: SELECT of the groups the lab grants, when validation failed",
        ("elif spark.catalog.tableExists",)),
    ("15_masked_notes.py", "DROP TABLE {CAND}"): ("this run's candidate, only while its UC ID is the one recorded "
                                                  "at its creation", ("== CAND_ID",)),
    ("16_genie_agent.py", 'w.permissions.update("genie", space_id'): (
        "CAN RUN for the lab groups on the space this run created, or a recorded space with creation provenance "
        "(genie_space_owned)", ("genie_space_owned(",)),
    ("17_genai_setup.py", "DELETE FROM {T}.lab_manifest WHERE kind = 'acl_entry'"): (
        "its own manifest: only adopted (unproven) claims", ("adopted_from",)),
    ("17_genai_setup.py", "ALTER TABLE {T}.clinical_notes_masked SET TBLPROPERTIES"): (
        "the lab's validated masked table (UC ID in the manifest)", ("clinical_notes_masked",)),
    ("17_genai_setup.py", 'lambda entries: w.permissions.update("genie", sid'): (
        "new disposable agent; ACL entries absent before and recorded after", ('man.proven("attach_agent", sid)', 'add_acl_entries("genie", sid')),
    ("17_genai_setup.py", 'w.permissions.update("vector-search-endpoints"'): (
        "only entries absent before, each recorded with before/after proof (add_acl_entries)", ("add_acl_entries(",)),
    ("99_teardown.py", "w.genie.trash_space"): ("creation-proof row + lab title/description (genie_space_owned)",
                                                ("genie_space_owned(",)),
    ("99_teardown.py", "w.vector_search_indexes.delete_index"): (
        "creation-proof row + the recorded endpoint and source table", ("vs_index_owned(it)",)),
    ("99_teardown.py", "w.experiments.delete_experiment"): ("creation-proof row + the recorded path (immutable ID)",
                                                            ("experiment_owned(it)",)),
    ("99_teardown.py", "w.serving_endpoints.delete"): ("creation-proof row + the recorded endpoint ID (B-18)",
                                                       ("model_endpoint_owned(it)",)),
    ("99_teardown.py", 'api("DELETE", f"/api/2.0/serving-endpoints/{n}"'): (
        "a persona probe object: probe name pattern, logged by the probe, verified 404 after", ("PROBE_RE.fullmatch(nm)",)),
    ("99_teardown.py", 'api("PATCH", f"{UC}/permissions/connection/{c}"'): (
        "a connection grant recorded with before/after proof", ("if not proven(it):",)),
    ("99_teardown.py", 'api("DELETE", f"{UC}/connections/{i}")'): ("a connection with creation proof",
                                                                    ("if not proven(it):",)),
    ("99_teardown.py", "w.permissions.set(obj_type, obj_id, access_control_list=keep)"): (
        "exactly the recorded (group, level) entries; every other direct entry is kept", ("Remove exactly the recorded",)),
    ("99_teardown.py", "REVOKE USE CATALOG ON CATALOG"): ("a catalog grant recorded with before/after proof",
                                                          ("if proven(x)",)),
    ("99_teardown.py", "w.tag_policies.delete_tag_policy"): ("a governed tag with creation proof, only when enabled",
                                                             ('if not has_proof(it.get("detail")):',)),
    ("99_teardown.py", "DROP TABLE {'.'.join(q(x) for x in table.split('.'))}"): (
        "protected results tables: exact sealed UC table ID (drop_sealed_tables)", ("protected_table_decisions(",)),
}


def _nb_lit(n):
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return n.value
    if isinstance(n, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in n.values)
    return None


def notebook_sites(path: str) -> list:
    """[(line, call, guarded-by)] of every destructive / modifying call in a job notebook: SQL it executes (spark.sql,
    run, guarded_sql_write), SDK deletes / trashes / ACL changes, REST DELETE / PATCH / PUT."""
    tree = ast.parse(open(path).read())
    out = []

    def visit(node, guard):
        for ch in ast.iter_child_nodes(node):
            g = guard
            if isinstance(ch, ast.Call) and isinstance(ch.func, ast.Name) and ch.func.id in NB_GUARDS:
                g = ch.func.id
            if isinstance(ch, ast.Call):
                f, k, sql = ch.func, None, None
                if isinstance(f, ast.Attribute) and f.attr == "sql" and ast.unparse(f.value) == "spark" and ch.args:
                    sql = ch.args[0]
                elif isinstance(f, ast.Name) and f.id == "run" and len(ch.args) > 1:
                    sql = ch.args[1]
                elif isinstance(f, ast.Name) and f.id == "guarded_sql_write" and len(ch.args) > 2:
                    sql = ch.args[2]
                if sql is not None and _nb_lit(sql) and NB_SQL.match(_nb_lit(sql)):
                    k = "SQL " + " ".join(_nb_lit(sql).split()[:2]).upper()
                elif isinstance(f, ast.Attribute):
                    r = ast.unparse(f.value)
                    if (r == "w" or r.startswith("w.")) and (f.attr in NB_SDK or (r == "w.permissions" and
                                                                                 f.attr in ("set", "update"))):
                        k = f"SDK {r}.{f.attr}"
                elif isinstance(f, ast.Name) and f.id == "api" and ch.args and _nb_lit(ch.args[0]) in ("DELETE", "PATCH",
                                                                                                      "PUT"):
                    k = f"API {_nb_lit(ch.args[0])}"
                if k:
                    out.append((ch.lineno, k, g or (f.id if isinstance(f, ast.Name) and f.id in NB_GUARDS else None)))
            visit(ch, g)
    visit(tree, None)
    return out


def test_g_every_notebook_change_is_guarded_or_documented():
    import glob
    used = set()
    for path in sorted(glob.glob(os.path.join(REPO, "src", "notebooks", "*.py"))):
        nb = os.path.basename(path)
        lines = open(path).read().splitlines()
        for line, call, guard in notebook_sites(path):
            if guard:
                continue
            text = lines[line - 1]
            hits = [key for key in NOTEBOOK_SITES if key[0] == nb and key[1] in text]
            assert len(hits) == 1, f"{nb}:{line} {call} is neither guarded nor documented ({text.strip()[:100]})"
            used.add(hits[0])
            window = "\n".join(lines[max(0, line - 41):line + 2])       # up to the statement's continuation
            for tok in NOTEBOOK_SITES[hits[0]][1]:
                assert tok in window, f"{nb}:{line}: proof {tok!r} not checked before {call}"
    assert used == set(NOTEBOOK_SITES), f"documented notebook sites that no longer exist: {set(NOTEBOOK_SITES) - used}"
    # the guard helpers carry their proof before the change
    for fn, (where, proof, change) in NB_GUARDS.items():
        path = os.path.join(REPO, where if "/" in where else os.path.join("src", "notebooks", where))
        src = open(path).read()
        body = src[src.index(f"def {fn}("):]
        body = body[:body.index("\ndef ", 1)] if "\ndef " in body[1:] else body
        assert proof in body and body.index(proof) < body.index(change), (fn, proof, change)
    # the policy / function / table drops of the teardown are all inside drop_owned
    td = [s for s in notebook_sites(os.path.join(REPO, "src", "notebooks", "99_teardown.py"))
          if s[1].startswith(("SQL DROP POLICY", "SQL DROP FUNCTION", "SQL DROP TABLE"))]
    assert sum(1 for _, _, g in td if g == "drop_owned") == 4 and len(td) == 5      # + the sealed-ID protected drop


def notebook_site_table() -> list:
    import glob
    rows = []
    for path in sorted(glob.glob(os.path.join(REPO, "src", "notebooks", "*.py"))):
        nb = os.path.basename(path)
        lines = open(path).read().splitlines()
        for line, call, guard in notebook_sites(path):
            if guard:
                rows.append((f"src/notebooks/{nb}:{line}", call, f"guarded by {guard}()"))
                continue
            key = next(k for k in NOTEBOOK_SITES if k[0] == nb and k[1] in lines[line - 1])
            rows.append((f"src/notebooks/{nb}:{line}", call, NOTEBOOK_SITES[key][0]))
    return rows


def test_g_function_source_chooses_top_level_over_nested_name():
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "fixture.py")
        with open(path, "w") as out:
            out.write("def outer():\n    def target():\n        return 'nested'\ndef target():\n    return 'top'\n")
        line, source = _function_source(path, "target")
        assert line == 4 and "return 'top'" in "\n".join(source)


def test_g_teardown_connection_grant_revoke_is_resumable_after_the_connection_is_gone():
    """A partly failed teardown may already have dropped the connection; the rerun must not PATCH grants on it
    (live: 'Path resolution failed'), and only a structured 404 (conn_exists) counts as gone."""
    src = open(os.path.join(REPO, "src", "notebooks", "99_teardown.py")).read()
    body = src[src.index("    def revoke_conn_grant("):src.index('    step(f"revoke {priv} on connection')]
    assert body.index("if not conn_exists(c):") < body.index('api("PATCH", f"{UC}/permissions/connection/{c}"')
    exists = src[src.index("def conn_exists("):src.index("owned_conn_grants = set()")]
    assert "if is_not_found(e):" in exists and "raise" in exists


# ---------------------------------------------------------------------------------------------- ML models (B-13 … B-18)
def test_g_model_probes_and_teardown():
    import checks as C
    from testsupport_fakes import NotFound
    lab, tools = "c.p_genai_lab", "c.p_genai_lab_tools"
    # B-13 / B-17 probes live in the lab schema; the collector's expected name and the teardown pattern agree
    m = C.expected_probe_name("models", "outsider", "0123abcd", tools, "B-13", "p-probe", lab)
    s = C.expected_probe_name("model-services", "clinician", "0123abcd", tools, "B-17", "p-probe", lab)
    assert (m, s) == (f"{lab}.probe_outsider_0123abcd_model", f"{lab}.probe_clinician_0123abcd_msl")
    assert C.expected_probe_name("models", "outsider", "0123abcd", tools, "B-13") is None       # no lab schema given
    assert C.expected_probe_name("models", "outsider", "0123abcd", tools, "B-01", "p-probe", lab) is None
    assert C.expected_probe_name("model-services", "clinician", "0123abcd", tools, "B-01") == \
        f"{tools}.probe_clinician_0123abcd_ms"
    src = open(os.path.join(REPO, "src", "notebooks", "99_teardown.py")).read()
    rx = re.search(r'PROBE_RE = re\.compile\((rf"[\s\S]*?)\)\n', src).group(1)
    probe_re = re.compile(eval("(" + rx + ")", {"re": re, "TOOLS": tools, "C": "c", "S": "p_genai_lab", "PROBE_EP": "p-probe"}))
    assert probe_re.fullmatch(m) and probe_re.fullmatch(s)
    assert not probe_re.fullmatch(f"{lab}.p_risk_model") and not probe_re.fullmatch(f"{lab}.probe_outsider_0123abcd_ms")
    # the lab model is dropped only while its live UC id matches the recorded one
    w = NS(api_client=NS(do=lambda method, path: {"id": "m-1"} if path.endswith("/c.s.p_risk_model") else
                         (_ for _ in ()).throw(NotFound(path))))
    assert C.uc_object_id(w, "registered_model", "c.s.p_risk_model") == "m-1"
    assert C.uc_object_id(w, "registered_model", "c.s.other") is None
    assert C.uc_drop_decision('{"uc_id": "m-1", "confirmed_absent_before": true}', "m-1")[0] == "drop"
    assert C.uc_drop_decision('{"uc_id": "m-1"}', "m-2")[0] == "manual"
    # the optional serving endpoint (B-18): creation proof and the same endpoint ID
    live = {"p-risk-model": NS(id="e-1")}
    w = NS(serving_endpoints=NS(get=lambda n: live[n] if n in live else (_ for _ in ()).throw(NotFound(n))))
    owned = _notebook_function("99_teardown.py", "model_endpoint_owned", {"w": w, "json": json, "has_proof": C.has_proof,
                               "is_not_found": C.is_not_found, "first_line": C.first_line})
    proof = {"confirmed_absent_before": True, "endpoint_id": "e-1"}
    assert owned({"object_id": "p-risk-model", "detail": json.dumps(proof)}) is None
    assert owned({"object_id": "p-risk-model", "detail": json.dumps({**proof, "endpoint_id": "e-0"})})
    assert owned({"object_id": "p-risk-model", "detail": json.dumps({"endpoint_id": "e-1"})})        # no proof
    assert owned({"object_id": "gone-ep", "detail": json.dumps(proof)}) == "gone"


def test_g_model_denials_name_the_privilege_and_securable():
    from checks import classify
    sch, model = "c.p_genai_lab", "c.p_genai_lab.p_risk_model"
    assert classify(f"PERMISSION_DENIED: User does not have CREATE MODEL on Schema '{sch}'.", [sch], ["CREATE_MODEL"]) \
        == "denied"
    assert classify(f"PERMISSION_DENIED: User does not have USE SCHEMA on Schema '{sch}'.", [sch], ["CREATE_MODEL"]) \
        == "unrelated"
    assert classify(f"PERMISSION_DENIED: User does not have EXECUTE on Registered Model '{model}'.", [model],
                    ["EXECUTE"]) == "denied"
    assert classify(f"User does not have CREATE MODEL VERSION on Registered Model '{model}'.", [model],
                    ["CREATE_MODEL_VERSION"]) == "denied"
    assert classify("PERMISSION_DENIED: User does not have CREATE MODEL on Schema 'c.other'.", [sch],
                    ["CREATE_MODEL"]) == "unrelated"
    # exactly as seen live (persona service principals, ai-lab workspace)
    assert classify(f"PermissionDenied: Principal 'p-clinician' does not have CREATE MODEL VERSION on Routine or Model "
                    f"'{model}'. Config: host=https://h, auth_type=runtime", [model], ["CREATE_MODEL_VERSION", "MANAGE"]) \
        == "denied"
    assert classify(f"RestException: PERMISSION_DENIED: Principal 'p-outsider' does not have EXECUTE on Routine or Model "
                    f"'{model}'. Config: host=https://h", [model], ["EXECUTE"]) == "denied"
    assert classify(f"PERMISSION_DENIED: Principal 'p' does not have EXECUTE on Routine or Model 'c.s.other'.", [model],
                    ["EXECUTE"]) == "unrelated"
    assert classify(f"RESOURCE_DOES_NOT_EXIST: Registered model '{model}' does not exist.", [model], ["EXECUTE"]) \
        == "denied"
    assert classify("PERMISSION_DENIED: forbidden", [model], ["EXECUTE"]) == "unrelated"


# ------------------------------------------------------------- B-13 … B-18 setup: reuse only on the recorded live ID
def test_g_reuse_decision_needs_proof_and_the_recorded_live_id():
    from checks import reuse_decision
    proof = json.dumps({"confirmed_absent_before": True, "uc_id": "t-1"})
    assert reuse_decision(None, None)[0] == "create" and reuse_decision(proof, None)[0] == "create"   # absent
    assert reuse_decision(proof, "t-1")[0] == "reuse"
    for detail, live in ((None, "t-1"),                                                 # foreign: no record at all
                         (json.dumps({"uc_id": "t-1"}), "t-1"),                          # no creation proof
                         (json.dumps({"confirmed_absent_before": True}), "t-1"),         # no ID recorded
                         (proof, "t-2"),                                                 # replaced since
                         (json.dumps({"confirmed_absent_before": True, "uc_id": "t-1", "unproven": True}), "t-1")):
        assert reuse_decision(detail, live)[0] == "manual", (detail, live)
    ep = json.dumps({"confirmed_absent_before": True, "endpoint_id": "e-1"})
    assert reuse_decision(ep, "e-1", "endpoint_id")[0] == "reuse"
    assert reuse_decision(ep, "e-2", "endpoint_id")[0] == "manual" and reuse_decision(ep, "e-1")[0] == "manual"


def _model_env(live_table=None, row=None, live_model=None, model_row=None):
    """Fakes for the 17_genai_setup model functions: what they run, record and return."""
    import checks as C
    from testsupport_fakes import NotFound
    sqls, recorded, calls = [], [], []
    rows = {k: v for k, v in (("table", row), ("registered_model", model_row)) if v is not None}

    def do(method, path, **kw):
        calls.append((method, path))
        if path.endswith("/models/c.s.p_risk_model") and method == "GET":
            if live_model is None:
                raise NotFound(path)
            return {"id": live_model}
        return {}
    man = NS(items=lambda kind: [{"object_id": {"table": "c.s.model_features",
                                                "registered_model": "c.s.p_risk_model"}[kind], "detail": rows[kind]}]
             if kind in rows else [],
             record_created=lambda kind, obj, detail=None: (
                 recorded.append((kind, obj, detail)),
                 rows.__setitem__(kind, json.dumps({**(detail or {}), "confirmed_absent_before": True}))))
    env = {"w": NS(api_client=NS(do=do)), "man": man, "spark": NS(sql=lambda q, **k: sqls.append(" ".join(q.split()))),
           "reuse_decision": C.reuse_decision, "is_not_found": C.is_not_found, "json": json,
           "uc_object_id": lambda w, kind, obj: live_table() if callable(live_table) else live_table,
           "C": "c", "S": "s", "T": "`c`.`s`", "FEATURES": "`c`.`s`.model_features", "MODEL": "c.s.p_risk_model",
           "FEATURES_FULL": "c.s.model_features",
           "N": {"model": "p_risk_model"}, "UCAPI": "/api/2.1/unity-catalog", "G_CLIN": "g_c", "G_PII": "g_p",
           "G_OUT": "g_o", "q": C.q, "qp": C.qp, "status": {}}
    for fn in ("manifest_row", "live_or_none", "model_features", "model_id", "lab_model"):
        _notebook_function("17_genai_setup.py", fn, env)
    return env, sqls, recorded, calls


def test_g_model_features_created_only_if_absent_and_reused_only_on_its_recorded_id():
    proof = json.dumps({"confirmed_absent_before": True, "uc_id": "t-1"})
    # absent: a plain CREATE (never CREATE OR REPLACE), recorded with the ID read right after it, then the grants
    ids = iter([None])
    env, sqls, recorded, _ = _model_env(live_table=lambda: next(ids, "t-1"))
    assert env["model_features"]() == "ok"
    assert sqls[0].startswith("CREATE TABLE `c`.`s`.model_features AS") and "OR REPLACE" not in sqls[0]
    assert recorded == [("table", "c.s.model_features", {"uc_id": "t-1"})] and len(sqls) == 4
    # the lab's own table (proof, same ID): reused, granted, not recreated
    env, sqls, recorded, _ = _model_env(live_table="t-1", row=proof)
    assert env["model_features"]() == "ok" and not recorded and all(s.startswith("GRANT SELECT") for s in sqls)
    # a foreign table, one without proof, or one replaced since: nothing created, granted or recorded
    for row, live in ((None, "t-9"), (json.dumps({"uc_id": "t-9"}), "t-9"), (proof, "t-2")):
        env, sqls, recorded, _ = _model_env(live_table=live, row=row)
        out = env["model_features"]()
        assert out.startswith("skip: manual review") and not sqls and not recorded, (row, live, out)


def test_g_lab_model_and_endpoint_change_nothing_unless_their_live_id_is_the_recorded_one():
    import sys as _sys
    fake = NS(set_tracking_uri=lambda *a: None, set_registry_uri=lambda *a: None, MlflowClient=lambda: NS())
    old = _sys.modules.get("mlflow")
    _sys.modules["mlflow"] = fake
    try:
        proof = json.dumps({"confirmed_absent_before": True, "uc_id": "m-1"})
        for row, live in ((None, "m-9"), (json.dumps({"uc_id": "m-1"}), "m-1"), (proof, "m-2")):
            env, sqls, recorded, calls = _model_env(live_model=live, model_row=row)
            out = env["lab_model"]()
            assert out.startswith("skip: manual review") and not sqls and not recorded, (row, live, out)
            assert all(m == "GET" for m, _ in calls)                     # no create, no grant, no change
    finally:
        if old is None:
            _sys.modules.pop("mlflow", None)
        else:
            _sys.modules["mlflow"] = old
    # the endpoint: reuse needs the recorded endpoint ID, re-checked after the wait, before the ACL changes
    import checks as C
    acl = []
    live = {"id": "e-2"}

    def get(n):
        return NS(id=live["id"])
    rows = [{"object_id": "p-risk-model", "detail": json.dumps({"confirmed_absent_before": True, "endpoint_id": "e-1"})}]
    env = {"w": NS(serving_endpoints=NS(get=get, create=lambda **k: acl.append("create"),
                                        wait_get_serving_endpoint_not_updating=lambda n, timeout: NS(
                                            id=live["id"], state=NS(ready="EndpointStateReady.READY")),
                                        update_permissions=lambda i, access_control_list: acl.append(i))),
           "man": NS(items=lambda kind: rows if kind == "serving_endpoint" else [],
                     record_created=lambda *a, **k: acl.append("record")),
           "reuse_decision": C.reuse_decision, "is_not_found": C.is_not_found, "MODEL_EP": "p-risk-model",
           "MODEL": "c.s.m", "status": {"model_version": "1"}, "G_CLIN": "g_c"}
    for fn in ("manifest_row", "live_or_none", "model_endpoint"):
        _notebook_function("17_genai_setup.py", fn, env)
    assert env["model_endpoint"]().startswith("skip: manual review") and not acl      # replaced: untouched
    live["id"] = "e-1"
    assert env["model_endpoint"]() == "p-risk-model" and acl == ["e-1"]                # the lab's own: CAN QUERY
    acl.clear()
    rows.clear()
    assert env["model_endpoint"]().startswith("skip: manual review") and not acl      # foreign (no record)


def test_g_predictions_compared_exactly_with_the_setup_record():
    from checks import plain_values, prediction_verdict
    exp = {"ids": [1, 2, 3], "predictions": [1, 0, 1]}
    assert prediction_verdict(exp, [1, 2, 3], [1, 0, 1])[0] == "allowed"
    for ids, got in (([1, 2, 3], [1, 0, 0]),             # a wrong value
                     ([1, 2, 3], [1, 0]),                # too short
                     ([1, 2, 3], [1, 0, 1, 1]),          # too long
                     ([1, 2, 3], [1.0, 0.0, 1.0]),       # 1.0 isn't the recorded 1 (no coercion)
                     ([1, 2, 3], [True, False, True]),   # nor is True
                     ([1, 3, 2], [1, 1, 0]),             # other rows / order
                     ([1, 2, 3], ["1", "0", "1"])):
        assert prediction_verdict(exp, ids, got)[0] == "mismatch", (ids, got)
    assert prediction_verdict({"ids": [1], "predictions": [0.25]}, [1], [0.25])[0] == "allowed"
    assert prediction_verdict({"ids": [1], "predictions": [0.25]}, [1], [0.2500001])[0] == "mismatch"
    for missing in (None, {}, {"ids": [], "predictions": []}, {"ids": [1, 2], "predictions": [1]}, "x"):
        assert prediction_verdict(missing, [1, 2], [1, 0])[0] == "missing"

    class Arr(list):
        def tolist(self):
            return list(self)
    assert plain_values(Arr([1, 0])) == [1, 0] and plain_values((1, 0)) == [1, 0]
    # the probe uses the verdict for both B-15 and B-18, with no int() coercion of predictions or IDs
    src = open(os.path.join(REPO, "src", "notebooks", "30_persona_probe.py")).read()
    body = src[src.index("def score_result("):src.index("# B-18 (optional)")]
    assert body.count('score_result("B-15"') == 1 and "int(" not in body.split("def score_result(")[1].split("\n\n")[0]
    assert src.count("score_result(\"B-18\"") == 1 and "int(p)" not in src and "int(i)" not in src


# B-13 … B-18 setup: every grant and serving-endpoint change in the model section, with the proof checked before it
# (within the 40 lines before the call): text on its line -> (proof, tokens)
MODEL_SITES = {
    "GRANT SELECT ON TABLE {FEATURES}": (
        "only while the live feature table ID is the recorded one, rechecked right before each grant",
        ('act, why = reuse_decision(manifest_row("table", FEATURES_FULL), uc_object_id(w, "table", FEATURES_FULL))',
         'if act != "reuse":')),
    "GRANT EXECUTE ON FUNCTION {T}.{q(N['model'])}": (
        "only while the live model ID is the recorded one, rechecked by the statement right before the grant",
        ('act, why = reuse_decision(manifest_row("registered_model", MODEL), live_or_none(model_id))',
         'if act != "reuse":')),
    "w.serving_endpoints.create(": ("only when the endpoint is absent (structured 404): the plain create fails on a name "
                                    "that appears meanwhile", ('if act == "create":',)),
    "w.serving_endpoints.update_permissions(live": (
        "only on the lab's endpoint: a fresh read of the live endpoint ID equal to the recorded one, right before",
        ('live = live_or_none(lambda: w.serving_endpoints.get(MODEL_EP).id)',
         'reuse_decision(manifest_row("serving_endpoint", MODEL_EP), live, "endpoint_id")', 'if act != "reuse":')),
}


def model_section_sites() -> list:
    """[(line, text)] of every SQL GRANT, serving endpoint create and serving endpoint ACL change in 17_genai_setup's
    model section (B-13 … B-18)."""
    path = os.path.join(REPO, "src", "notebooks", "17_genai_setup.py")
    src = open(path).read()
    lo = src[:src.index("## Classic ML model (B-13")].count("\n") + 1
    hi = src[:src.index("## Unity Gateway model service: identity bindings")].count("\n") + 1
    out = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Call) or not lo <= node.lineno <= hi:
            continue
        f = node.func
        sql = node.args[0] if (isinstance(f, ast.Attribute) and f.attr == "sql" and node.args) else None
        if sql is not None and (_nb_lit(sql) or "").lstrip().upper().startswith("GRANT"):
            out.append(node.lineno)
        elif isinstance(f, ast.Attribute) and ast.unparse(f.value) == "w.serving_endpoints" and \
                f.attr in ("create", "update_permissions", "set_permissions", "delete", "update_config"):
            out.append(node.lineno)
    lines = src.splitlines()
    return [(n, lines[n - 1]) for n in sorted(set(out))]


def test_g_model_section_grants_and_endpoint_changes_are_inventoried_with_their_proof():
    lines = open(os.path.join(REPO, "src", "notebooks", "17_genai_setup.py")).read().splitlines()
    sites, used = model_section_sites(), set()
    assert len(sites) == 4, sites
    for n, text in sites:
        hits = [k for k in MODEL_SITES if k in text]
        assert len(hits) == 1, f"17_genai_setup.py:{n} not inventoried: {text.strip()[:100]}"
        used.add(hits[0])
        window = "\n".join(lines[max(0, n - 41):n])
        for tok in MODEL_SITES[hits[0]][1]:
            assert tok in window, f"17_genai_setup.py:{n}: proof {tok!r} not checked before it"
    assert used == set(MODEL_SITES), set(MODEL_SITES) - used


class _Pdf:
    """The feature frame the model functions read: pdf['id'] and pdf[['x1', 'x2']]."""
    def __getitem__(self, k):
        return [1, 2, 3] if k == "id" else "X"


def _lab_model_run(ids, model_row, alias=True, versions=(), lab_only=True):
    """Run 17_genai_setup's lab_model with fakes. ids: the live model IDs returned by successive GETs (None = 404)."""
    import sys as _sys
    import checks as C
    from testsupport_fakes import NotFound
    seq = iter(ids)
    env, sqls, recorded, calls = _model_env(model_row=model_row)
    inits = []

    def do(method, path, **kw):
        calls.append((method, path))
        if method == "GET" and path.endswith("/models/c.s.p_risk_model"):
            v = next(seq)
            if v is None:
                raise NotFound(path)
            return {"id": v}
        if method == "GET" and "/permissions/function/" in path:
            return {"privilege_assignments": [{"principal": "g_c", "privileges": ["EXECUTE"]}]}
        return {}

    def by_alias(m, a):
        if not alias:
            raise NotFound("alias champion not found")
        return NS(version="1")
    client = NS(get_model_version_by_alias=by_alias, get_model_version=lambda m, v: NS(source="models:/m-x"))
    fake = NS(set_tracking_uri=lambda *a: None, set_registry_uri=lambda *a: None, MlflowClient=lambda: client,
              pyfunc=NS(load_model=lambda uri: NS(predict=lambda X: [1, 0, 1])))
    env["w"] = NS(api_client=NS(do=do), model_versions=NS(list=lambda m: list(versions)))
    env["spark"] = NS(sql=lambda q_, **k: sqls.append(" ".join(q_.split())),
                      table=lambda t: NS(orderBy=lambda c: NS(toPandas=_Pdf)))
    env["plain_values"] = C.plain_values
    env["manifest_detail"] = C.manifest_detail
    env["init_model"] = lambda client_, live: inits.append(live) or "1"
    env["lab_versions_only"] = lambda client_, vs: lab_only
    old = _sys.modules.get("mlflow")
    _sys.modules["mlflow"] = fake
    try:
        out = env["lab_model"]()
    finally:
        if old is None:
            _sys.modules.pop("mlflow", None)
        else:
            _sys.modules["mlflow"] = old
    return out, env, sqls, recorded, inits


def test_g_lab_model_rechecks_the_live_id_immediately_before_the_grant():
    proof = json.dumps({"confirmed_absent_before": True, "uc_id": "m-1"})
    # the reviewer's reproduction: m-1 at the decision, replaced by m-2 during the registry reads and loading
    out, env, sqls, _, _ = _lab_model_run(["m-1", "m-2"], proof)
    assert out.startswith("skip: manual review") and "m-2" in out and not sqls, out
    assert "model_expected" not in env["status"]
    # the same on the create path: created and recorded as m-1, replaced by m-2 before the grant
    out, env, sqls, recorded, inits = _lab_model_run([None, "m-1", "m-2"], None)
    assert recorded == [("registered_model", "c.s.p_risk_model", {"uc_id": "m-1"})] and inits == ["m-1"]
    assert out.startswith("skip: manual review") and "m-2" in out and not sqls, out
    out, env, sqls, recorded, inits = _lab_model_run([None, "m-1", "m-1"], None)        # unchanged: granted
    assert out == "c.s.p_risk_model" and len(sqls) == 1 and inits == ["m-1"]
    # unchanged: granted, exactly once, as the last change
    out, env, sqls, _, _ = _lab_model_run(["m-1", "m-1"], proof)
    assert out == "c.s.p_risk_model" and sqls == ["GRANT EXECUTE ON FUNCTION `c`.`s`.`p_risk_model` TO `g_c`"]
    # source: the recheck is the statement right before the GRANT
    src = open(os.path.join(REPO, "src", "notebooks", "17_genai_setup.py")).read()
    body = src[src.index("def lab_model():"):src.index('if step("model_features", model_features)')]
    before = body[:body.index('spark.sql(f"GRANT EXECUTE ON FUNCTION')].rstrip().splitlines()[-4:]
    assert 'act, why = reuse_decision(manifest_row("registered_model", MODEL), live_or_none(model_id))' in before[0]
    assert before[1].strip() == 'if act != "reuse":'


def test_g_lab_model_resumes_an_owned_model_left_without_its_alias():
    proof = json.dumps({"confirmed_absent_before": True, "uc_id": "m-1"})
    # the lab's model (same ID), no champion alias, no or only lab versions: version + alias added, then granted
    out, env, sqls, recorded, inits = _lab_model_run(["m-1", "m-1", "m-1"], proof, alias=False)
    assert out == "c.s.p_risk_model" and inits == ["m-1"] and not recorded and len(sqls) == 1
    # the reviewer's reproduction: m-1 at the decision, an empty replacement m-2 before recovery: nothing added
    out, env, sqls, recorded, inits = _lab_model_run(["m-1", "m-2", "m-2"], proof, alias=False)
    assert out.startswith("skip: manual review") and "m-2" in out and not inits and not sqls and not recorded, out
    # init_model gets the manifest-verified ID, not a later read
    out, env, sqls, recorded, inits = _lab_model_run(["m-1", "m-1", "m-1"], proof, alias=False)
    assert inits == ["m-1"] and len(sqls) == 1
    # a version the lab didn't log: nothing added, nothing granted
    out, env, sqls, recorded, inits = _lab_model_run(["m-1"], proof, alias=False, versions=[NS(run_id="r9")],
                                                     lab_only=False)
    assert out.startswith("skip: manual review") and not inits and not sqls
    # a replaced model never gets that far
    out, _, sqls, _, inits = _lab_model_run(["m-2"], proof, alias=False)
    assert out.startswith("skip: manual review") and not inits and not sqls


def test_g_lab_versions_only_traces_every_version_to_the_lab_experiment():
    import sys as _sys
    old = _sys.modules.get("mlflow")
    exp = {"v": NS(experiment_id="e1")}
    _sys.modules["mlflow"] = NS(get_experiment_by_name=lambda path: exp["v"])
    try:
        env = {"w": NS(current_user=NS(me=lambda: NS(user_name="u"))), "N": {"experiment": "p_traces"}}
        fn = _notebook_function("17_genai_setup.py", "lab_versions_only", env)
        runs = {"r1": "e1", "r2": "e9"}
        client = NS(get_run=lambda r: NS(info=NS(experiment_id=runs[r])))
        assert fn(client, []) and fn(client, [NS(run_id="r1")])
        assert not fn(client, [NS(run_id="r1"), NS(run_id="r2")])        # one from another experiment
        assert not fn(client, [NS(run_id=None)]) and not fn(client, [NS(run_id="gone")])   # untraceable
        exp["v"] = None
        assert fn(client, []) and not fn(client, [NS(run_id="r1")])       # no lab experiment: only an empty model
    finally:
        if old is None:
            _sys.modules.pop("mlflow", None)
        else:
            _sys.modules["mlflow"] = old


def test_g_init_model_adds_nothing_and_sets_no_alias_unless_the_live_id_is_the_verified_one():
    """init_model itself rechecks right before the version is added and right before the alias."""
    import sys as _sys
    from testsupport_fakes import NotFound
    seq, done = [], []

    def run(ids):
        seq[:] = list(ids)
        done.clear()

        def do(method, path, **kw):
            v = seq.pop(0)
            if v is None:
                raise NotFound(path)
            return {"id": v}
        sk = NS(DecisionTreeClassifier=lambda **k: NS(fit=lambda X, y: NS(predict=lambda X_: [1, 0])))
        ml = NS(set_experiment=lambda p: None, start_run=lambda **k: _Ctx(),
                sklearn=NS(log_model=lambda *a, **k: done.append("version") or NS(registered_model_version="1")),
                models=NS(infer_signature=lambda *a: None))
        mods = {"mlflow": ml, "mlflow.models": ml.models, "sklearn": NS(tree=sk), "sklearn.tree": sk}
        old = {k: _sys.modules.get(k) for k in mods}
        _sys.modules.update(mods)
        try:
            env = {"w": NS(api_client=NS(do=do), current_user=NS(me=lambda: NS(user_name="u"))),
                   "spark": NS(table=lambda t: NS(orderBy=lambda c: NS(toPandas=_Pdf))), "FEATURES": "f",
                   "MODEL": "c.s.m", "N": {"experiment": "e", "model": "m"}, "UCAPI": "/api"}
            import checks as C
            env["is_not_found"] = C.is_not_found
            for fn in ("live_or_none", "model_id", "init_model"):
                _notebook_function("17_genai_setup.py", fn, env)
            client = NS(set_registered_model_alias=lambda m, a, v: done.append("alias"))
            return env["init_model"](client, "m-1")
        finally:
            for k, v in old.items():
                if v is None:
                    _sys.modules.pop(k, None)
                else:
                    _sys.modules[k] = v
    assert run(["m-1", "m-1"]) == "1" and done == ["version", "alias"]
    assert run(["m-2"]) is None and done == []                       # replaced before the version: nothing added
    assert run(["m-1", "m-2"]) is None and done == ["version"]       # replaced before the alias: no alias


class _Ctx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_g_feature_table_id_rechecked_before_each_grant():
    """The reviewer's reproduction: t-1 at the decision and the first grant, replaced by t-2 after it."""
    proof = json.dumps({"confirmed_absent_before": True, "uc_id": "t-1"})
    ids = iter(["t-1", "t-1", "t-2"])
    env, sqls, recorded, _ = _model_env(live_table=lambda: next(ids, "t-2"), row=proof)
    out = env["model_features"]()
    assert out.startswith("skip: manual review") and "t-2" in out and "g_p" in out, out
    assert sqls == ["GRANT SELECT ON TABLE `c`.`s`.model_features TO `g_c`"] and not recorded   # no grant after it
    # unchanged: all three groups granted
    env, sqls, _, _ = _model_env(live_table="t-1", row=proof)
    assert env["model_features"]() == "ok" and len(sqls) == 3
    # source: inside the loop, the recheck is the statement right before the grant
    src = open(os.path.join(REPO, "src", "notebooks", "17_genai_setup.py")).read()
    loop = src[src.index("    for g in (G_CLIN, G_PII, G_OUT):\n        # immediately before EACH grant"):]
    loop = loop[:loop.index('    return "ok"')]
    assert loop.index("act, why = reuse_decision(") < loop.index('if act != "reuse":') < loop.index("GRANT SELECT")


def test_g_endpoint_acl_uses_a_fresh_verified_id_right_before_the_change():
    import checks as C
    acl, reads = [], iter(["e-1", "e-2"])        # get(): the decision, then the fresh read right before the ACL
    rows = [{"object_id": "p-risk-model", "detail": json.dumps({"confirmed_absent_before": True, "endpoint_id": "e-1"})}]
    env = {"w": NS(serving_endpoints=NS(get=lambda n: NS(id=next(reads, "e-2")),
                                        wait_get_serving_endpoint_not_updating=lambda n, timeout: NS(
                                            id="e-1", state=NS(ready="EndpointStateReady.READY")),
                                        update_permissions=lambda i, access_control_list: acl.append(i))),
           "man": NS(items=lambda kind: rows if kind == "serving_endpoint" else []),
           "reuse_decision": C.reuse_decision, "is_not_found": C.is_not_found, "MODEL_EP": "p-risk-model",
           "MODEL": "c.s.m", "status": {"model_version": "1"}, "G_CLIN": "g_c"}
    for fn in ("manifest_row", "live_or_none", "model_endpoint"):
        _notebook_function("17_genai_setup.py", fn, env)
    out = env["model_endpoint"]()
    assert out.startswith("skip: manual review") and "e-2" in out and not acl, out
    reads = iter(["e-1", "e-1"])
    env["w"].serving_endpoints.get = lambda n: NS(id=next(reads, "e-1"))
    assert env["model_endpoint"]() == "p-risk-model" and acl == ["e-1"]
