"""Tests for the simple install: two targets, one runner (shell and Git folder), preflight table and confirmation,
discovery, resume, the evidence schedule, the runner-made dashboard, the warehouse SQL backend and the ./lab CLI.
Run through: python3 src/lib/test_checks.py (no Databricks needed; tests that need databricks-sdk are reported as
skipped when it isn't installed)."""
import datetime as dt
import glob
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout, redirect_stderr
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner as R  # noqa: E402
import lab_cli as CLI  # noqa: E402
from test_runner import ACCOUNT, ROOT, NotFound, make, raises  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


def _needs_sdk():
    import importlib.util
    import unittest
    if importlib.util.find_spec("databricks") is None or importlib.util.find_spec("databricks.sdk") is None:
        raise unittest.SkipTest("databricks-sdk not installed")


def _wh(i, name, serverless=True, state="STOPPED"):
    return NS(id=i, name=name, enable_serverless_compute=serverless, state=NS(value=state))


# ---------------------------------------------------------------------------------------------- targets / bundle
def _yaml(path):
    import yaml
    return yaml.safe_load(open(os.path.join(REPO, path)))


def test_si_bundle_has_exactly_two_targets_and_no_workspace_or_mode():
    b = _yaml("databricks.yml")
    assert set(b["targets"]) == {"audit", "lab"}
    assert "workspace" not in b and not any("workspace" in (t or {}) for t in b["targets"].values())
    assert {"catalog", "prefix"} <= set(b["variables"])
    for gone in ("lab_mode", "mode", "schema", "resource_prefix", "persona_prefix", "clinician_sp", "pii_reader_sp",
                 "outsider_sp", "vs_endpoint", "agent_endpoint", "ka_endpoint", "warehouse_id"):
        assert gone not in b["variables"], gone
    for v in b["variables"].values():
        assert "default" in v                       # strict validation works without any --var
    assert b["include"] == ["resources/*.yml", "resources/lab/*.yml"]


def test_si_lab_resources_attach_only_to_the_lab_target_and_carry_no_identity():
    for f in glob.glob(os.path.join(REPO, "resources", "lab", "*.yml")):
        d = _yaml(os.path.relpath(f, REPO))
        assert set(d.get("targets") or {}) == {"lab"} and "resources" not in d, f
        text = open(f).read()
        for ident in ("run_as:", "grants:", "permissions:", "_sp}", "_group}"):
            assert ident not in text, (f, ident)
    for f in glob.glob(os.path.join(REPO, "resources", "*.yml")):
        assert "targets" not in _yaml(os.path.relpath(f, REPO)), f
    sch = _yaml("resources/lab.schema.yml")["resources"]["schemas"]["lab"]
    assert sch["name"] == "${var.prefix}_genai_${bundle.target}" and "grants" not in sch
    assert R.lab_schema("lab", "audit") == "lab_genai_audit" and R.lab_schema("abc", "lab") == "abc_genai_lab"
    audit = _yaml("resources/lab_audit.job.yml")["resources"]["jobs"]["lab_audit"]
    settings = next(t for t in audit["tasks"] if t["task_key"] == "settings")
    assert settings["notebook_task"]["base_parameters"]["mode"] == "${bundle.target}"


def test_si_old_scripts_and_overlays_are_gone():
    for p in ("scripts/bootstrap_personas.sh", "scripts/run_demo.sh", "scripts/run_audit.sh", "scripts/teardown.sh",
              "scripts/teardown_identities.sh", "scripts/export_results.sh", ".lab.env.example",
              "local.example/targets.yml", "src/notebooks/00_run_lab.py", "resources/demo"):
        assert not os.path.exists(os.path.join(REPO, p)), p
    assert os.access(os.path.join(REPO, "lab"), os.X_OK) and os.path.isfile(os.path.join(REPO, "RUN.py"))


