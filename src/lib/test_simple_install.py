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


class _Jobs:
    """jobs.get / jobs.update fake for the evidence job: parameters and schedule, with optional rejection or a
    read-back that doesn't show what was set."""

    def __init__(self, reject_schedule=False, reject_params=False, drop_params=False, drop_schedule=False):
        self.params = {"suite_run_id": "", "evidence_run_id": "", "persona_apps": "", "gateway_endpoint": "",
                       "sealed_table_ids": "{}"}
        self.schedule, self.updates = None, []
        self.reject_schedule, self.reject_params = reject_schedule, reject_params
        self.drop_params, self.drop_schedule = drop_params, drop_schedule

    def get(self, jid):
        return NS(settings=NS(parameters=[NS(name=k, default=v) for k, v in self.params.items()],
                              schedule=self.schedule))

    def update(self, jid, new_settings=None, fields_to_remove=None):
        self.updates.append((jid, new_settings, fields_to_remove))
        if fields_to_remove:
            self.schedule = None
            return
        if new_settings.parameters is not None:
            if self.reject_params:
                raise RuntimeError("INVALID_PARAMETER_VALUE: parameters")
            if not self.drop_params:
                self.params = {p.name: p.default for p in new_settings.parameters}
        if new_settings.schedule is not None:
            if self.reject_schedule:
                raise RuntimeError("INVALID_PARAMETER_VALUE: cron")
            if not self.drop_schedule:
                self.schedule = new_settings.schedule


IDENT = {"apps": {"clinician": "a1", "pii_reader": "a2", "outsider": "a3"}}


def _sched_runner(jobs):
    r, w, tables, fs, _ = make(action="run")
    del r.schedule_evidence                                   # the real method
    r.generation(r._dep, create=True)
    w.jobs = jobs
    r._dep.jobs["lab_evidence"] = "8"
    return r


def test_si_schedule_and_unschedule_evidence():
    _needs_sdk()
    jobs = _Jobs()
    r = _sched_runner(jobs)
    notes = []
    r.schedule_evidence(r._dep, "suite-x", IDENT, '{"t": "1"}', notes)
    assert not notes and len(jobs.updates) == 2                                # parameters, then schedule
    assert jobs.updates[0][1].schedule is None and jobs.updates[1][1].parameters is None
    assert jobs.params["evidence_run_id"] == "suite-x" and jobs.params["persona_apps"] == "a1,a2,a3"
    assert jobs.params["sealed_table_ids"] == '{"t": "1"}' and jobs.params["suite_run_id"] == ""
    assert jobs.schedule.quartz_cron_expression.endswith(str(R.evidence_at(R.now()).year))
    rec = r.generation_record(r._dep)["evidence_schedule"]
    assert rec["suite"] == "suite-x" and rec["verified"] is True
    # a later suite replaces the pending run: warned
    notes = []
    r.schedule_evidence(r._dep, "suite-y", IDENT, "{}", notes)
    assert "suite-x" in notes[0] and "replaced" in notes[0]
    assert r.generation_record(r._dep)["evidence_schedule"]["suite"] == "suite-y"
    assert r.unschedule_evidence(r._dep) == "schedule removed (verified)"
    assert jobs.updates[-1][2] == ["schedule"] and r.unschedule_evidence(r._dep) == "no schedule"


