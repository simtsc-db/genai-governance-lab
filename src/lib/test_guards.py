"""Every destructive or modifying call the lab makes, and the ownership proof it needs.

CALL_SITES is the complete inventory: test_g_every_change_is_guarded scans runner.py, notebook_steps.py, lab_cli.py
and the three Git-folder notebooks (AST) for every call that deletes, trashes, drops, updates, sets permissions on,
creates, writes or runs something, and fails if a site is missing from CALL_SITES or if its proof isn't checked in
that function BEFORE the call. Raw bundle state is never a proof on its own: bundle resources must also be in the
SEALED inventory (Runner.require_sealed / own_job), identities need this run's proof (require_identity, from a
receipt, the lab marker or the verified manual fallback), tables their sealed IDs / creation record / marker.
Run through: python3 src/lib/test_checks.py (no Databricks needed)."""
import ast
import json
import os
import re
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner as R  # noqa: E402
from test_runner import ROOT, fixture_inventory, make, raises, unseal_fixture  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

# function -> (resource, proof, tokens that must appear in that function before the call). The tokens are the
# proof checks themselves; PRIMITIVE = a low-level helper only the listed functions call (scanned as their callers).
PRIMITIVE = ()
CALL_SITES = {
    # SQL transport and the table primitives: each caller below is listed with its own proof
    "WarehouseSql.run": ("SQL statement (transport)", "only the statements of the callers below", PRIMITIVE),
    "Tables.create": ("table (primitive)", "callers below", PRIMITIVE),
    "Tables.insert": ("table rows (primitive)", "callers below", PRIMITIVE),
    "Tables.update": ("table rows (primitive)", "callers below", PRIMITIVE),
    "Tables.drop": ("table (primitive)", "callers below", PRIMITIVE),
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
    "Runner.create_and_seal_results_tables": ("results tables", "recorded absence before the first writer; IDs sealed "
                                              "after creation", ("absence proof",)),
    "Runner.guarded_results_insert": ("results table rows", "sealed table ID verified right before the write",
                                      ("verify_sealed_table_id(",)),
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
    "Runner._destroy_model_service": ("model service (+ its inference table queued)", "sealed inventory",
                                      ('self.require_sealed("model_services", rid, cp)',)),
    "Runner._destroy_dashboard": ("results dashboard (trash)", "sealed inventory + inside the deployment folder",
                                  ('self.require_sealed("dashboards", rid, cp)', "bundle_dashboard_check(")),
    "Runner._destroy_sql_warehouse": ("the lab's own SQL warehouse", "sealed inventory + the lab's name and tag",
                                      ('self.require_sealed("sql_warehouses", rid, cp)', "lab_warehouse_delete_check(")),
    "Runner._destroy_runner_tables": ("runner tables, inference table", "sealed lab schema; step-log marker; store "
                                      "creation record; inference table read from the proven service",
                                      ('self.require_sealed("schemas", rid, cp)', 'get(KIND_PROP) != "steps"')),
    "Runner._destroy_schema": ("lab schema (drop, never CASCADE)", "sealed inventory + empty",
                               ('self.require_sealed("schemas", rid, cp)', "schema_leftovers(")),
    "Runner._destroy_bundle_folder": ("deployment folder objects", "the bound root; the sealed folder inventory",
                                      ("same_root(rid, self.bound_root())", "self.folder_inventory(rid, cp)")),
}
SCANNED = ("src/lib/runner.py", "src/lib/notebook_steps.py", "src/lib/lab_cli.py", "RUN.py", "UNINSTALL.py",
           "EVIDENCE.py")
WRITE_ATTRS = {"delete", "trash", "create", "patch", "update", "set", "put", "run_now", "submit", "reset", "upload",
               "mkdirs", "update_rule_set", "drop", "insert", "cancel_run", "import_", "update_permissions",
               "set_permissions", "start", "stop", "edit", "update_rule_set", "rmtree", "remove", "unlink"}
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
    for node in ast.walk(tree):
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
        for prim in ("tables.create(", "tables.insert(", "tables.update(", "tables.drop("):
            for m in re.finditer(re.escape(prim), text):
                line = text.count("\n", 0, m.start()) + 1
                qual = next((q for ln, q, _ in scan(path) if ln == line), None)
                assert qual in CALL_SITES, f"{path}:{line}: {prim} outside a documented call site"
    # the Git-folder notebooks, notebook_steps and lab_cli make no API change themselves
    for path in SCANNED[1:]:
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


def test_g_previous_version_seal_must_be_extended_with_confirmation():
    doc = {"id": "dep-1", "seq": 3, "files": [{"local_path": "src/a.py", "is_notebook": False}]}
    res = {"jobs": {"lab_audit": "2"}, "schemas": {"lab": "cat.s"}, "dashboards": {"lab_results": "d1"}}
    live = R.inventory_from(doc, res)
    legacy = R.project_inventory(live, R.LEGACY_KINDS)                    # what the previous version sealed
    assert "kinds" not in legacy and R.covered_kinds(legacy) == R.LEGACY_KINDS
    assert R.inventory_sha(legacy) == legacy["sha256"]                    # its checksum still verifies
    st, why = R.inventory_change(legacy, live)
    assert st == "partial_seal" and "jobs" in why and "schemas" in why
    assert R.sealed_key("dashboards", "d1", res["dashboards"], legacy) == "lab_results"
    assert "doesn't cover jobs" in raises(lambda: R.sealed_key("jobs", "2", res["jobs"], legacy), R.Unproven)
    # a real change on top of the old seal is still a redeploy / tamper, never silently extended
    other = R.inventory_from(doc, {**res, "dashboards": {"lab_results": "d9"}})
    assert R.inventory_change(legacy, other)[0] == "tampered"
    assert R.sealed_key("jobs", "2", res["jobs"], live) == "lab_audit"   # after the confirmed seal: proven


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