# ---------------------------------------------------------------------------------------------- discovery
def test_si_warehouse_discovery():
    whs = [_wh("b2", "beta"), _wh("a1", "alpha"), _wh("c3", "classic", serverless=False, state="RUNNING"),
           _wh("d4", "delta", state="RUNNING")]
    assert R.pick_warehouse(whs)[0] == "d4"                                   # running serverless first
    assert R.pick_warehouse(whs[:2])[0] == "a1"                               # then by name
    assert R.pick_warehouse(whs, "b2")[0] == "b2"
    assert R.pick_warehouse(whs, "c3") == (None, "warehouse classic (c3) is not serverless")
    assert R.pick_warehouse(whs, "zz")[0] is None
    assert "no serverless" in R.pick_warehouse([whs[2]])[1]


def test_si_endpoint_discovery_touches_only_tagged_agents():
    ready = NS(ready=NS(value="READY"))
    ka = NS(name="ka-" + "0a1b2c3d" + "-endpoint", tags=[], state=ready)    # built at run time (share check)
    prod = NS(name="prod-agent", tags=[NS(key="team", value="x")], state=ready)
    synth = NS(name="synthetic-agent", tags=[NS(key="lab_synthetic", value="true")], state=ready)
    vs = [NS(name="vs2", endpoint_status=NS(state=NS(value="ONLINE"))),
          NS(name="vs1", endpoint_status=NS(state=NS(value="PROVISIONING")))]
    e = R.pick_endpoints("lab", vs, [prod, ka, synth])
    assert e["vs_endpoint"][0] == "vs2" and e["agent_endpoint"][0] == "synthetic-agent" and e["ka_endpoint"][0] == ka.name
    e = R.pick_endpoints("lab", [], [prod])
    assert e["vs_endpoint"] == ("", "no ONLINE vector search endpoint in this workspace")
    assert e["agent_endpoint"][0] == "" and "lab_synthetic=true" in e["agent_endpoint"][1]   # never the prod agent
    assert e["ka_endpoint"][0] == ""
    a = R.pick_endpoints("audit", None, None)
    assert set(a) == {"ka_endpoint"} and "couldn't list" in a["ka_endpoint"][1]               # audit: R-01 only


# ---------------------------------------------------------------------------------------------- resume, schedule
def test_si_resume_decision():
    plan = R.run_plan("demo")
    rows = [{"run_id": "s1", "step": s, "state": "SUCCESS", "ts": f"1-{i}", "generation": "g"}
            for i, (s, _) in enumerate(plan)]
    rows += [{"run_id": "s2", "step": "setup", "state": "SUCCESS", "ts": "2-0", "generation": "g"},
             {"run_id": "s2", "step": "persona_clinician", "state": "FAILED", "ts": "2-1", "generation": "g"}]
    assert R.resume_decision(rows, plan, "g") == ("s2", {"setup"})
    assert R.resume_decision(rows[:len(plan)], plan, "g") == (None, set())      # finished: a new suite
    assert R.resume_decision(rows, plan, "other") == (None, set())              # another generation: never resumed
    assert R.resume_decision([], plan, None) == (None, set())


def test_si_evidence_runs_once_about_a_day_later():
    at = R.evidence_at(dt.datetime(2026, 12, 31, 23, 59, 30, tzinfo=dt.timezone.utc))
    assert at == dt.datetime(2027, 1, 2, 0, 0, tzinfo=dt.timezone.utc)
    assert R.evidence_cron(at) == "0 0 0 2 1 ? 2027"                             # quartz, with the year: fires once