def test_si_evidence_schedule_recorded_only_when_verified():
    _needs_sdk()
    # rejected schedule: nothing recorded, 'not scheduled', parameters verified -> Run now is mentioned
    jobs = _Jobs(reject_schedule=True)
    r = _sched_runner(jobs)
    notes = []
    r.schedule_evidence(r._dep, "suite-x", IDENT, "{}", notes)
    assert "evidence_schedule" not in r.generation_record(r._dep)
    assert "not scheduled" in notes[0] and "./lab evidence" in notes[0] and "verified to point at suite suite-x" in notes[0]
    # schedule accepted but not visible on read-back: not recorded either
    r2 = _sched_runner(_Jobs(drop_schedule=True))
    n2 = []
    r2.schedule_evidence(r2._dep, "suite-x", IDENT, "{}", n2)
    assert "evidence_schedule" not in r2.generation_record(r2._dep) and "didn't read back" in n2[0]
    # parameters not visible on read-back: no schedule is set, and nothing claims they point at the suite
    j3 = _Jobs(drop_params=True)
    r3 = _sched_runner(j3)
    n3 = []
    r3.schedule_evidence(r3._dep, "suite-x", IDENT, "{}", n3)
    assert j3.schedule is None and len(j3.updates) == 1
    assert "not scheduled" in n3[0] and "point at" not in n3[0] and "evidence_schedule" not in \
        r3.generation_record(r3._dep)
    # parameters rejected: same, and an earlier (now stale) record is dropped
    j4 = _Jobs()
    r4 = _sched_runner(j4)
    r4.schedule_evidence(r4._dep, "suite-a", IDENT, "{}", [])
    j4.reject_params = True
    n4 = []
    r4.schedule_evidence(r4._dep, "suite-b", IDENT, "{}", n4)
    assert "point at" not in n4[0]
    # the earlier verified schedule was never removed: its record stays, and the note says it is what is live
    assert r4.generation_record(r4._dep)["evidence_schedule"]["suite"] == "suite-a"
    assert "Active now: the earlier verified schedule" in n4[0] and "collects evidence for suite-a" in n4[0]
    # parameters moved to suite-c but its schedule is rejected: still the earlier schedule, now for suite-c's params
    j4.reject_params, j4.reject_schedule = False, True
    n6 = []
    r4.schedule_evidence(r4._dep, "suite-c", IDENT, "{}", n6)
    assert r4.generation_record(r4._dep)["evidence_schedule"]["suite"] == "suite-a"
    assert "collects evidence for suite-c" in n6[0]
    # nothing live at all
    j4.schedule = None
    n7 = []
    r4.schedule_evidence(r4._dep, "suite-d", IDENT, "{}", n7)
    assert "no evidence run is scheduled" in n7[0]
    # any failure is a note: the run is never blocked
    r5 = _sched_runner(NS(get=lambda jid: (_ for _ in ()).throw(RuntimeError("boom"))))
    n5 = []
    r5.schedule_evidence(r5._dep, "suite-x", IDENT, "{}", n5)
    assert "not scheduled" in n5[0]


def test_si_finished_suite():
    plan = R.run_plan("demo")
    full = [{"run_id": "s1", "step": s, "state": "SUCCESS", "ts": f"1-{i}", "generation": "g"}
            for i, (s, _) in enumerate(plan)]
    part = [{"run_id": "s2", "step": "setup", "state": "SUCCESS", "ts": "2-0", "generation": "g"}]
    assert R.finished_suite(full + part, plan, "g") == "s1"          # the unfinished s2 is not it
    assert R.finished_suite(part, plan, "g") is None and R.finished_suite(full, plan, "other") is None


def test_si_evidence_action_uses_the_latest_finished_suite():
    r, w, tables, fs, _ = make(action="evidence")
    r._dep.jobs["lab_evidence"] = "8"
    r.personas = lambda st=None: IDENT
    r.require_sealed_results_ids = lambda dep: '{"suite_runs": "t1"}'
    r.latest_finished_suite = lambda dep: "suite-done"
    ran = []
    r.run_job = lambda key, params: ran.append((key, params)) or {"state": "SUCCESS", "run_id": 1, "url": "u"}
    r.evidence()
    key, p = ran[0]
    assert key == "lab_evidence" and p["evidence_run_id"] == "suite-done" and p["persona_apps"] == "a1,a2,a3"
    assert p["sealed_table_ids"] == '{"suite_runs": "t1"}' and p["suite_run_id"].startswith("suite-")
    ran.clear()
    r.confirm = lambda text: False
    assert isinstance(_exc(lambda: r.evidence()), R.NotConfirmed) and not ran
    r.latest_finished_suite = lambda dep: None
    r.confirm = None
    assert "no finished suite" in raises(lambda: r.evidence()) and not ran
    ra, *_ = make(action="evidence", mode="audit", account_id="")
    ra._dep = R.Deployment(root=ROOT, state_dir=ROOT + "/state", target="audit", jobs={"lab_audit": "2"},
                           schemas={"lab": "cat.lab_s"}, source_root=ROOT + "/files", audit_mode="audit")
    assert "no evidence run" in raises(lambda: ra.evidence())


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
    assert "the record says" in R.dashboard_trash_check(rec, "d1", NS(display_name=t, parent_path="/Users/x"))
    for missing in (None, "", "/"):                       # a folder that can't be read never matches (item 2)
        assert "can't be matched" in R.dashboard_trash_check(rec, "d1", NS(display_name=t, parent_path=missing))
    assert R.dashboard_trash_check({**rec, "parent": ""}, "d1", live)               # a record without a folder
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
        w = NS(warehouses=NS(list=lambda: [_wh("w5", "serverless")]), config=NS(account_id=ACCOUNT, host="https://x"),
               current_user=NS(me=lambda: NS(user_name="someone")))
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


# ---------------------------------------------------------------------------------------------- review fixes
WS_ROOT = ROOT[len("/Workspace"):]
DEPLOY_DOC = {"version": 1, "seq": 3, "id": "dep-1", "files": [
    {"local_path": "databricks.yml", "is_notebook": False},
    {"local_path": "src/notebooks/20_audit_settings.py", "is_notebook": True}]}
TITLE = "GenAI governance lab – results (labtest, lab)"


def _folder(extra=()):
    """A deployment folder as the Workspace API lists it (shape seen in real CLI deployments): bundle state, an empty
    artifacts/.internal, synced lab files, runner records and the runner's dashboard."""
    objs = [(f"{WS_ROOT}/state", "DIRECTORY", None), (f"{WS_ROOT}/state/deployment.json", "FILE", None),
            (f"{WS_ROOT}/state/terraform.tfstate", "FILE", None), (f"{WS_ROOT}/state/metadata.json", "FILE", None),
            (f"{WS_ROOT}/artifacts", "DIRECTORY", None), (f"{WS_ROOT}/artifacts/.internal", "DIRECTORY", None),
            (f"{WS_ROOT}/files", "DIRECTORY", None), (f"{WS_ROOT}/files/src", "DIRECTORY", None),
            (f"{WS_ROOT}/files/src/notebooks", "DIRECTORY", None),
            (f"{WS_ROOT}/files/src/notebooks/20_audit_settings", "NOTEBOOK", None),
            (f"{WS_ROOT}/files/databricks.yml", "FILE", None), (f"{WS_ROOT}/runner", "DIRECTORY", None),
            (f"{WS_ROOT}/runner/generation.json", "FILE", None),
            (f"{WS_ROOT}/{TITLE}.lvdash.json", "DASHBOARD", "d1")]
    return objs + list(extra)


RECORDED = R.deployed_objects(DEPLOY_DOC)
DASH = {"d1": f"{TITLE}.lvdash.json"}


def test_si_deployed_objects_come_from_the_bundle_record():
    assert RECORDED["files/src/notebooks/20_audit_settings"] == "NOTEBOOK" and RECORDED["files/databricks.yml"] == "FILE"
    assert RECORDED["state/deployment.json"] == "FILE" and "state/unowned.txt" not in RECORDED
    assert R.deployed_objects(None) == {} and R.deployed_objects({"files": []}) == {}      # no deployment ID
    bad = R.deployed_objects({"id": "x", "files": [{"local_path": "../escape"}, {"local_path": "/abs"},
                                                   {"local_path": "a//b"}]})
    assert not [k for k in bad if k.startswith("files/")]