def test_si_schedule_and_unschedule_evidence():
    _needs_sdk()
    r, w, tables, fs, _ = make(action="run")
    del r.schedule_evidence                                   # the real methods
    r.generation(r._dep, create=True)
    updates = []
    job = NS(settings=NS(parameters=[NS(name="suite_run_id", default=""), NS(name="evidence_run_id", default=""),
                                     NS(name="persona_apps", default=""), NS(name="gateway_endpoint", default=""),
                                     NS(name="sealed_table_ids", default="{}")], schedule=None))

    def update(jid, new_settings=None, fields_to_remove=None):
        updates.append((jid, new_settings, fields_to_remove))
        job.settings.schedule = None if fields_to_remove else new_settings.schedule
    w.jobs = NS(get=lambda jid: job, update=update)
    r._dep.jobs["lab_evidence"] = "8"
    ident = {"apps": {"clinician": "a1", "pii_reader": "a2", "outsider": "a3"}}
    notes = []
    r.schedule_evidence(r._dep, "suite-x", ident, '{"t": "1"}', notes)
    assert not notes and len(updates) == 1
    jid, ns, _ = updates[0]
    d = {p.name: p.default for p in ns.parameters}
    assert jid == 8 and d["evidence_run_id"] == "suite-x" and d["persona_apps"] == "a1,a2,a3"
    assert d["sealed_table_ids"] == '{"t": "1"}' and d["suite_run_id"] == "" and len(d) == 5
    assert ns.schedule.quartz_cron_expression.endswith(str(R.evidence_at(R.now()).year))
    assert ns.schedule.timezone_id == "UTC"
    assert r.generation_record(r._dep)["evidence_schedule"]["suite"] == "suite-x"
    assert r.unschedule_evidence(r._dep) == "schedule removed (verified)"
    assert updates[-1][2] == ["schedule"] and r.unschedule_evidence(r._dep) == "no schedule"
    # a failure never blocks the run: it becomes a manual note
    w.jobs = NS(get=lambda jid: (_ for _ in ()).throw(RuntimeError("boom")))
    r.schedule_evidence(r._dep, "suite-y", ident, "{}", notes)
    assert notes and "Run now" in notes[0]


# ---------------------------------------------------------------------------------------------- preflight, confirm
def test_si_table_and_manual_lists():
    t = R.render_table([(R.ST_RUN, "catalog", "cat"), (R.ST_SKIP, "R-01", "no Knowledge Assistant endpoint")])
    lines = t.splitlines()
    assert lines[0].startswith("status") and "will SKIP" in lines[3] and "R-01" in lines[3]
    idx = R.manual_index(open(os.path.join(REPO, "docs", "manual-steps.md")).read())
    assert [m for m, _, _ in idx][:2] == ["M-01", "M-02"] and any(m == "M-04" for m, _, _ in idx)
    rows = [{"test_id": "G-02", "persona": "clinician", "status": "MANUAL", "observed": "attach the policy (M-04)"},
            {"test_id": "D-01", "persona": "clinician", "status": "PASS", "observed": "masked"}]
    assert R.manual_results(rows) == [("G-02/clinician", "attach the policy (M-04)")]


def _preflight_runner(target="audit", **kw):
    kw.setdefault("account_id", "" if target == "audit" else ACCOUNT)
    kw.setdefault("warehouse_id", "")                  # blank: the first available serverless warehouse
    r, w, tables, fs, calls = make(action="preflight", mode=target, **kw)
    del r.preflight
    r._wh = None
    w.catalogs = NS(get=lambda c: NS(name=c))
    w.warehouses = NS(list=lambda: [_wh("w9", "serverless one")])
    w.serving_endpoints = NS(list=lambda: [])
    w.vector_search_endpoints = NS(list_endpoints=lambda: [])
    w.workspace_settings_v2 = NS(get_public_workspace_setting=lambda k: (_ for _ in ()).throw(RuntimeError("x")))
    w.workspace.list = lambda path: (_ for _ in ()).throw(NotFound("no folder"))
    r._endpoints = None
    if target == "audit":
        r._dep = R.Deployment(root=ROOT, state_dir=ROOT + "/state", target="audit", jobs={"lab_audit": "2"},
                              schemas={"lab": "cat.lab_s"}, source_root=ROOT + "/files", audit_mode="audit")
    return r, w, tables, fs


def test_si_preflight_reads_only_and_lists_what_run_would_do():
    r, w, tables, fs = _preflight_runner("audit")
    logs = []
    r.log = logs.append
    rep = r.preflight()
    assert not rep["blockers"] and not fs.files and not tables.ops          # nothing written anywhere
    items = {i: (st, d) for st, i, d in rep["rows"]}
    assert items["SQL warehouse"][0] == R.ST_RUN and "w9" in items["SQL warehouse"][1]
    assert items["R-01"][0] == R.ST_SKIP and "Knowledge Assistant" in items["R-01"][1]
    assert items["suite"][1] == "start a new suite" and items["steps"][1] == "audit"
    assert items["manual steps"][0] == R.ST_MANUAL and "M-04" in items["manual steps"][1]
    assert "personas" not in items and "account_id" not in items and "evidence" not in items
    assert "PREFLIGHT" in logs[0] and "will SKIP" in logs[0]
    # not an admin, no warehouse: STOP rows, still nothing changed
    w.current_user = NS(me=lambda: NS(user_name="someone", groups=[]))
    r._me, r._wh = None, None
    w.warehouses = NS(list=lambda: [])
    rep = r.preflight()
    assert {i for _, i, _ in rep["blockers"]} == {"workspace admin", "SQL warehouse"} and not fs.files


def test_si_preflight_lab_needs_an_account_id_and_plans_the_personas():
    r, w, tables, fs = _preflight_runner("lab", account_id="")
    rep = r.preflight()
    assert "account_id" in {i for _, i, _ in rep["blockers"]}
    r2, w2, *_ = _preflight_runner("lab")
    w2.api_client = NS(do=lambda m, p, query=None, body=None: {"Resources": []})
    rep = r2.preflight()
    items = {i: (st, d) for st, i, d in rep["rows"]}
    assert rep["personas"] == "create" and items["personas"][1].startswith("create labtest-clinician")
    assert items["evidence"][0] == R.ST_RUN and "labtest_evidence" in items["evidence"][1]
    assert items["V-01, V-02"][0] == items["S-01"][0] == R.ST_SKIP
    # a same-name identity the lab didn't create: STOP before anything is created
    w2.api_client = NS(do=lambda m, p, query=None, body=None: {"Resources": [
        {"id": "7", "displayName": query["filter"].split('"')[1]}]})
    r2._endpoints = None
    assert "personas" in {i for _, i, _ in r2.preflight()["blockers"]}


def test_si_run_changes_nothing_without_confirmation_or_with_blockers():
    r, w, tables, fs, _ = make(action="run", mode="audit", account_id="", confirm="no")
    r._dep = R.Deployment(root=ROOT, state_dir=ROOT + "/state", target="audit", jobs={"lab_audit": "2"},
                          schemas={"lab": "cat.lab_s"}, source_root=ROOT + "/files", audit_mode="audit")
    r.run_job = lambda *a: (_ for _ in ()).throw(AssertionError("a job started"))
    assert isinstance(_exc(lambda: r.run()), R.NotConfirmed) and not fs.files and not tables.ops
    r.confirm = lambda text: False                       # the shell prompt answered no
    assert isinstance(_exc(lambda: r.run()), R.NotConfirmed) and not fs.files and not tables.ops
    r.confirm = lambda text: True
    r.preflight = lambda: {"blockers": [(R.ST_STOP, "catalog", "not readable")], "rows": []}
    assert "catalog: not readable" in raises(lambda: r.run()) and not fs.files and not tables.ops