def test_si_folder_positive_case_deletes_exactly_the_recorded_content():
    delete, manual = R.folder_decisions(_folder(), ROOT, RECORDED, DASH)
    assert not manual
    paths = [p for p, _ in delete]
    n_files = sum(1 for _, t, _ in _folder() if t != "DIRECTORY")
    assert all(t != "DIRECTORY" for _, t in delete[:n_files]) and all(t == "DIRECTORY" for _, t in delete[n_files:])
    assert paths[-1] == WS_ROOT and paths.index(f"{WS_ROOT}/files/src/notebooks") < paths.index(f"{WS_ROOT}/files/src")
    assert paths.index(f"{WS_ROOT}/artifacts/.internal") < paths.index(f"{WS_ROOT}/artifacts")


def test_si_folder_reviewer_reproductions_are_kept_for_manual_review():
    for extra in ((f"{WS_ROOT}/state/unowned.txt", "FILE", None),                 # reproduction 1: under state/
                  (f"{WS_ROOT}/artifacts/private-notebook", "NOTEBOOK", None),    # reproduction 2: under artifacts/
                  (f"{WS_ROOT}/files/unowned-empty-folder", "DIRECTORY", None)):  # reproduction 3: an empty folder
        delete, manual = R.folder_decisions(_folder([extra]), ROOT, RECORDED, DASH)
        assert len(manual) == 1 and extra[0] in manual[0], (extra, manual)
    for extra, why in (
            ((f"{WS_ROOT}/{TITLE}.lvdash.json", "DASHBOARD", "d9"), "not a dashboard the lab recorded"),
            ((f"{WS_ROOT}/resources/{TITLE}.lvdash.json", "DASHBOARD", "d1"), "not a dashboard the lab recorded"),
            ((f"{WS_ROOT}/files/src/notebooks/old_notebook", "NOTEBOOK", None), "not recorded"),
            ((f"{WS_ROOT}/files/databricks", "NOTEBOOK", None), "not recorded"),
            ((f"{WS_ROOT}/runner/other.json", "FILE", None), "not recorded"),
            ((f"{WS_ROOT}/state/deploy.lock", "FILE", None), "not recorded"),
            ((f"{WS_ROOT}/mine", "DIRECTORY", None), "expected paths"),
            (("/Users/elsewhere/x", "FILE", None), "outside")):
        _, manual = R.folder_decisions(_folder([extra]), ROOT, RECORDED, DASH)
        assert manual and why in manual[0], (extra, manual)
    # a synced file recorded as a notebook but now a plain file (or the reverse) is not the recorded object
    _, manual = R.folder_decisions([(f"{WS_ROOT}/files/databricks.yml", "NOTEBOOK", None)], ROOT, RECORDED, DASH)
    assert "recorded as FILE" in manual[0]
    # without the bundle's record nothing synced is provable
    _, manual = R.folder_decisions(_folder(), ROOT, {}, DASH)
    assert len(manual) == 7 and all("state/" in m or "files/" in m for m in manual)       # files and their folders


def _folder_runner(extra=(), deploy_doc=DEPLOY_DOC, gen_dep_id="dep-1"):
    r, w, tables, fs, _ = make()
    if deploy_doc is not None:
        fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(deploy_doc)
    listing = {}
    for path, t, rid in _folder(extra):
        listing.setdefault(path.rsplit("/", 1)[0], []).append(NS(path=path, object_type=NS(value=t),
                                                                  resource_id=rid))
    gone, deleted = set(), []

    def delete(p, **kw):
        deleted.append((p, kw))
        gone.add(p)
    w.workspace = NS(get_status=lambda p: (_ for _ in ()).throw(NotFound(p)) if p in gone
                     else NS(object_type=NS(value="DIRECTORY")),
                     list=lambda p: [] if p in gone else listing.get(p, []), delete=delete)
    cp = {"dashboard": {"id": "d1", "title": TITLE}, "deployment": {"dashboards": {}},
          "bundle_deployment_id": gen_dep_id}
    return r, cp, deleted


def test_si_folder_destroy_deletes_nothing_when_anything_is_unproven():
    for extra in ([(f"{WS_ROOT}/state/unowned.txt", "FILE", None)],
                  [(f"{WS_ROOT}/artifacts/private-notebook", "NOTEBOOK", None)],
                  [(f"{WS_ROOT}/files/unowned-empty-folder", "DIRECTORY", None)]):
        r, cp, deleted = _folder_runner(extra)
        msg = raises(lambda: r._destroy("bundle_folder", ROOT, cp, None))
        assert extra[0][0] in msg and "kept" in msg and not deleted, (extra, deleted)
    # the bundle record belongs to another deployment (not this generation's): nothing synced is provable
    r, cp, deleted = _folder_runner(gen_dep_id="dep-OTHER")
    assert "not recorded" in raises(lambda: r._destroy("bundle_folder", ROOT, cp, None)) and not deleted
    r, cp, deleted = _folder_runner(deploy_doc=None)
    assert "not recorded" in raises(lambda: r._destroy("bundle_folder", ROOT, cp, None)) and not deleted


def test_si_folder_destroy_positive_case_is_never_recursive():
    r, cp, deleted = _folder_runner()
    r._destroy("bundle_folder", ROOT, cp, None)
    assert deleted and all(not kw for _, kw in deleted) and deleted[-1][0] == WS_ROOT
    assert {p for p, _ in deleted} == {ws for ws, _, _ in _folder()} | {WS_ROOT}


def test_si_generation_records_the_bundle_deployment_id():
    r, w, tables, fs, _ = make(action="run")
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(DEPLOY_DOC)
    r.generation(r._dep, create=True)
    assert r.generation_record(r._dep)["bundle_deployment_id"] == "dep-1"