def _exc(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return e
    raise AssertionError("expected an exception")


def test_si_uninstall_shows_the_plan_then_needs_confirmation():
    r, *_ = make(action="uninstall", confirm="no")
    seen = []
    r.teardown = lambda apply: seen.append(apply) or {}
    assert isinstance(_exc(lambda: r.uninstall()), R.NotConfirmed) and seen == [False]
    r.confirm = lambda text: True
    seen.clear()
    r.uninstall()
    assert seen == [False, True]


# ---------------------------------------------------------------------------------------------- dashboard
def test_si_dashboard_decisions():
    t = R.dashboard_title("labtest", "lab")
    assert R.dashboard_decision([], None, t) == ("create", None)
    assert R.dashboard_decision([{"id": "d1", "path": "p"}], {"id": "d1"}, t) == ("reuse", "d1")
    assert R.dashboard_decision([{"id": "d2", "path": "p"}], None, t)[0] == "manual"      # never adopted
    assert R.dashboard_decision([{"id": "d2", "path": "p"}], {"id": "d1"}, t)[0] == "manual"
    assert R.dashboard_decision([], {"id": "d1"}, t)[0] == "manual"
    rec = {"id": "d1", "title": t, "parent": ROOT}
    live = NS(display_name=t, parent_path=ROOT[len("/Workspace"):])
    assert R.dashboard_trash_check(rec, "d1", live) is None
    assert "name is now" in R.dashboard_trash_check(rec, "d1", NS(display_name="renamed", parent_path=ROOT))
    assert "moved" in R.dashboard_trash_check(rec, "d1", NS(display_name=t, parent_path="/Users/x"))
    assert "no creation record" in R.dashboard_trash_check({}, "d1", live)


def test_si_dashboard_created_once_recorded_and_trashed_only_if_unchanged():
    _needs_sdk()
    r, w, tables, fs, _ = make(action="run")
    del r.ensure_dashboard
    r.generation(r._dep, create=True)
    made, published, state = [], [], {"objs": [], "life": "ACTIVE", "name": None}

    def create(d, dataset_catalog=None, dataset_schema=None):
        made.append((d.display_name, d.warehouse_id, dataset_catalog, dataset_schema, d.parent_path))
        state["objs"] = [NS(object_type=NS(value="DASHBOARD"), path=f"{d.parent_path}/{d.display_name}.lvdash.json",
                            resource_id="d1")]
        state["name"] = d.display_name
        return NS(dashboard_id="d1")

    def trash(i):
        state["life"] = "TRASHED"
    w.workspace.list = lambda p: state["objs"]
    w.lakeview = NS(create=create, publish=lambda i, warehouse_id=None, embed_credentials=None: published.append(i),
                    get=lambda i: NS(warehouse_id="w1", display_name=state["name"], parent_path=ROOT[10:],
                                     lifecycle_state=NS(value=state["life"])), trash=trash)
    notes = []
    assert r.ensure_dashboard(r._dep, notes) == "d1" and not notes
    t = R.dashboard_title("labtest", "lab")
    assert made == [(t, "w1", "cat", "lab_s", ROOT[10:])] and published == ["d1"]
    rec = r.generation_record(r._dep)["dashboard"]
    assert rec["id"] == "d1" and rec["absent_before"] is True
    assert r.ensure_dashboard(r._dep, notes) == "d1" and len(made) == 1          # second run: reused
    assert ("runner_dashboard", "d1") in r.bundle_resources(r._dep, r.generation_record(r._dep))
    state["name"] = "renamed by someone"
    assert "not trashed" in raises(lambda: r._destroy("runner_dashboard", "d1", {"dashboard": rec}, None))
    state["name"] = t
    r._destroy("runner_dashboard", "d1", {"dashboard": rec}, None)
    assert state["life"] == "TRASHED"
    # a same-name dashboard without a record is never adopted (a manual note, the run goes on)
    r2, w2, *_ = make(action="run")
    del r2.ensure_dashboard
    r2.generation(r2._dep, create=True)
    w2.workspace.list = lambda p: state["objs"]
    notes2 = []
    assert r2.ensure_dashboard(r2._dep, notes2) is None and "never adopted" in notes2[0]


# ---------------------------------------------------------------------------------------------- warehouse SQL
def test_si_sql_params_and_rows():
    assert R.sql_param("a", 3) == {"name": "a", "value": "3", "type": "INT"}
    assert R.sql_param("b", True)["type"] == "BOOLEAN" and R.sql_param("c", None)["value"] is None
    ts = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)
    assert R.sql_param("d", ts) == {"name": "d", "value": ts.isoformat(), "type": "TIMESTAMP"}
    assert R.sql_param("e", "x'; DROP")["value"] == "x'; DROP"                  # values never enter the SQL text
    cols = [{"name": "layer", "type_name": "INT"}, {"name": "ok", "type_name": "BOOLEAN"},
            {"name": "s", "type_name": "STRING"}]
    assert R.sql_rows(cols, [["2", "true", None]]) == [{"layer": 2, "ok": True, "s": None}]