def test_si_warehouse_can_use_granted_with_receipts_and_removed_exactly():
    _needs_sdk()
    r, w, tables, fs, _ = make(action="run")
    st = r.store(create_generation=True)
    st.open(create=True)
    acl = {"warehouses": [NS(group_name="labtest_outsiders", user_name=None, service_principal_name=None,
                             all_permissions=[NS(permission_level=NS(value="CAN_MANAGE"), inherited=False)]),
                          NS(user_name="owner", group_name=None, service_principal_name=None,
                             all_permissions=[NS(permission_level=NS(value="IS_OWNER"), inherited=False)])]}

    def update(otype, oid, access_control_list=None):
        for req in access_control_list:
            acl[otype].append(NS(group_name=req.group_name, user_name=None, service_principal_name=None,
                                 all_permissions=[NS(permission_level=req.permission_level, inherited=False)]))

    def set_(otype, oid, access_control_list=None):
        acl[otype] = [NS(group_name=q_.group_name, user_name=q_.user_name,
                         service_principal_name=q_.service_principal_name,
                         all_permissions=[NS(permission_level=q_.permission_level, inherited=False)])
                      for q_ in access_control_list]
    w.permissions = NS(get=lambda otype, oid: NS(access_control_list=list(acl[otype])), update=update, set=set_)
    live = {"g1": "labtest_clinicians", "g2": "labtest_pii_readers", "g3": "labtest_outsiders"}   # SCIM id -> name

    def get_group(gid):
        if gid not in live:
            raise NotFound(f"group {gid}")
        return NS(id=gid, display_name=live[gid])
    w.groups = NS(list=lambda filter=None: [NS(id=i, display_name=n) for i, n in live.items()
                                            if f'"{n}"' in (filter or "")], get=get_group)
    groups = {"clinicians": "labtest_clinicians", "pii_readers": "labtest_pii_readers",
              "all_facilities": "labtest_all_facilities", "outsiders": "labtest_outsiders"}
    added = r.grant_warehouse_use(groups, st)
    assert added == ["labtest_clinicians", "labtest_pii_readers"]                    # outsiders already had an entry
    recs = [x for x in st.receipts() if x["kind"] == "acl"]
    assert {x["role"] for x in recs} == {"warehouses|w1|clinicians", "warehouses|w1|pii_readers"}
    assert all(R.receipt_proof_ok(x) and R.acl_level(x) == "CAN_USE" for x in recs)
    assert {x["scim_id"] for x in recs} == {"g1", "g2"}                               # the immutable group IDs
    assert {json.loads(x["proof"])["principal_id"] for x in recs} == {"g1", "g2"}
    assert r.grant_warehouse_use(groups, st) == []                                    # idempotent, no new receipt
    assert len([x for x in st.receipts() if x["kind"] == "acl"]) == 2
    rec = next(x for x in recs if x["role"].endswith("clinicians"))
    assert r._receipt_decision(rec)[0] == "remove"
    # the group was renamed, or deleted and another group created under its name: manual review, ACL untouched
    before = [(a.group_name, a.all_permissions) for a in acl["warehouses"]]
    live["g1"] = "renamed_clinicians"
    live["g7"] = "labtest_clinicians"
    for case in ("renamed, another group took the name", "deleted, another group took the name"):
        act, why = r._receipt_decision(rec)
        assert act == "unresolved" and "manual review" in why, (case, why)
        ok, why = r._remove_acl_entry(rec)
        assert not ok and "manual review" in why
        assert [(a.group_name, a.all_permissions) for a in acl["warehouses"]] == before      # nothing changed
        live.pop("g1", None)                                 # second case: the recorded group is gone
    live.pop("g7")
    live["g1"] = "labtest_clinicians"
    live["g8"] = "labtest_clinicians"                        # two groups with the name: not provable either
    assert r._receipt_decision(rec)[0] == "unresolved"
    live.pop("g8")
    ok, why = r._remove_acl_entry(rec)
    assert ok, why
    left = {(a.group_name or a.user_name): [p.permission_level for p in a.all_permissions] for a in acl["warehouses"]}
    assert "labtest_clinicians" not in left and "labtest_pii_readers" in left and "labtest_outsiders" in left
    assert "owner" in left                                                            # other entries untouched
    # (the ACL mixes user and group entries: comparing them must not fail on the absent names)
    # a changed entry is never removed
    other = next(x for x in recs if x["role"].endswith("pii_readers"))
    for a in acl["warehouses"]:
        if a.group_name == "labtest_pii_readers":
            a.all_permissions = [NS(permission_level=NS(value="CAN_MANAGE"), inherited=False)]
    assert r._receipt_decision(other)[0] == "unresolved"
    # receipts written before CAN_USE existed still read as the service principal's CAN_READ
    old = {"kind": "acl", "application_id": "app1", "proof": json.dumps(
        {"confirmed_absent_before": True, "before": [], "after": ["CAN_READ"]})}
    assert R.receipt_proof_ok(old) and R.acl_principal(old) == ("service_principal", "app1")
    assert not R.receipt_proof_ok({**old, "proof": json.dumps({"confirmed_absent_before": True, "before": [],
                                                                "after": ["CAN_MANAGE"], "level": "CAN_MANAGE"})})


def test_si_preflight_stops_when_the_warehouse_acl_cannot_be_managed():
    r, w, tables, fs = _preflight_runner("lab")
    w.api_client = NS(do=lambda m, p, query=None, body=None: {"Resources": []})
    w.current_user = NS(me=lambda: NS(user_name="someone", groups=[NS(display="admins")]))
    w.permissions = NS(get=lambda otype, oid: (_ for _ in ()).throw(PermissionError("PERMISSION_DENIED")))
    rows = {i: (st, d) for st, i, d in r.preflight()["rows"]}
    assert rows["warehouse access"][0] == R.ST_STOP and "can't read the permissions" in rows["warehouse access"][1]
    r2, w2, *_ = _preflight_runner("lab")
    w2.api_client = w.api_client
    w2.permissions = NS(get=lambda otype, oid: NS(access_control_list=[]))
    rows = {i: (st, d) for st, i, d in r2.preflight()["rows"]}
    assert rows["warehouse access"][0] == R.ST_RUN and not fs.files