def test_si_warehouse_sql_polls_pages_and_raises_structured_errors():
    calls = []
    pages = {"/api/2.0/sql/statements/st1": {"statement_id": "st1", "status": {"state": "SUCCEEDED"},
                                             "manifest": {"schema": {"columns": [{"name": "n", "type_name": "INT"}]}},
                                             "result": {"data_array": [["1"]], "next_chunk_internal_link": "/c/1"}},
             "/c/1": {"data_array": [["2"]]}}

    def do(method, path, query=None, body=None):
        calls.append((method, path, body))
        if method == "POST":
            if "DROP" in body["statement"]:
                return {"statement_id": "x", "status": {"state": "FAILED", "error": {
                    "error_code": "TABLE_OR_VIEW_NOT_FOUND", "message": "nope"}}}
            return {"statement_id": "st1", "status": {"state": "PENDING"}}
        return pages[path]
    sql = R.WarehouseSql(NS(api_client=NS(do=do)), lambda: "w9", sleep=lambda s: None)
    assert sql.run("SELECT :a", {"a": 1}, catalog="c", schema="s") == [{"n": 1}, {"n": 2}]
    body = calls[0][2]
    assert body["warehouse_id"] == "w9" and body["catalog"] == "c" and body["schema"] == "s"
    assert body["parameters"] == [{"name": "a", "value": "1", "type": "INT"}] and body["format"] == "JSON_ARRAY"
    e = _exc(lambda: sql.run("DROP TABLE x"))
    assert isinstance(e, R.SqlError) and e.error_code == "TABLE_OR_VIEW_NOT_FOUND"
    from checks import is_not_found
    assert is_not_found(e)                                                     # structured, like Spark's errors


def test_si_tables_adapter_works_on_either_backend():
    ran = []

    class FakeSql:
        def run(self, statement, args=None, catalog=None, schema=None):
            ran.append((statement, args))
            return [{"key": "k", "value": "v"}] if statement.startswith("SHOW") else []

        def exists(self, full):
            return True
    t = R.Tables(FakeSql())
    assert t.props("a.b.c") == {"k": "v"} and t.exists("a.b.c")
    t.insert("a.b.c", {"x": 1})
    assert ran[-1] == ("INSERT INTO `a`.`b`.`c` (`x`) VALUES (:v_x)", {"v_x": 1})
    spark_calls = []
    spark = NS(sql=lambda s, args=None: spark_calls.append((s, args)) or NS(collect=lambda: []),
               catalog=NS(tableExists=lambda f: False))
    t2 = R.Tables(spark)                                                       # a Spark session is wrapped
    assert not t2.exists("a.b.c") and t2.rows("a.b.c", {"k": "v"}) == []
    assert spark_calls == [("SELECT * FROM `a`.`b`.`c` WHERE `k` = :w_k", {"w_k": "v"})]


# ---------------------------------------------------------------------------------------------- ./lab CLI
def test_si_cli_arguments():
    a = CLI.parse_args(["install", "lab", "--catalog", "c", "-p", "prof"])
    assert (a.command, a.target, a.catalog, a.profile) == ("install", "lab", "c", "prof")
    assert CLI.parse_args(["run", "-t", "audit"]).target == "audit"
    assert CLI.parse_args(["uninstall", "--plan", "--yes"]).plan
    for bad in (["install"], ["install", "demo"], ["deploy"], ["run", "-p", "a b"], ["run", "lab", "-t", "audit"]):
        with redirect_stderr(io.StringIO()):
            try:
                CLI.parse_args(bad)
                assert False, bad
            except SystemExit:
                pass