def test_si_persona_probe_guards_the_warehouse_lookup():
    src = open(os.path.join(REPO, "src", "notebooks", "30_persona_probe.py")).read()
    i = src.index("WH_ERR = None")
    guard = src[i:src.index("def mcp(")]
    assert "try:" in guard and "w.warehouses.get(WH)" in guard and "except Exception" in guard
    assert "w.warehouses.get(WH)" not in src[:i]                                     # no unguarded lookup before it
    t2 = src[src.index("    if WH_ERR:"):]
    assert 'rec.record("T-02", "SKIP"' in t2 and "CAN_USE" in t2


def test_si_install_previews_and_needs_confirmation():
    with tempfile.TemporaryDirectory() as d:
        ran = []
        w = NS(warehouses=NS(list=lambda: [_wh("w5", "serverless")]), config=NS(account_id=ACCOUNT, host="https://x"),
               current_user=NS(me=lambda: NS(user_name="someone")))
        orig = (CLI.workspace_client, CLI.shutil.which, CLI.confirmer, sys.stdin)
        CLI.workspace_client, CLI.shutil.which = (lambda p: w), (lambda x: "/bin/databricks")
        try:
            # non-interactive without --yes: refused before anything
            sys.stdin = io.StringIO()
            args = CLI.parse_args(["install", "lab", "--catalog", "c"])
            assert "--yes" in raises(lambda: CLI.install(args, d, run=lambda c, cwd=None: ran.append(c)))
            assert not ran and CLI.load_settings(d, "lab") == {}
            # declined at the preview: nothing deployed, nothing saved
            CLI.confirmer = lambda a: (lambda text: False)
            args.yes = True                                       # skip the questions, still ask the final confirm
            out = io.StringIO()
            with redirect_stdout(out):
                e = _exc(lambda: CLI.install(args, d, run=lambda c, cwd=None: ran.append(c)))
            assert isinstance(e, R.NotConfirmed) and not ran and CLI.load_settings(d, "lab") == {}
            text = out.getvalue()
            for want in ("INSTALL PREVIEW", "https://x as someone", "c.lab_genai_lab, c.lab_genai_lab_tools",
                         "lab_setup", "lab_persona_outsider", "lab_evidence", "lab_teardown", "c.lab_genai_lab.lab_chat",
                         "no personas, grants or ACLs", "w5"):
                assert want in text, want
        finally:
            CLI.workspace_client, CLI.shutil.which, CLI.confirmer, sys.stdin = orig
    cfg = CLI.config_for("install", "audit", {"catalog": "c", "prefix": "p1", "warehouse_id": "w"})
    prev = CLI.install_preview("audit", cfg, "h", "u", "n")
    assert "p1_audit" in prev and "p1_setup" not in prev and "model service" not in prev


def _pin_check(python, pins_text):
    import subprocess
    fn = open(os.path.join(REPO, "lab")).read()
    fn = fn[fn.index("pinned_ok() {"):]
    fn = fn[:fn.index("\n}\n") + 3]
    with tempfile.TemporaryDirectory() as d:
        pins = os.path.join(d, "constraints.txt")
        open(pins, "w").write(pins_text)
        return subprocess.run(["sh", "-c", fn + f'PINS="{pins}"; pinned_ok "$1"', "sh", python]).returncode == 0


def test_si_wrapper_needs_python_310_and_the_pinned_versions():
    text = open(os.path.join(REPO, "lab")).read()
    assert "sys.version_info < (3, 10)" in text and "(3, 9)" not in text
    from importlib.metadata import PackageNotFoundError, version
    try:
        have = {"databricks-sdk": version("databricks-sdk"), "pyyaml": version("pyyaml")}
    except PackageNotFoundError:
        have = None
    if have:
        exact = f"databricks-sdk=={have['databricks-sdk']}\npyyaml=={have['pyyaml']}\n"
        assert _pin_check(sys.executable, exact) == (sys.version_info >= (3, 10))
    assert not _pin_check(sys.executable, "databricks-sdk==0.0.1\npyyaml==0.0.1\n")      # wrong version: bootstrap
    assert not _pin_check(sys.executable, "")                                             # no pins: bootstrap


def test_si_agent_acl_rechecks_the_tag_on_the_live_endpoint():
    from checks import lab_synthetic_tag
    assert lab_synthetic_tag(NS(tags=[NS(key="lab_synthetic", value="true")])) == "true"
    assert lab_synthetic_tag(NS(tags=[NS(key="team", value="x")])) is None and lab_synthetic_tag(NS(tags=None)) is None
    src = open(os.path.join(REPO, "src", "notebooks", "17_genai_setup.py")).read()
    fn = src[src.index("def agent_acl():"):src.index('step("agent_endpoint_id", agent_acl)')]
    assert fn.index("lab_synthetic_tag(ep)") < fn.index("add_acl_entries(")              # checked before any change


def test_si_docs_and_gitignore():
    assert ".lab.env" in open(os.path.join(REPO, ".gitignore")).read().split()
    for doc in ("README.md", os.path.join("docs", "workspace-setup.md")):
        t = open(os.path.join(REPO, doc)).read()
        assert "Upgrading from the previous version" in t and "with the version that created it" in t or \
            "**with that version**" in t, doc
    ws = open(os.path.join(REPO, "docs", "workspace-setup.md")).read()
    assert "latest suite only" in ws.lower() and "./lab evidence" in ws and "never deleted recursively" in ws


def test_si_uninstall_plan_lists_unproven_folder_content():
    r, w, tables, fs, _ = make(action="uninstall-plan")
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(DEPLOY_DOC)
    r.generation(r._dep, create=True)
    r.run_job = lambda key, params: {"state": "SUCCESS", "run_id": 1, "url": "u"}
    r._notebook_result = lambda res: {"state": res["state"]}
    listing = {}
    for path, t, rid in _folder([(f"{WS_ROOT}/state/unowned.txt", "FILE", None)]):
        listing.setdefault(path.rsplit("/", 1)[0], []).append(NS(path=path, object_type=NS(value=t), resource_id=rid))
    w.workspace.list = lambda p: listing.get(p[len("/Workspace"):] if p.startswith("/Workspace/") else p, [])
    before = dict(fs.files)
    rep = r.teardown(apply=False)
    kept = rep["deployment_folder"]["kept for manual review (uninstall stops before the folder)"]
    assert len(kept) == 2 and any("unowned.txt" in k for k in kept)      # + the dashboard (not recorded here)
    assert fs.files == before                                              # read only


def test_si_group_identity_rule():
    v = R.group_identity_verdict
    assert v("g1", "lab_g", [("g1", "lab_g")], ("g1", "lab_g")) is None
    assert "no group ID" in v(None, "lab_g", [("g1", "lab_g")], ("g1", "lab_g"))
    assert "now named" in v("g1", "lab_g", [], ("g1", "other"))                       # renamed
    assert "no longer exists" in v("g1", "lab_g", [("g2", "lab_g")], None)             # replaced
    assert "another group now has its name" in v("g1", "lab_g", [("g2", "lab_g")], None)
    assert "not (only)" in v("g1", "lab_g", [("g1", "lab_g"), ("g2", "lab_g")], ("g1", "lab_g"))
    assert "couldn't read" in v("g1", "lab_g", [], {"error": "HTTP 500"})


def test_si_endpoint_acl_entries_are_tied_to_group_ids():
    setup = open(os.path.join(REPO, "src", "notebooks", "17_genai_setup.py")).read()
    fn = setup[setup.index("def add_acl_entries("):setup.index("# Earlier lab versions recorded ACL entries")]
    assert "groups_named(w, g)" in fn and '"group_id": ids[g]' in fn
    assert fn.index("groups_named(w, g)") < fn.index("patch(add)")                   # resolved before any change
    td = open(os.path.join(REPO, "src", "notebooks", "99_teardown.py")).read()
    loop = td[td.index("acl = {}"):td.index("for (obj_type, obj_id), entries in acl.items():")]
    assert "group_identity_verdict(" in loop and 'get("group_id")' in loop and "not revoked" in loop
    assert td.index("group_identity_verdict(gid") < td.index("remove_acl_entries(t, i, e)")   # checked first