def test_si_cli_settings_and_bundle_commands():
    with tempfile.TemporaryDirectory() as d:
        assert CLI.current_target(d) is None and CLI.load_settings(d, "lab") == {}
        CLI.save_settings(d, "lab", {"catalog": "c", "prefix": "p1"})
        assert CLI.current_target(d) == "lab" and CLI.load_settings(d, "lab")["catalog"] == "c"
        assert CLI.settings_file(d, "lab").endswith(os.path.join(".databricks", "lab", "lab.json"))
    args = CLI.parse_args(["run", "--prefix", "p2"])
    s = CLI.merged_settings(args, {"catalog": "c", "prefix": "p1", "junk": "x"})
    assert s["prefix"] == "p2" and s["catalog"] == "c" and "junk" not in s
    cfg = CLI.config_for("uninstall", "audit", {"catalog": "c", "prefix": "p1"}, confirm=False)
    assert cfg.action == "uninstall" and cfg.target == "audit" and cfg.confirm is False
    assert CLI.config_for("install", "lab", {"catalog": "c"}).action == "preflight"
    v, dep = CLI.bundle_commands("lab", "prof", {"catalog": "c", "prefix": "p1"})
    assert v[:4] == ["databricks", "bundle", "validate", "--strict"] and dep[:3] == ["databricks", "bundle", "deploy"]
    assert v[4:] == dep[3:] == ["-t", "lab", "-p", "prof", "--var", "catalog=c", "--var", "prefix=p1"]
    assert "-p" not in CLI.bundle_commands("audit", None, {"catalog": "c", "prefix": "p"})[0]


def test_si_cli_install_validates_then_deploys_and_saves_the_warehouse():
    with tempfile.TemporaryDirectory() as d:
        ran = []
        w = NS(warehouses=NS(list=lambda: [_wh("w5", "serverless")]), config=NS(account_id=ACCOUNT))
        orig = (CLI.workspace_client, CLI.shutil.which)
        CLI.workspace_client, CLI.shutil.which = (lambda p: w), (lambda x: "/bin/databricks")
        try:
            args = CLI.parse_args(["install", "lab", "--catalog", "c", "--yes", "-p", "prof"])
            with redirect_stdout(io.StringIO()):
                assert CLI.install(args, d, run=lambda cmd, cwd=None: ran.append(cmd) or NS(returncode=0)) == 0
            assert [c[2] for c in ran] == ["validate", "deploy"]
            s = CLI.load_settings(d, "lab")
            assert s["warehouse_id"] == "w5" and s["account_id"] == ACCOUNT and s["profile"] == "prof"
            # a failed validate stops before deploy
            ran.clear()
            with redirect_stdout(io.StringIO()):
                msg = raises(lambda: CLI.install(args, d, run=lambda cmd, cwd=None: ran.append(cmd) or
                                                 NS(returncode=1)))
            assert "failed" in msg and [c[2] for c in ran] == ["validate"]
            bad = CLI.parse_args(["install", "lab", "--catalog", "a`b", "--yes"])
            assert raises(lambda: CLI.install(bad, d), R.ConfigError)
        finally:
            CLI.workspace_client, CLI.shutil.which = orig


def test_si_cli_needs_an_install_first_and_exports_without_overwriting():
    with tempfile.TemporaryDirectory() as d:
        with redirect_stderr(io.StringIO()) as err:
            assert CLI.main(["run"], root=d) == 1
        assert "./lab install" in err.getvalue()
        rows = [{"test_id": "P-01", "persona": "admin", "status": "PASS", "suite_run_id": "suite-1"}]
        a, b = CLI.export_local(d, "audit", rows), CLI.export_local(d, "audit", rows)
        assert a.endswith("results-audit-suite-1.csv") and b.endswith("results-audit-suite-1-2.csv")
        meta = json.load(open(b[:-4] + ".meta.json"))
        assert meta["rows"] == 1 and meta["suite_run_ids"] == ["suite-1"] and len(meta["sha256"]) == 64
        assert CLI.export_local(d, "audit", []) is None
