"""Tests for the simple install: two targets, one runner (shell and Git folder), preflight table and confirmation,
discovery, resume, the evidence schedule, the bundle dashboard and SQL warehouse choice, the warehouse SQL backend and the ./lab CLI.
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
from test_runner import ACCOUNT, BUNDLE_DEP, ROOT, NotFound, make, raises  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


def _needs_sdk():
    import importlib.util
    import unittest
    if importlib.util.find_spec("databricks") is None or importlib.util.find_spec("databricks.sdk") is None:
        raise unittest.SkipTest("databricks-sdk not installed")


def _inv(doc, r):
    """The live inventory of deployment record `doc` with the fixture deployment's bundle resources (its state)."""
    return R.inventory_from(doc, {k: getattr(r._dep, k, None) or {} for k in R.INVENTORY_KINDS})


def _sealed_copy(kinds: dict) -> dict:
    """A checkpoint's copy of a sealed inventory (previous-version format: dashboards / warehouses only), checksummed."""
    inv = {"deployment_id": "d", "seq": 1, "objects": {}, "dirs": [], **kinds}
    inv["sha256"] = R.inventory_sha(inv)
    return inv


def _job_gone(jid):
    raise NotFound(f"job {jid} does not exist")


def _wh(i, name, serverless=True, state="STOPPED", size="Small", wtype="PRO", tags=None):
    return NS(id=i, name=name, enable_serverless_compute=serverless, state=NS(value=state), cluster_size=size,
              warehouse_type=NS(value=wtype), tags=NS(custom_tags=[NS(key=k, value=v) for k, v in (tags or {}).items()]))


def _warehouses(*whs):
    """warehouses.list / warehouses.get fake (get: a structured NotFound for an unknown ID)."""
    by_id = {w.id: w for w in whs}

    def get(i):
        if i not in by_id:
            raise NotFound(f"warehouse {i} does not exist")
        return by_id[i]
    return NS(list=lambda: list(whs), get=get, by_id=by_id)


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
                 "outsider_sp", "vs_endpoint", "agent_endpoint", "ka_endpoint"):
        assert gone not in b["variables"], gone
    for k, v in b["variables"].items():
        # every setting has a default, except the SQL warehouse: required, never picked for the user
        assert ("default" in v) == (k != "warehouse_id"), k
    # the warehouse choice: the installer's overlay, and two commented choice lines for the Git folder
    assert b["include"] == ["resources/*.yml", "resources/lab/*.yml", ".databricks/lab/warehouse/*.yml"]
    text = open(os.path.join(REPO, "databricks.yml")).read()
    assert "  # - warehouse/existing.yml\n" in text and "  # - warehouse/lab_created.yml\n" in text
    assert R.OVERLAY_FILE == os.path.join(".databricks", "lab", "warehouse", "choice.yml")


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
    # the suite comes from the job parameter `mode` (default: the target), so a lab install can also run AUDIT
    assert settings["notebook_task"]["base_parameters"]["mode"] == "{{job.parameters.mode}}"
    params = {p["name"]: p["default"] for p in _yaml("resources/lab_audit.job.yml")["resources"]["jobs"]["lab_audit"]
              ["parameters"]}
    assert params["mode"] == "${bundle.target}"


def test_si_old_scripts_and_overlays_are_gone():
    for p in ("scripts/bootstrap_personas.sh", "scripts/run_demo.sh", "scripts/run_audit.sh", "scripts/teardown.sh",
              "scripts/teardown_identities.sh", "scripts/export_results.sh", ".lab.env.example",
              "local.example/targets.yml", "src/notebooks/00_run_lab.py", "resources/demo"):
        assert not os.path.exists(os.path.join(REPO, p)), p
    assert os.access(os.path.join(REPO, "lab"), os.X_OK)
    assert all(os.path.isfile(os.path.join(REPO, nb)) for nb in ("RUN.py", "UNINSTALL.py", "EVIDENCE.py"))


# ---------------------------------------------------------------------------------------------- discovery
def test_si_no_warehouse_discovery_remains():
    """The lab never picks compute: no automatic warehouse selection in the runner, CLI, RUN notebook or docs."""
    assert not hasattr(R, "pick_warehouse")
    files = ["src/lib/runner.py", "src/lib/lab_cli.py", "src/lib/notebook_steps.py", "RUN.py", "RUN_AUDIT.py", "UNINSTALL.py",
             "EVIDENCE.py", "databricks.yml", "README.md"] + \
        [os.path.relpath(p, REPO) for p in glob.glob(os.path.join(REPO, "docs", "*.md"))] + \
        [os.path.relpath(p, REPO) for p in glob.glob(os.path.join(REPO, "resources", "**", "*.yml"), recursive=True)]
    for f in files:
        text = open(os.path.join(REPO, f)).read().lower()
        for phrase in ("first available serverless", "first serverless", "pick_warehouse", "blank = first",
                       "the one it discovered", "warehouses.list("):
            if f.endswith("lab_cli.py") and phrase == "warehouses.list(":
                continue                                    # the install picker lists them for the user to choose
            assert phrase not in text, (f, phrase)
    for f in ("resources/lab_audit.job.yml", "resources/lab/lab_setup.job.yml", "resources/lab/personas.yml"):
        assert '{name: warehouse_id, default: "${var.warehouse_id}"}' in open(os.path.join(REPO, f)).read(), f


def test_si_runtime_uses_exactly_the_deployed_warehouse():
    r, w, *_ = make(action="run", warehouse_id="")
    r._wh = None
    w.warehouses = _warehouses(_wh("w1", "deployed one"), _wh("w2", "running other", state="RUNNING"))
    assert r.warehouse() == "w1" and "deployed one" in r._wh[1] and "an existing warehouse" in r._wh[1]
    r2, w2, *_ = make(action="run", warehouse_id="w2")      # this install chose w2, but w1 is deployed
    r2._wh, w2.warehouses = None, w.warehouses
    assert "./lab install lab again" in raises(r2.warehouse)
    r3, w3, *_ = make(action="run", warehouse_id="")
    r3._wh, r3._dep.warehouse_id, w3.warehouses = None, "", w.warehouses
    assert "warehouse_id is empty" in raises(r3.warehouse)       # never falls back to another warehouse
    r4, w4, *_ = make(action="run", warehouse_id="")
    r4._wh, r4._dep.warehouse_id, w4.warehouses = None, "w404", w.warehouses
    assert "not accessible" in raises(r4.warehouse)
    r5, w5, *_ = make(action="run", warehouse_id="")
    r5._wh, r5._dep.sql_warehouses, w5.warehouses = None, {"lab_warehouse": "w1"}, w.warehouses
    r5.warehouse()
    assert "the lab's own warehouse" in r5._wh[1]


def test_si_endpoint_discovery_touches_only_tagged_agents():
    ready = NS(ready=NS(value="READY"))
    ka = NS(name="ka-" + "0a1b2c3d" + "-endpoint", tags=[], state=ready)    # built at run time (share check)
    prod = NS(name="prod-agent", tags=[NS(key="team", value="x")], state=ready)
    synth = NS(name="synthetic-agent", tags=[NS(key="lab_synthetic", value="true")], state=ready)
    lab_tag = [NS(key="lab_synthetic", value="true")]
    vs = [NS(name="vs2", endpoint_status=NS(state=NS(value="ONLINE")), custom_tags=lab_tag),
          NS(name="vs1", endpoint_status=NS(state=NS(value="PROVISIONING")), custom_tags=lab_tag),
          NS(name="shared", endpoint_status=NS(state=NS(value="ONLINE")), custom_tags=[]),          # untagged
          NS(name="ka-" + "0a1b2c3d" + "-vs-endpoint", endpoint_status=NS(state=NS(value="ONLINE")),
             custom_tags=lab_tag)]                                                                  # Agent Bricks
    e = R.pick_endpoints("lab", vs, [prod, ka, synth])
    assert e["vs_endpoint"][0] == "vs2" and e["agent_endpoint"][0] == "synthetic-agent" and e["ka_endpoint"][0] == ka.name
    e = R.pick_endpoints("lab", vs[2:], [prod])                       # live finding: a shared / managed endpoint only
    assert e["vs_endpoint"][0] == "" and "lab_synthetic=true" in e["vs_endpoint"][1]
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
        return NS(settings=NS(deployment=BUNDLE_DEP, parameters=[NS(name=k, default=v) for k, v in self.params.items()],
                              schedule=self.schedule))

    def update(self, job_id, new_settings=None, fields_to_remove=None):
        jid = job_id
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
    assert "Active now: the verified schedule" in n4[0] and "collects evidence for suite-a" in n4[0]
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
    kw.setdefault("warehouse_id", "")                  # blank: whatever the deployment uses (never picked)
    r, w, tables, fs, calls = make(action="preflight", mode=target, **kw)
    del r.preflight
    r._wh = None
    r._dep.warehouse_id = "w9"                         # the deployment's warehouse_id (bundle variable)
    w.catalogs = NS(get=lambda c: NS(name=c))
    w.warehouses = _warehouses(_wh("w9", "serverless one"), _wh("w8", "another one"))
    w.serving_endpoints = NS(list=lambda: [])
    w.vector_search_endpoints = NS(list_endpoints=lambda: [])
    w.workspace_settings_v2 = NS(get_public_workspace_setting=lambda k: (_ for _ in ()).throw(RuntimeError("x")))
    w.workspace.list = lambda path: (_ for _ in ()).throw(NotFound("no folder"))
    r._endpoints = None
    if target == "audit":
        r._dep = R.Deployment(root=ROOT, state_dir=ROOT + "/state", target="audit", jobs={"lab_audit": "2"},
                              schemas={"lab": "cat.lab_s"}, source_root=ROOT + "/files", audit_mode="audit",
                              warehouse_id="w9")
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
    assert "the deployment's warehouse_id" in items["SQL warehouse"][1] and "existing" in items["SQL warehouse"][1]
    # not an admin, no warehouse deployed: STOP rows (nothing picked instead), still nothing changed
    w.current_user = NS(me=lambda: NS(user_name="someone", groups=[]))
    r._me, r._wh = None, None
    r._dep.warehouse_id = ""
    rep = r.preflight()
    assert {i for _, i, _ in rep["blockers"]} == {"workspace admin", "SQL warehouse"} and not fs.files
    stop = next(d for _, i, d in rep["blockers"] if i == "SQL warehouse")
    assert "warehouse_id is empty" in stop and "databricks.yml" in stop and "w8" not in stop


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
def test_si_dashboard_is_a_bundle_resource_of_both_targets_on_the_warehouse_variable():
    d = _yaml("resources/results.dashboard.yml")
    assert "targets" not in d                                   # resources/*.yml: both targets
    dash = d["resources"]["dashboards"]["lab_results"]
    assert dash["warehouse_id"] == "${var.warehouse_id}" and dash["file_path"] == "../src/dashboards/results.lvdash.json"
    assert dash["dataset_catalog"] == "${var.catalog}" and dash["dataset_schema"] == "${resources.schemas.lab.name}"
    assert dash["display_name"].replace("${var.prefix}", "p").replace("${bundle.target}", "audit") == \
        R.dashboard_title("p", "audit")
    assert R.BUNDLE_DECLARED["dashboards"] == {"lab_results": "resources/results.dashboard.yml"}
    for gone in ("ensure_dashboard", "dashboard_state", "recorded_dashboards"):
        assert not hasattr(R.Runner, gone), gone
    assert not hasattr(R, "dashboard_decision") and not hasattr(R, "dashboard_trash_check")


def _dash_runner(sealed_ids=("d1",), parent=None, life="ACTIVE"):
    r, w, *_ = make()
    trashed = []
    state = {"life": life}
    w.lakeview = NS(get=lambda i: NS(warehouse_id="w1", display_name="x", lifecycle_state=NS(value=state["life"]),
                                     parent_path=parent if parent is not None else ROOT[10:] + "/resources"),
                    trash=lambda i: trashed.append(i) or state.update(life="TRASHED"))
    r._dep.dashboards = {"lab_results": "d1"}                          # bundle_resources lists it from the bundle state
    cp = {"deployment": r._dep.as_dict(),
          "bundle_inventory": _sealed_copy({"dashboards": {"lab_results": x for x in sealed_ids}}) if sealed_ids else {}}
    return r, cp, trashed


def test_si_uninstall_trashes_only_the_bundle_dashboard_of_the_sealed_inventory():
    r, cp, trashed = _dash_runner()
    r._dep.dashboards = {"lab_results": "d1"}
    assert ("dashboard", "d1") in r.bundle_resources(r._dep) and \
        not any(k == "runner_dashboard" for k, _ in r.bundle_resources(r._dep))
    r._destroy("dashboard", "d1", cp, None)
    assert trashed == ["d1"]
    r, cp, trashed = _dash_runner(sealed_ids=())                              # in no sealed inventory
    assert "not in the sealed bundle inventory" in raises(lambda: r._destroy("dashboard", "d1", cp, None))
    r, cp, trashed = _dash_runner(sealed_ids=("d2",))                         # another ID was sealed
    assert "not in the sealed" in raises(lambda: r._destroy("dashboard", "d1", cp, None)) and not trashed
    r, cp, trashed = _dash_runner(parent="/Users/someone/elsewhere")          # moved out of the deployment folder
    assert "outside the deployment folder" in raises(lambda: r._destroy("dashboard", "d1", cp, None)) and not trashed
    r, cp, trashed = _dash_runner(life="TRASHED")
    r._destroy("dashboard", "d1", cp, None)
    assert not trashed                                                        # already trashed: nothing to do
    # a checkpoint of an earlier version (runner-made dashboard): never trashed by this version
    r, cp, trashed = _dash_runner()
    r._destroy("runner_dashboard", "d9", cp, None)
    assert not trashed


def test_si_inventory_seals_the_bundle_dashboard_and_warehouse():
    plain = R.inventory_from(DEPLOY_DOC)
    inv = R.inventory_from(DEPLOY_DOC, {"dashboards": {"lab_results": "d1"}, "sql_warehouses": {}})
    assert plain["sha256"] != inv["sha256"] and inv["dashboards"] == {"lab_results": "d1"}
    assert "sql_warehouses" not in inv and "resources" in inv["dirs"]
    assert R.inventory_sha({k: v for k, v in plain.items()}) == plain["sha256"]   # unchanged without them
    moved = R.inventory_from({**DEPLOY_DOC, "seq": 4}, {"dashboards": {"lab_results": "d2"}})
    assert R.inventory_change(inv, moved)[0] == "redeploy"                    # a new dashboard ID: confirm first
    assert ("changed", "dashboards:lab_results", "DASHBOARDS d1", "DASHBOARDS d2") in R.inventory_delta(inv, moved)
    same = R.inventory_from({**DEPLOY_DOC, "seq": 4}, {"dashboards": {"lab_results": "d1"}})
    assert R.inventory_change(inv, same)[0] == "seq_only"
    src = _source()
    ok = R.source_mismatches(inv["objects"], src, None, inv)
    assert any("dashboards lab_results" in m for m in ok)                    # this source doesn't declare it
    for rel in ("resources/results.dashboard.yml", "warehouse/lab_created.yml"):
        os.makedirs(os.path.join(src, os.path.dirname(rel)), exist_ok=True)
        open(os.path.join(src, rel), "w").write("resources: {}\n")
    assert not R.source_mismatches(inv["objects"], src, None, inv)
    wh = R.inventory_from(DEPLOY_DOC, {"sql_warehouses": {"lab_warehouse": "wh7"}})
    assert not R.source_mismatches(wh["objects"], src, None, wh)
    assert R.source_mismatches(wh["objects"], src, None, {"sql_warehouses": {"other_wh": "x"}})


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
    v, dep = CLI.bundle_commands("lab", "prof", {"catalog": "c", "prefix": "p1", "warehouse_id": "w5"})
    assert v[:4] == ["databricks", "bundle", "validate", "--strict"] and dep[:3] == ["databricks", "bundle", "deploy"]
    assert v[4:] == dep[3:] == ["-t", "lab", "-p", "prof", "--var", "catalog=c", "--var", "prefix=p1",
                                "--var", "warehouse_id=w5"]
    created = CLI.bundle_commands("audit", None, {"catalog": "c", "prefix": "p", "warehouse_mode": "created"})[0]
    assert "-p" not in created and not any(x.startswith("warehouse_id=") for x in created)   # from the overlay


def _cli_ws(*whs, admin=True):
    return NS(warehouses=NS(list=lambda: list(whs),
                            get_workspace_warehouse_config=lambda: NS(enable_serverless_compute=True)),
              config=NS(account_id=ACCOUNT, host="https://x"), groups=NS(get=lambda i: NS(entitlements=[])),
              current_user=NS(me=lambda: NS(user_name="someone", entitlements=[],
                                            groups=[NS(display="admins", value="g1")] if admin else [])))


def _install(argv, d, w, read=None, rc=0):
    """Run CLI.install against fakes; -> (commands run, stdout, overlay text or None)."""
    ran, out = [], io.StringIO()
    orig = (CLI.workspace_client, CLI.shutil.which, CLI.Runner)
    CLI.workspace_client, CLI.shutil.which = (lambda p: w), (lambda x: "/bin/databricks")

    class _R:                                   # the runner parts install uses (sealing is tested separately)
        def __init__(self, *a, **k):
            pass

        def installed_inventory(self):
            return None

        def reseal_after_install(self, *a):
            return "sealed"

        def deployment(self):
            return NS(warehouse_id="wh-created")
    CLI.Runner = _R
    try:
        with redirect_stdout(out):
            CLI.install(CLI.parse_args(argv), d, run=lambda cmd, cwd=None: ran.append(cmd) or NS(returncode=rc),
                        **({"read": read} if read else {}))
    finally:
        CLI.workspace_client, CLI.shutil.which, CLI.Runner = orig
        out_text = out.getvalue()
    ov = os.path.join(d, R.OVERLAY_FILE)
    return ran, out_text, (open(ov).read() if os.path.exists(ov) else None)


WHS = (_wh("w5", "beta wh"), _wh("w3", "alpha wh", serverless=False, size="Medium", state="RUNNING"),
       _wh("w7", "classic wh", serverless=False, wtype="CLASSIC"))


def test_si_picker_lists_create_first_then_every_warehouse_without_ids():
    menu = CLI.warehouse_menu(list(WHS))
    assert [m for m, _ in menu] == ["created", "existing", "existing", "existing"]
    text = CLI.render_menu(menu)
    assert text.splitlines() == [
        "  1) Create a dedicated lab warehouse (serverless, 2X-Small, auto-stop 10 min)",
        "  2) alpha wh (pro, Medium, RUNNING)", "  3) beta wh (serverless, Small, STOPPED)",
        "  4) classic wh (classic, Small, STOPPED)"]
    assert not any(x.id in text for x in WHS)                                   # no IDs in the prompt


def test_si_picker_choice_by_number_flag_by_id_or_name_and_errors():
    a = CLI.parse_args(["install", "audit"])
    assert CLI.choose_warehouse(a, list(WHS), True, read=lambda p: "3") == ("existing", WHS[0])
    assert CLI.choose_warehouse(a, list(WHS), True, read=lambda p: "1") == ("created", None)
    for bad in ("0", "5", "x", ""):
        assert "invalid choice" in raises(lambda: CLI.choose_warehouse(a, list(WHS), True, read=lambda p: bad))
    assert "no answer" in raises(lambda: CLI.choose_warehouse(a, list(WHS), True,
                                                               read=lambda p: (_ for _ in ()).throw(EOFError())))
    msg = raises(lambda: CLI.choose_warehouse(a, list(WHS), False))              # non-interactive, no flag
    assert "--warehouse" in msg and "--create-warehouse" in msg and "1) Create a dedicated" in msg and "beta wh" in msg
    by_id = CLI.parse_args(["install", "audit", "--warehouse", "w3"])
    by_name = CLI.parse_args(["install", "audit", "--warehouse", "beta wh"])
    assert CLI.choose_warehouse(by_id, list(WHS), False)[1] is WHS[1]
    assert CLI.choose_warehouse(by_name, list(WHS), False)[1] is WHS[0]
    unknown = CLI.parse_args(["install", "audit", "--warehouse", "nope"])
    assert "no SQL warehouse you can see" in raises(lambda: CLI.choose_warehouse(unknown, list(WHS), False))
    twice = list(WHS) + [_wh("w9", "beta wh")]
    assert "several" in raises(lambda: CLI.choose_warehouse(by_name, twice, False))
    assert CLI.choose_warehouse(CLI.parse_args(["install", "audit", "--create-warehouse"]), [], False) == \
        ("created", None)
    for bad in (["install", "audit", "--warehouse", "w3", "--create-warehouse"], ["run", "--create-warehouse"]):
        with redirect_stderr(io.StringIO()):
            try:
                CLI.parse_args(bad)
                assert False, bad
            except SystemExit:
                pass


def test_si_cli_install_existing_warehouse_validates_then_deploys_and_saves_it():
    with tempfile.TemporaryDirectory() as d:
        ran, out, ov = _install(["install", "lab", "--catalog", "c", "--yes", "-p", "prof", "--warehouse", "beta wh"],
                                d, _cli_ws(*WHS))
        assert [c[2] for c in ran] == ["validate", "deploy"] and all("warehouse_id=w5" in c for c in ran)
        assert "scripts:" in ov and "sql_warehouses" not in ov                 # choice A: the marker only
        assert "EXISTING beta wh (serverless, Small, STOPPED) [w5]" in out and "CAN_USE" in out
        s = CLI.load_settings(d, "lab")
        assert (s["warehouse_id"], s["warehouse_mode"], s["account_id"], s["profile"]) == \
            ("w5", "existing", ACCOUNT, "prof")
        # non-interactive without a choice: the list, nothing deployed
        ran2 = []
        msg = raises(lambda: ran2.extend(_install(["install", "lab", "--catalog", "c", "--yes"], d, _cli_ws(*WHS))[0]))
        assert "--create-warehouse" in msg and not ran2
        bad = CLI.parse_args(["install", "lab", "--catalog", "a`b", "--yes", "--warehouse", "w5"])
        assert raises(lambda: CLI.install(bad, d), R.ConfigError)


def test_si_cli_install_failed_validate_stops_before_deploy():
    with tempfile.TemporaryDirectory() as d:
        try:
            _install(["install", "audit", "--catalog", "c", "--yes", "--warehouse", "w5"], d, _cli_ws(*WHS), rc=1)
            assert False
        except R.Stop as e:
            assert "failed" in str(e)


def test_si_cli_install_created_warehouse_uses_the_overlay_and_remembers_the_id():
    with tempfile.TemporaryDirectory() as d:
        ran, out, ov = _install(["install", "audit", "--catalog", "c", "--prefix", "p3", "--yes",
                                 "--create-warehouse"], d, _cli_ws(*WHS))
        assert ov == open(os.path.join(REPO, "warehouse", "lab_created.yml")).read()
        assert not any(x.startswith("warehouse_id=") for c in ran for x in c)
        assert "CREATE p3_genai_audit_wh" in out and "uninstall deletes it" in out
        s = CLI.load_settings(d, "audit")
        assert s["warehouse_mode"] == "created" and s["warehouse_id"] == "wh-created"
        # piped choice 1 = the create entry; then the confirmation needs a terminal (nothing deployed)
        try:
            _install(["install", "audit", "--catalog", "c"], d, _cli_ws(*WHS), read=lambda p: "1")
            assert False
        except R.NotConfirmed:
            pass
        # not allowed to create warehouses, or no serverless SQL: STOP before anything is deployed
        msg = raises(lambda: _install(["install", "audit", "--catalog", "c", "--yes", "--create-warehouse"], d,
                                      _cli_ws(*WHS, admin=False)))
        assert "allow-cluster-create" in msg and "choose an existing warehouse" in msg
        w = _cli_ws(*WHS)
        w.warehouses.get_workspace_warehouse_config = lambda: NS(enable_serverless_compute=False)
        assert "serverless SQL warehouses are not enabled" in raises(lambda: _install(
            ["install", "audit", "--catalog", "c", "--yes", "--create-warehouse"], d, w))


def test_si_shell_and_git_folder_warehouse_choices_never_mix():
    """Review item 3: ./lab install stops (before any question, preview or saved setting) when databricks.yml itself
    enables a warehouse choice; preflight stops when both a tracked choice and the installer's overlay are active."""
    for line in ("warehouse/existing.yml", "warehouse/lab_created.yml"):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "databricks.yml"), "w").write(f"include:\n  - resources/*.yml\n  - {line}\n")
            msg = raises(lambda: _install(["install", "audit", "--catalog", "c", "--yes", "--create-warehouse"], d,
                                          _cli_ws(*WHS)))
            assert line in msg and "comment out" in msg and R.OVERLAY_FILE in msg
            assert not os.path.exists(os.path.join(d, R.OVERLAY_FILE)) and CLI.load_settings(d, "audit") == {}
    r, w, tables, fs = _preflight_runner("audit")
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "databricks.yml"), "w").write("include: [warehouse/existing.yml]\n")
        os.makedirs(os.path.dirname(os.path.join(d, R.OVERLAY_FILE)))
        open(os.path.join(d, R.OVERLAY_FILE), "w").write(open(os.path.join(REPO, "warehouse", "existing.yml")).read())
        r.source_dir = d
        stop = [x for _, i, x in r.preflight()["blockers"] if i == "SQL warehouse choice"]
        assert stop and "Use one workflow" in stop[0]
        os.remove(os.path.join(d, R.OVERLAY_FILE))                             # the Git-folder workflow alone: fine
        assert not [1 for _, i, _ in r.preflight()["blockers"] if i == "SQL warehouse choice"]
    assert R.tracked_warehouse_choices(REPO) == []                             # the shipped databricks.yml: none


def test_si_warehouse_choice_files_collide_on_purpose():
    ex, cr = _yaml("warehouse/existing.yml"), _yaml("warehouse/lab_created.yml")
    assert set(ex) == {"scripts", "variables"} and "default" not in ex["variables"]["warehouse_id"]
    wh = cr["resources"]["sql_warehouses"]["lab_warehouse"]
    assert set(ex["scripts"]) == set(cr["resources"]["sql_warehouses"]) == {"lab_warehouse"}   # same key
    assert cr["variables"]["warehouse_id"]["default"] == "${resources.sql_warehouses.lab_warehouse.id}"
    assert (wh["name"], wh["cluster_size"], wh["enable_serverless_compute"], wh["warehouse_type"],
            wh["min_num_clusters"], wh["max_num_clusters"], wh["auto_stop_mins"]) == \
        ("${var.prefix}_genai_${bundle.target}_wh", "2X-Small", True, "PRO", 1, 1, 10)
    assert wh["tags"]["custom_tags"] == [{"key": R.LAB_WAREHOUSE_TAG, "value": "${var.prefix}_${bundle.target}"}]
    assert R.lab_warehouse_name("p3", "audit") == "p3_genai_audit_wh"
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "databricks.yml"), "w").write("include: [resources/*.yml]\n")
        assert R.warehouse_choice(d) is None
        open(os.path.join(d, "databricks.yml"), "w").write("include: [warehouse/lab_created.yml]\n")
        assert R.warehouse_choice(d) == "created"
        os.makedirs(os.path.dirname(os.path.join(d, R.OVERLAY_FILE)))
        open(os.path.join(d, R.OVERLAY_FILE), "w").write("scripts: {lab_warehouse: {content: x}}\n")
        assert R.warehouse_choice(d) == "both"


def _wh_runner(live, sealed="wh7"):
    r, w, *_ = make()
    deleted = []
    state = {"wh": live}

    def get(i):
        if state["wh"] is None:
            raise NotFound("gone")
        return state["wh"]
    w.warehouses = NS(get=get, delete=lambda i: deleted.append(i) or state.update(wh=None))
    r._dep.sql_warehouses = {"lab_warehouse": "wh7"}                 # bundle_resources lists it from the bundle state
    cp = {"deployment": r._dep.as_dict(),
          "bundle_inventory": _sealed_copy({"sql_warehouses": {"lab_warehouse": sealed}}) if sealed else {}}
    return r, cp, deleted


def test_si_uninstall_deletes_only_the_bundles_own_warehouse():
    own = _wh("wh7", "labtest_genai_lab_wh", tags={R.LAB_WAREHOUSE_TAG: "labtest_lab"})
    r, cp, deleted = _wh_runner(own)
    r._dep.sql_warehouses = {"lab_warehouse": "wh7"}
    res = r.bundle_resources(r._dep)
    assert res[-2] == ("sql_warehouse", "wh7") and res[-1][0] == "bundle_folder"   # after the jobs, before the folder
    r._destroy("sql_warehouse", "wh7", cp, None)
    assert deleted == ["wh7"]
    # an existing warehouse is never in the bundle state, so never listed
    r2, *_ = _wh_runner(own)
    r2._dep.warehouse_id, r2._dep.sql_warehouses = "w5", {}
    assert not any(k == "sql_warehouse" for k, _ in r2.bundle_resources(r2._dep))
    for live, sealed, why in ((own, None, "not the lab warehouse of the sealed"),
                              (own, "wh8", "not the lab warehouse of the sealed"),
                              (_wh("wh7", "renamed", tags={R.LAB_WAREHOUSE_TAG: "labtest_lab"}), "wh7", "its name is"),
                              (_wh("wh7", "labtest_genai_lab_wh"), "wh7", "doesn't carry the tag")):
        r3, cp3, deleted3 = _wh_runner(live, sealed)
        msg = raises(lambda: r3._destroy("sql_warehouse", "wh7", cp3, None))
        # another sealed ID now stops at the seal proof already (require_sealed), before the warehouse is read
        assert (why in msg or (sealed == "wh8" and "not in the sealed bundle inventory" in msg)) and not deleted3
    r4, cp4, deleted4 = _wh_runner(None)                                         # already gone: nothing to do
    r4._destroy("sql_warehouse", "wh7", cp4, None)
    assert not deleted4


def test_si_preflight_stops_when_choice_b_cannot_create_the_warehouse():
    r, w, tables, fs = _preflight_runner("audit")
    def none():
        raise R.NoDeployment("No installed audit target")
    r.deployment = none
    w.groups = NS(get=lambda i: NS(entitlements=[]))
    w.warehouses.get_workspace_warehouse_config = lambda: NS(enable_serverless_compute=True)
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "databricks.yml"), "w").write("include: [warehouse/lab_created.yml]\n")
        r.source_dir = d
        rows = {i: (st, x) for st, i, x in r.preflight()["rows"]}
        assert rows["SQL warehouse"][0] == R.ST_RUN and "labtest_genai_audit_wh" in rows["SQL warehouse"][1]
        w.current_user = NS(me=lambda: NS(user_name="someone", groups=[NS(display="users", value="g2")],
                                          entitlements=[]))
        r._me = None
        rows = {i: (st, x) for st, i, x in r.preflight()["rows"]}
        assert rows["SQL warehouse"][0] == R.ST_STOP and "choose an existing warehouse" in rows["SQL warehouse"][1]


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
    artifacts/.internal, synced lab files, runner records and the bundle's dashboard (in resources/)."""
    objs = [(f"{WS_ROOT}/state", "DIRECTORY", None), (f"{WS_ROOT}/state/deployment.json", "FILE", None),
            (f"{WS_ROOT}/state/terraform.tfstate", "FILE", None), (f"{WS_ROOT}/state/metadata.json", "FILE", None),
            (f"{WS_ROOT}/artifacts", "DIRECTORY", None), (f"{WS_ROOT}/artifacts/.internal", "DIRECTORY", None),
            (f"{WS_ROOT}/files", "DIRECTORY", None), (f"{WS_ROOT}/files/src", "DIRECTORY", None),
            (f"{WS_ROOT}/files/src/notebooks", "DIRECTORY", None),
            (f"{WS_ROOT}/files/src/notebooks/20_audit_settings", "NOTEBOOK", None),
            (f"{WS_ROOT}/files/databricks.yml", "FILE", None), (f"{WS_ROOT}/runner", "DIRECTORY", None),
            (f"{WS_ROOT}/runner/generation.json", "FILE", None), (f"{WS_ROOT}/resources", "DIRECTORY", None),
            (f"{WS_ROOT}/resources/{TITLE}.lvdash.json", "DASHBOARD", "d1")]
    return objs + list(extra)


RECORDED = R.deployed_objects(DEPLOY_DOC)
DASH = {"d1": None}                                 # the bundle state's dashboard: proven by ID
STATE_WITH_DASH = json.dumps({"state": {"resources.dashboards.lab_results": {"__id__": "d1"}}})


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
            ((f"{WS_ROOT}/resources/other.lvdash.json", "DASHBOARD", "d7"), "not a dashboard the lab recorded"),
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


class _Folder:
    """Workspace fake for one deployment folder: list / get_status / delete, with an optional transient failure."""

    def __init__(self, objs, fs, fail_after=None):
        self.listing, self.gone, self.deleted, self.fs, self.fail_after = {}, set(), [], fs, fail_after
        for path, t, rid in objs:
            self.listing.setdefault(path.rsplit("/", 1)[0], []).append(NS(path=path, object_type=NS(value=t),
                                                                           resource_id=rid))

    def list(self, p):
        p = R.ws_path(p)
        return [] if p in self.gone else [o for o in self.listing.get(p, []) if o.path not in self.gone]

    def get_status(self, p):
        if R.ws_path(p) in self.gone:
            raise NotFound(p)
        return NS(object_type=NS(value="DIRECTORY"))

    def delete(self, p, **kw):
        if self.fail_after is not None and len(self.deleted) == self.fail_after:
            self.fail_after = None
            raise RuntimeError("TEMPORARILY_UNAVAILABLE")                     # a transient failure, once
        self.deleted.append((p, kw))
        self.gone.add(p)
        self.fs.files.pop("/Workspace" + p, None)                             # the file itself is gone too


def first_seal(r):
    """The confirmed first seal: the checksum preflight showed, then the seal bound to it."""
    return r.reseal_inventory(r._dep, "first seal confirmed with run",
                              confirmed_sha=r.proposed_inventory(r._dep)["sha256"])


def _folder_runner(extra=(), live_doc=DEPLOY_DOC, sealed_doc=DEPLOY_DOC, fail_after=None):
    """A runner whose generation sealed `sealed_doc`'s inventory; the live state/deployment.json is `live_doc`."""
    r, w, tables, fs, _ = make()
    fs.files[f"{ROOT}/state/resources.json"] = STATE_WITH_DASH
    r._dep.dashboards = {"lab_results": "d1"}
    if sealed_doc is not None:
        fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(sealed_doc)
    gen = r.generation(r._dep, create=True)
    if sealed_doc is not None:
        first_seal(r)
    if live_doc is None:
        fs.files.pop(f"{ROOT}/state/deployment.json", None)
    else:
        fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(live_doc)
    wsf = _Folder(_folder(extra), fs, fail_after)
    w.workspace = wsf
    rec = r.generation_record(r._dep)
    cp = {"deployment": r._dep.as_dict(), "generation": gen,
          "binding": r.binding(), "phases": {}, "bundle_inventory": rec["bundle_inventory"]}
    return r, cp, wsf, fs


def test_si_folder_destroy_deletes_nothing_when_anything_is_unproven():
    for extra in ([(f"{WS_ROOT}/state/unowned.txt", "FILE", None)],
                  [(f"{WS_ROOT}/artifacts/private-notebook", "NOTEBOOK", None)],
                  [(f"{WS_ROOT}/files/unowned-empty-folder", "DIRECTORY", None)]):
        r, cp, wsf, _ = _folder_runner(extra)
        msg = raises(lambda: r._destroy("bundle_folder", ROOT, cp, None))
        assert extra[0][0] in msg and "kept" in msg and not wsf.deleted, (extra, wsf.deleted)
    # nothing sealed (the generation started without a readable deployment record): nothing provable
    r, cp, wsf, _ = _folder_runner(sealed_doc=None)
    assert "no inventory sealed" in raises(lambda: r._destroy("bundle_folder", ROOT, cp, None)) and not wsf.deleted


def test_si_folder_resume_after_a_transient_failure_uses_the_checkpoint_copy():
    """Reviewer reproduction: a failure after state/deployment.json was deleted; the retry must still finish with only
    recorded content (the live record is gone, the checkpoint copy is used)."""
    order = [p for p, _ in R.folder_decisions(_folder(), ROOT, RECORDED, DASH)[0]]
    i_doc = order.index(f"{WS_ROOT}/state/deployment.json")
    r, cp, wsf, fs = _folder_runner(fail_after=i_doc + 1)                    # fails right after deployment.json
    assert "uninstall again to resume" in raises(lambda: r._destroy("bundle_folder", ROOT, cp, None))
    assert (f"{WS_ROOT}/state/deployment.json", {}) in wsf.deleted and f"{ROOT}/state/deployment.json" not in fs.files
    assert cp["folder_inventory"]["sha256"] == cp["bundle_inventory"]["sha256"]        # persisted before deleting
    home = [p for p in fs.files if "teardown-checkpoint-" in p]
    assert home and R.unseal(fs.files[home[0]], "cp")["folder_inventory"]["sha256"] == cp["bundle_inventory"]["sha256"]
    cp2 = R.unseal(fs.files[home[0]], "cp")                                  # the resume uses the home-folder copy
    bad = {**cp2, "folder_inventory": {**cp2["folder_inventory"], "objects": {"files/x": "FILE"}}}
    assert "checksum" in raises(lambda: r._destroy("bundle_folder", ROOT, bad, None))   # a tampered copy: refused
    r._destroy("bundle_folder", ROOT, cp2, None)
    assert all(not kw for _, kw in wsf.deleted) and wsf.deleted[-1][0] == WS_ROOT
    assert {p for p, _ in wsf.deleted} == {ws for ws, _, _ in _folder()} | {WS_ROOT}
    # a foreign object that appeared before the resume is still refused, and nothing more is deleted
    r3, cp3, wsf3, fs3 = _folder_runner(fail_after=i_doc + 1)
    raises(lambda: r3._destroy("bundle_folder", ROOT, cp3, None))
    wsf3.listing[WS_ROOT].append(NS(path=f"{WS_ROOT}/added.txt", object_type=NS(value="FILE"), resource_id=None))
    n = len(wsf3.deleted)
    assert "added.txt" in raises(lambda: r3._destroy("bundle_folder", ROOT, cp3, None)) and len(wsf3.deleted) == n


def test_si_record_files_are_deleted_last():
    order = R.folder_decisions(_folder(), ROOT, RECORDED, DASH)[0]
    files = [p for p, t in order if t != "DIRECTORY"]
    assert files[-1].endswith("runner/generation.json")
    assert files.index(f"{WS_ROOT}/state/deployment.json") > files.index(f"{WS_ROOT}/state/terraform.tfstate")
    assert files.index(f"{WS_ROOT}/state/deployment.json") > files.index(f"{WS_ROOT}/files/databricks.yml")
    assert files.index(f"{WS_ROOT}/runner/generation.json") > files.index(f"{WS_ROOT}/state/deployment.json")


def test_si_folder_destroy_positive_case_is_never_recursive():
    r, cp, wsf, _ = _folder_runner()
    r._destroy("bundle_folder", ROOT, cp, None)
    assert wsf.deleted and all(not kw for _, kw in wsf.deleted) and wsf.deleted[-1][0] == WS_ROOT
    assert {p for p, _ in wsf.deleted} == {ws for ws, _, _ in _folder()} | {WS_ROOT}


def _source(extra_files=(), extra_notebooks=()):
    """A temporary bundle source (checkout / Git folder) holding the DEPLOY_DOC files plus extras."""
    d = tempfile.mkdtemp()
    def put(rel, text):
        p = os.path.join(d, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(text)
    put("databricks.yml", "bundle: {name: x}\n")
    put("src/notebooks/20_audit_settings.py", "# Databricks notebook source\nprint(1)\n")
    # the files declaring the jobs, schemas and model service (dashboard and warehouse files: opt-in, tested below)
    for kind in ("jobs", "schemas", "model_services"):
        for rel in set(R.BUNDLE_DECLARED[kind].values()):
            put(rel, "resources: {}\n")
    for f in extra_files:
        put(f, "text\n")
    for nb in extra_notebooks:
        put(nb, "# Databricks notebook source\nprint(2)\n")
    return d


def _sealed_runner(action="run", confirm="yes", source=None):
    r, w, tables, fs, _ = make(action=action, confirm=confirm)
    r.source_dir = source or _source()
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(DEPLOY_DOC)
    r.generation(r._dep, create=True)
    first_seal(r)
    return r, w, tables, fs


def _redeploy(fs, files=(), notebooks=(), seq=4, base=DEPLOY_DOC):
    doc = {**base, "seq": seq, "files": base["files"] + [{"local_path": f, "is_notebook": False} for f in files]
           + [{"local_path": n, "is_notebook": True} for n in notebooks]}
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(doc)
    return doc


def test_si_folder_tampered_deployment_record_with_the_same_id_deletes_nothing():
    """Reviewer reproduction: a same-ID deployment.json with an added foreign notebook entry (and the notebook)."""
    tampered = {**DEPLOY_DOC, "files": DEPLOY_DOC["files"] + [{"local_path": "src/notebooks/foreign.py",
                                                               "is_notebook": True}]}
    r, cp, wsf, _ = _folder_runner([(f"{WS_ROOT}/files/src/notebooks/foreign", "NOTEBOOK", None)], live_doc=tampered)
    msg = raises(lambda: r._destroy("bundle_folder", ROOT, cp, None))
    assert "same deployment ID and seq" in msg and "added files/src/notebooks/foreign" in msg and not wsf.deleted
    assert "folder_inventory" not in cp                                       # nothing persisted, nothing deleted
    assert "Not re-sealed" in raises(lambda: r.reseal_inventory(r._dep, "test", confirmed_sha="x"))
    assert r.inventory_status(r._dep)[0] == "tampered"                                # preflight: STOP


def test_si_generation_seals_the_inventory_and_an_authorized_redeploy_reseals():
    r, w, tables, fs = _sealed_runner(source=_source(extra_files=["docs/new.md"]))
    inv = r.generation_record(r._dep)["bundle_inventory"]
    assert inv["deployment_id"] == "dep-1" and inv["objects"] == RECORDED and inv["sha256"] == R.inventory_sha(inv)
    assert "files/src/notebooks" in inv["dirs"] and "artifacts/.internal" in inv["dirs"]
    assert r.inventory_status(r._dep)[0] == "ok"
    before = r.live_inventory(r._dep.root)
    _redeploy(fs, files=["docs/new.md"])
    assert r.inventory_status(r._dep)[0] == "redeploy"
    r.installed_inventory = lambda: r.live_inventory(r._dep.root)
    deployed = r.live_inventory(r._dep.root)                                    # read right after the deploy
    assert "sealed" in r.reseal_after_install(deployed, before)                 # the authorized path: ./lab install
    rec = r.generation_record(r._dep)
    assert "files/docs/new.md" in rec["bundle_inventory"]["objects"]
    assert rec["inventory_history"][-1]["why"] == "./lab install" and r.inventory_status(r._dep)[0] == "ok"


def test_si_install_reseal_refuses_entries_without_a_source_counterpart():
    r, w, tables, fs = _sealed_runner()
    before = r.live_inventory(r._dep.root)
    _redeploy(fs, notebooks=["src/notebooks/foreign.py"])                       # no such notebook in the source
    msg = raises(lambda: r.reseal_after_install(r.live_inventory(r._dep.root), before))
    assert "files/src/notebooks/foreign (NOTEBOOK): not in the bundle source" in msg
    assert r.generation_record(r._dep)["bundle_inventory"]["seq"] == 3          # not re-sealed
    # a source file of the other type doesn't count either (notebook entry, plain file in the source)
    r2, w2, t2, fs2 = _sealed_runner(source=_source(extra_files=["src/notebooks/plain.py"]))
    before2 = r2.live_inventory(r2._dep.root)
    _redeploy(fs2, notebooks=["src/notebooks/plain.py"])
    assert "the source has it as a FILE" in raises(lambda: r2.reseal_after_install(r2.live_inventory(r2._dep.root),
                                                                                    before2))
    # the CLI reports it and leaves the deploy alone
    with tempfile.TemporaryDirectory() as d:
        ran = []
        w3 = NS(warehouses=NS(list=lambda: [_wh("w5", "serverless")]), config=NS(account_id=ACCOUNT, host="https://x"),
                current_user=NS(me=lambda: NS(user_name="someone")))
        orig = (CLI.workspace_client, CLI.shutil.which, CLI.Runner)
        CLI.workspace_client, CLI.shutil.which = (lambda p: w3), (lambda x: "/bin/databricks")
        r.installed_inventory = lambda: r.live_inventory(r._dep.root)
        CLI.Runner = lambda *a, **k: r
        fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(DEPLOY_DOC)        # what was deployed before

        def deploy(cmd, cwd=None):                                                # this deploy writes seq 4 + foreign
            ran.append(cmd)
            if cmd[2] == "deploy":
                _redeploy(fs, notebooks=["src/notebooks/foreign.py"], seq=4)
            return NS(returncode=0)
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                assert CLI.install(CLI.parse_args(["install", "lab", "--catalog", "c", "--yes", "--warehouse", "w5"]), d, run=deploy) == 0
            assert "bundle inventory: not sealed" in out.getvalue() and "foreign" in out.getvalue()
            assert r.generation_record(r._dep)["bundle_inventory"]["seq"] == 3                # nothing sealed
            # a deploy whose record didn't advance can't be bound to it either
            out = io.StringIO()
            with redirect_stdout(out):
                CLI.install(CLI.parse_args(["install", "lab", "--catalog", "c", "--yes", "--warehouse", "w5"]), d,
                            run=lambda c, cwd=None: NS(returncode=0))
            assert "seq didn't advance" in out.getvalue()
        finally:
            CLI.workspace_client, CLI.shutil.which, CLI.Runner = orig


def test_si_reseal_is_bound_to_the_confirmed_checksum():
    """Reviewer race: the deployment record changes between the preflight the user confirmed and the re-seal."""
    src = _source(extra_files=["docs/a.md"], extra_notebooks=["src/notebooks/b.py"])
    r, w, tables, fs = _sealed_runner(source=src)
    _redeploy(fs, files=["docs/a.md"])
    shown = r.proposed_inventory(r._dep)["sha256"]                              # what preflight showed
    _redeploy(fs, files=["docs/a.md"], notebooks=["src/notebooks/b.py"], seq=5)   # changed after the preview
    msg = raises(lambda: r.reseal_inventory(r._dep, "run", confirmed_sha=shown))
    assert "changed after preflight" in msg and "Run preflight again" in msg
    assert r.generation_record(r._dep)["bundle_inventory"]["seq"] == 3          # nothing re-sealed
    assert "needs the checksum preflight showed" in raises(lambda: r.reseal_inventory(r._dep, "run"))
    now_sha = r.proposed_inventory(r._dep)["sha256"]
    r.reseal_inventory(r._dep, "run", confirmed_sha=now_sha)                    # confirmed for exactly this one
    rec = r.generation_record(r._dep)
    assert rec["bundle_inventory"]["seq"] == 5 and rec["inventory_history"][-1]["confirmed"] == now_sha


def test_si_foreign_entry_is_refused_even_when_confirmed():
    r, w, tables, fs = _sealed_runner()
    _redeploy(fs, notebooks=["src/notebooks/foreign.py"])
    sha = r.proposed_inventory(r._dep)["sha256"]
    msg = raises(lambda: r.reseal_inventory(r._dep, "run", confirmed_sha=sha))
    assert "without a counterpart in the bundle source" in msg and "foreign" in msg
    assert r.generation_record(r._dep)["bundle_inventory"]["seq"] == 3
    # running from inside the deployment folder (its synced copy) proves nothing
    r.source_dir = ROOT + "/files"
    assert "isn't available" in R.source_mismatches({"files/x": "FILE"}, r.check_source(r._dep))[0]


def test_si_seq_only_change_is_resealed_without_confirmation():
    r, w, tables, fs = _sealed_runner()
    _redeploy(fs, seq=8)                                                        # same content, seq moved
    assert r.inventory_status(r._dep)[0] == "seq_only"
    r.reseal_inventory(r._dep, "deployed again with identical content")         # no checksum needed
    assert r.generation_record(r._dep)["bundle_inventory"]["seq"] == 8
    # and uninstall's consistency check accepts it as unchanged content
    assert R.inventory_change(r.generation_record(r._dep)["bundle_inventory"],
                              _inv({**DEPLOY_DOC, "seq": 9}, r))[0] == "seq_only"


def test_si_preflight_shows_every_entry_of_the_change():
    names = [f"docs/n{i}.md" for i in range(8)]                                 # more than five
    r, w, tables, fs = _preflight_runner("audit")
    r.source_dir = _source(extra_files=names)
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(DEPLOY_DOC)
    r.generation(r._dep, create=True)
    first_seal(r)
    _redeploy(fs, files=names)
    shown, logs = [], []
    r.display, r.log = shown.extend, logs.append
    rep = r.preflight()
    assert rep["inventory"] == "redeploy" and not rep["blockers"]
    assert sorted(x["path"] for x in shown) == sorted(f"files/{n}" for n in names)         # all 8, nothing cut
    assert all(x["change"] == "added" for x in shown)
    assert rep["proposed_inventory_sha"] == _inv(json.loads(fs.files[f"{ROOT}/state/deployment.json"]), r)["sha256"]
    assert any(rep["proposed_inventory_sha"] in x for x in logs)
    # the shell renders the same complete table
    text = R.render_dicts([{"change": "added", "path": f"files/{n}", "sealed": "-", "live": "FILE"} for n in names])
    assert all(f"files/{n}" in text for n in names)
    # a foreign entry is shown as STOP in preflight, before anything can be confirmed
    _redeploy(fs, files=names, notebooks=["src/notebooks/foreign.py"], seq=6)
    r._endpoints = None
    rep = r.preflight()
    assert any(i == "bundle inventory" and "foreign" in d for _, i, d in rep["blockers"])


def test_si_run_reseals_a_redeploy_only_after_confirmation():
    """A legitimate Git-folder redeploy (a new notebook that is in the Git folder): re-sealed by a confirmed run."""
    r, w, tables, fs = _sealed_runner(confirm="no", source=_source(extra_notebooks=["src/notebooks/new_step.py"]))
    _redeploy(fs, notebooks=["src/notebooks/new_step.py"], seq=9)
    sha = r.proposed_inventory(r._dep)["sha256"]
    r.preflight = lambda: {"blockers": [], "personas": "bound", "rows": [], "inventory": "redeploy",
                           "proposed_inventory_sha": sha}
    asked = []
    assert isinstance(_exc(lambda: r.run()), R.NotConfirmed)
    assert r.generation_record(r._dep)["bundle_inventory"]["seq"] == 3                  # not re-sealed
    r.confirm = lambda text: asked.append(text) or True
    r.run_job = lambda key, params: {"state": "SUCCESS", "run_id": 1, "url": "u", "error": ""}
    r.store = lambda dep=None: None
    r.personas = lambda st=None: {**IDENT, "groups": {}}
    r.grant_source_read = lambda apps, st: []
    r.grant_warehouse_use = lambda groups, st: []
    r.ensure_run_as = lambda jid, app, p: "bound"
    r.deployed_param_default = lambda key, param: ""
    R.persona_jobs, orig = (lambda w_, dep: {p: i for i, p in enumerate(R.PERSONAS)}), R.persona_jobs
    try:
        r.run()
    finally:
        R.persona_jobs = orig
    rec = r.generation_record(r._dep)
    assert rec["bundle_inventory"]["seq"] == 9 and "files/src/notebooks/new_step" in rec["bundle_inventory"]["objects"]
    assert sha in asked[0]                                                              # the confirmation names it


def test_si_results_report_the_live_evidence_state():
    r, w, tables, fs, _ = make(action="results")
    r._dep.jobs["lab_evidence"] = "8"
    r.generation(r._dep, create=True)
    r.update_generation(r._dep, lambda rec: rec.__setitem__("evidence_schedule", {
        "suite": "suite-a", "at": "2026-12-12T07:00:00+00:00", "cron": "0 0 7 12 12 ? 2026"}))
    # suite-b set the parameters, its schedule was rejected: the live job still has suite-a's schedule
    w.jobs = NS(get=lambda jid: NS(settings=NS(
        schedule=NS(quartz_cron_expression="0 0 7 12 12 ? 2026"),
        parameters=[NS(name="evidence_run_id", default="suite-b")])))
    r.result_rows = lambda suite=None: [{"test_id": "O-01", "persona": "admin", "status": "PENDING", "suite_run_id": "suite-b"}]
    logs = []
    r.log = logs.append
    out = r.results()
    assert "collects evidence for suite-b" in out["evidence"]
    assert any("evidence (live)" in x and "suite-b" in x and "suite-a" in x for x in logs)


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
    # Serverless Starter Warehouse (live): no IS_OWNER entry, so a PUT without a new owner is refused. The lab never
    # assigns an owner: nothing changes, the receipt stays open, and the entry goes with the lab's group.
    for a in acl["warehouses"]:
        if a.group_name == "labtest_pii_readers":
            a.all_permissions = [NS(permission_level=NS(value="CAN_USE"), inherited=False)]
    before = [(a.group_name, a.all_permissions) for a in acl["warehouses"]]
    def ownerless(otype, oid, access_control_list=None):
        raise ValueError("PUT requests for warehouse w1 with no existing owner must provide a new owner.")
    w.permissions.set = ownerless
    ok, why = r._remove_acl_entry(other)
    assert not ok and "no existing owner" in why and "run uninstall again" in why
    assert [(a.group_name, a.all_permissions) for a in acl["warehouses"]] == before
    def broken(otype, oid, access_control_list=None):
        raise ValueError("something else")
    w.permissions.set = broken
    ok, why = r._remove_acl_entry(other)                             # any other refusal: unresolved, nothing changed
    assert not ok and "refused" in why and "something else" in why
    assert [(a.group_name, a.all_permissions) for a in acl["warehouses"]] == before
    live.pop("g2")                                                   # the lab deleted the group; its entry is still listed
    assert r._receipt_decision(other)[0] == "unresolved"
    acl["warehouses"] = [a for a in acl["warehouses"] if a.group_name != "labtest_pii_readers"]
    assert r._receipt_decision(other)[0] == "gone"                   # no direct entry under its name is left
    live["g9"] = "labtest_pii_readers"                               # another group took the name and holds an entry
    acl["warehouses"].append(NS(group_name="labtest_pii_readers", user_name=None, service_principal_name=None,
                                all_permissions=[NS(permission_level=NS(value="CAN_USE"), inherited=False)]))
    assert r._receipt_decision(other)[0] == "unresolved"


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


def test_si_genie_mcp_tool_test_is_manual_and_never_automated():
    import yaml
    cat = yaml.safe_load(open(os.path.join(REPO, "expectations", "controls.yml")))
    a8 = cat["A-08"]
    assert a8["layer"] == 4 and "MANUAL" in a8["title"] and "_tools.<prefix>_a08_mcp" in a8["title"]
    assert set(a8["expected"]) == {"clinician", "pii_reader", "outsider"}
    assert "A-08 MCP and EXECUTE" in a8["expected"]["pii_reader"] and "inconclusive" in a8["expected"]["pii_reader"]
    assert "CAN RUN" in a8["expected"]["outsider"] and "inconclusive" in a8["expected"]["outsider"]
    src = open(os.path.join(REPO, "src", "notebooks", "30_persona_probe.py")).read()
    assert [ln for ln in src.splitlines() if '"A-08"' in ln] == [
        'rec.record("A-08", "MANUAL", f"MCP tool in Agent mode: register the A-08 MCP {A08_MCP}, grant EXECUTE to '
        'clinicians "']                                                       # one MANUAL record, never a verdict
    assert 'A08_MCP = f"{C}.{S}_tools.{dbutils.widgets.get(\'resource_prefix\')}_a08_mcp"' in src
    assert '"mcp_service": A08_MCP' in src
    rb = open(os.path.join(REPO, "docs", "runbook.md")).read()
    for step in ("4.4 A-08", "**+ MCP**", "**EXECUTE**", "**Sources** > **Add**", "**Delete**", "| A-08 ", "inconclusive"):
        assert step in rb, step
    for nb in ("16_genie_agent.py", "17_genai_setup.py", "99_teardown.py"):   # nothing attached or removed by the lab
        assert "A-08" not in open(os.path.join(REPO, "src", "notebooks", nb)).read()


def test_si_install_previews_and_needs_confirmation():
    with tempfile.TemporaryDirectory() as d:
        ran = []
        w = NS(warehouses=NS(list=lambda: [_wh("w5", "serverless")]), config=NS(account_id=ACCOUNT, host="https://x"),
               current_user=NS(me=lambda: NS(user_name="someone")))
        orig = (CLI.workspace_client, CLI.shutil.which, CLI.confirmer, sys.stdin)
        CLI.workspace_client, CLI.shutil.which = (lambda p: w), (lambda x: "/bin/databricks")
        try:
            # no terminal and nothing piped: no warehouse is chosen, refused before anything
            sys.stdin = io.StringIO()
            args = CLI.parse_args(["install", "lab", "--catalog", "c"])
            with redirect_stdout(io.StringIO()):
                assert "--warehouse" in raises(lambda: CLI.install(args, d, run=lambda c, cwd=None: ran.append(c)))
            assert not ran and CLI.load_settings(d, "lab") == {}
            args.warehouse_id = "w5"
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
    assert len(kept) == 3 and any("unowned.txt" in k for k in kept)      # + the dashboard and its folder (no bundle
    assert any("dashboard d1" in k for k in kept)                         # state records it here: never trashed)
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


# ---------------------------------------------------------------------------------------------- first seal
def _fresh_runner(source=None, confirm="yes"):
    """A fresh installation: deployed, no generation yet, nothing sealed."""
    r, w, tables, fs, _ = make(action="run", confirm=confirm)
    r.source_dir = source or _source()
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(DEPLOY_DOC)
    return r, w, tables, fs


def test_si_fresh_install_preflight_shows_the_full_initial_inventory():
    r, w, tables, fs = _preflight_runner("audit")
    r.source_dir = _source()
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(DEPLOY_DOC)
    assert r.generation(r._dep) is None                                        # fresh: no generation yet
    shown, logs = [], []
    r.display, r.log = shown.extend, logs.append
    rep = r.preflight()
    want = _inv(DEPLOY_DOC, r)
    assert rep["inventory"] == "unsealed" and rep["proposed_inventory_sha"] == want["sha256"]
    # every entry of the initial inventory: the synced objects and every bundle resource (jobs, schemas, ...)
    assert sorted(x["path"] for x in shown) == sorted(list(want["objects"]) + [
        f"{k}:{key}" for k in R.INVENTORY_KINDS for key in (want.get(k) or {})])
    assert {x["change"] for x in shown} == {"added"}
    assert any("seal the initial inventory" in d for _, i, d in rep["rows"] if i == "bundle inventory")
    assert not fs.files.get(f"{ROOT}/runner/generation.json")                   # preflight wrote nothing


def test_si_first_run_seals_only_the_confirmed_inventory():
    r, w, tables, fs = _fresh_runner()
    sha = r.proposed_inventory(r._dep)["sha256"]
    r.preflight = lambda: {"blockers": [], "personas": "bound", "rows": [], "inventory": "unsealed",
                           "proposed_inventory_sha": sha}
    made = []
    r.setup_personas = lambda: made.append("personas")
    # the reviewer's race: an entry is added while the user confirms
    asked = []

    def confirm(text):
        asked.append(text)
        _redeploy(fs, notebooks=["src/notebooks/foreign.py"], seq=3)           # same seq: written during the prompt
        return True
    r.confirm = confirm
    msg = raises(lambda: r.run())
    assert sha in asked[0] and "changed after preflight" in msg and "Run preflight again" in msg
    assert (r.generation_record(r._dep) or {}).get("bundle_inventory") is None   # nothing sealed
    assert not made                                                             # nothing else done
    # and nothing in the folder is deletable: no sealed inventory
    _, manual = R.folder_decisions(_folder([(f"{WS_ROOT}/files/src/notebooks/foreign", "NOTEBOOK", None)]), ROOT,
                                   ((r.generation_record(r._dep) or {}).get("bundle_inventory") or {}).get("objects")
                                   or {}, DASH)
    assert any("foreign" in m for m in manual) and any("20_audit_settings" in m for m in manual)
    # the legitimate path: preflight again, confirm exactly that inventory
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(DEPLOY_DOC)
    r.confirm = lambda text: True
    first_seal(r)
    assert r.generation_record(r._dep)["bundle_inventory"]["sha256"] == sha


def test_si_first_seal_refuses_entries_without_a_source_counterpart():
    r, w, tables, fs = _fresh_runner()
    _redeploy(fs, notebooks=["src/notebooks/foreign.py"], seq=3)
    r.generation(r._dep, create=True)
    sha = r.proposed_inventory(r._dep)["sha256"]
    assert "foreign" in raises(lambda: r.reseal_inventory(r._dep, "first seal", confirmed_sha=sha))
    assert r.generation_record(r._dep)["bundle_inventory"] is None


def test_si_install_first_seal_is_bound_to_what_this_deploy_wrote():
    assert R.deployed_by_this_install(None, None) == "no bundle deployment record after the deploy"
    a = R.inventory_from(DEPLOY_DOC)
    assert R.deployed_by_this_install(None, a) is None                          # the first deploy
    assert "seq didn't advance" in R.deployed_by_this_install(a, a)
    assert "ID changed" in R.deployed_by_this_install(a, R.inventory_from({**DEPLOY_DOC, "id": "x", "seq": 4}))
    assert R.deployed_by_this_install(a, R.inventory_from({**DEPLOY_DOC, "seq": 4})) is None
    # no generation yet: the install creates it and seals exactly the record its deploy wrote
    r, w, tables, fs = _fresh_runner()
    deployed = r.live_inventory(r._dep.root)
    assert "sealed" in r.reseal_after_install(deployed, None)
    assert r.generation_record(r._dep)["bundle_inventory"]["sha256"] == deployed["sha256"]
    assert r.generation_record(r._dep)["inventory_history"][-1]["confirmed"] == deployed["sha256"]
    # changed between the post-deploy read and the seal: STOP, nothing sealed
    r2, w2, t2, fs2 = _fresh_runner()
    deployed2 = r2.live_inventory(r2._dep.root)
    _redeploy(fs2, notebooks=["src/notebooks/foreign.py"], seq=3)
    assert "changed after the inventory ./lab install read" in raises(lambda: r2.reseal_after_install(deployed2, None))
    assert (r2.generation_record(r2._dep) or {}).get("bundle_inventory") is None


def test_si_preflight_shows_removals_and_type_changes():
    r, w, tables, fs = _preflight_runner("audit")
    base = {**DEPLOY_DOC, "files": DEPLOY_DOC["files"] + [{"local_path": "docs/kept.md", "is_notebook": False},
                                                          {"local_path": "docs/gone.md", "is_notebook": False}]}
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(base)
    r.source_dir = _source(extra_files=["docs/kept.md", "docs/gone.md"])
    r.generation(r._dep, create=True)
    first_seal(r)
    # redeploy: docs/gone.md removed, docs/kept.md now a notebook (type change)
    new = {**DEPLOY_DOC, "seq": 4, "files": DEPLOY_DOC["files"] + [{"local_path": "docs/kept.md", "is_notebook": True}]}
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(new)
    shown = []
    r.display, r.log = shown.extend, (lambda *a: None)
    r._endpoints = None
    rep = r.preflight()
    rows = {(x["change"], x["path"], x["sealed"], x["live"]) for x in shown}
    assert ("removed", "files/docs/gone.md", "FILE", "-") in rows
    assert ("changed", "files/docs/kept.md", "FILE", "NOTEBOOK") in rows        # the type change at the same path
    assert len(shown) == len(R.inventory_delta(r.generation_record(r._dep)["bundle_inventory"], _inv(new, r)))
    # a notebook synced without its extension moves path: shown as one removal plus one addition
    d = R.inventory_delta({"objects": {"files/x.py": "FILE"}}, {"objects": {"files/x": "NOTEBOOK"}})
    assert d == [("added", "files/x", "", "NOTEBOOK"), ("removed", "files/x.py", "FILE", "")]
    # docs/kept.md is no notebook in the source: the new inventory is refused (STOP)
    assert any(i == "bundle inventory" for _, i, _ in rep["blockers"])


def test_si_seq_only_reseal_revalidates_the_source():
    r, w, tables, fs = _sealed_runner()
    _redeploy(fs, seq=8)
    r.source_dir = _source()
    os.remove(os.path.join(r.source_dir, "databricks.yml"))                     # the source no longer matches
    assert "isn't available" in raises(lambda: r.reseal_inventory(r._dep, "seq only"))
    assert r.generation_record(r._dep)["bundle_inventory"]["seq"] == 3
    r.source_dir = _source()
    r.reseal_inventory(r._dep, "seq only")
    assert r.generation_record(r._dep)["bundle_inventory"]["seq"] == 8


def test_si_uninstall_of_a_never_run_install_seals_the_planned_inventory():
    r, w, tables, fs = _fresh_runner(confirm="no")
    plan_sha = r.proposed_inventory(r._dep)["sha256"]
    seen = []
    r.teardown = lambda apply: seen.append(apply) or ({"proposed_inventory_sha": plan_sha} if not apply else {})
    assert isinstance(_exc(lambda: r.uninstall()), R.NotConfirmed)
    assert (r.generation_record(r._dep) or {}).get("bundle_inventory") is None and seen == [False]
    r.confirm = lambda text: (_redeploy(fs, notebooks=["src/notebooks/foreign.py"], seq=3), True)[1]
    assert "changed after preflight" in raises(lambda: r.uninstall()) and seen == [False, False]   # race: STOP
    fs.files[f"{ROOT}/state/deployment.json"] = json.dumps(DEPLOY_DOC)
    r.confirm = lambda text: True
    r.uninstall()
    assert seen[-1] is True and r.generation_record(r._dep)["bundle_inventory"]["sha256"] == plan_sha


def test_si_synced_dashboard_file_counts_as_the_recorded_file():
    """Live finding: the bundle syncs src/dashboards/results.lvdash.json, and the Workspace lists it as a DASHBOARD."""
    rec = R.deployed_objects({**DEPLOY_DOC, "files": DEPLOY_DOC["files"] + [
        {"local_path": "src/dashboards/results.lvdash.json", "is_notebook": False}]})
    synced = (f"{WS_ROOT}/files/src/dashboards/results.lvdash.json", "DASHBOARD", "99")
    objs = _folder([(f"{WS_ROOT}/files/src/dashboards", "DIRECTORY", None), synced])
    delete, manual = R.folder_decisions(objs, ROOT, rec, DASH)
    assert not manual and (synced[0], "DASHBOARD") in delete
    # the same object at a path the inventory doesn't record, or recorded as something else, is still refused
    _, manual = R.folder_decisions(_folder([(f"{WS_ROOT}/files/other.lvdash.json", "DASHBOARD", "98")]), ROOT, rec, DASH)
    assert manual and "not a dashboard the lab recorded" in manual[0]
    _, manual = R.folder_decisions(_folder([(f"{WS_ROOT}/files/src/notebooks/20_audit_settings", "DASHBOARD", "97")]),
                                   ROOT, rec, DASH)
    assert manual


def test_si_preflight_stops_the_lab_target_in_a_catalog_others_can_write():
    """Live finding: in a shared catalog 'account users' inherit MODIFY/MANAGE, so anyone could write the lab's manifest
    and identity receipts. Preflight must say so before anything is confirmed or created."""
    eff = {"privilege_assignments": [
        {"principal": "account users", "privileges": [{"privilege": "MODIFY", "inherited_from_type": "CATALOG",
                                                       "inherited_from_name": "cat"}]},
        {"principal": "someone", "privileges": [{"privilege": "ALL_PRIVILEGES"}]}]}

    def api(m, p, query=None, body=None):
        return eff if "effective-permissions/catalog/" in p else {"Resources": []}
    r, w, tables, fs = _preflight_runner("lab")
    w.api_client = NS(do=api)
    rep = r.preflight()
    stop = [d for _, i, d in rep["blockers"] if i == "catalog write access"]
    assert stop and "account users" in stop[0] and "audit target" in stop[0]
    assert not fs.files and not tables.ops                                      # nothing written
    eff["privilege_assignments"] = [{"principal": "someone", "privileges": [{"privilege": "ALL_PRIVILEGES"}]}]
    assert not [1 for _, i, _ in r.preflight()["blockers"] if i == "catalog write access"]
    ra, wa, *_ = _preflight_runner("audit")
    wa.api_client = NS(do=api)
    eff["privilege_assignments"].append({"principal": "account users", "privileges": [{"privilege": "MODIFY"}]})
    assert not [1 for _, i, _ in ra.preflight()["rows"] if i == "catalog write access"]   # audit target: fine


def test_si_uninstall_never_trusts_an_identity_store_others_can_write():
    r, w, tables, fs, calls = make()
    st = r.store(create_generation=True)
    st.open(create=True)
    st.untrusted = True
    assert r.teardown_identities(st, {}) == []                                  # empty store: nothing to delete
    st.add_receipt("service_principal", "clinician", "labtest-clinician", "9", "app",
                   {"confirmed_absent_before": True, "marker": "genie-governance-lab:labtest-clinician"})
    deleted = []
    r.api = lambda m, p, query=None, body=None: deleted.append((m, p)) if m == "DELETE" else {}
    out = r.teardown_identities(st, {})
    assert out and "not deleted" in out[0] and not deleted                      # a receipt others could forge
    # opening for uninstall marks it untrusted instead of failing; normal use still refuses it
    eff = {"privilege_assignments": [{"principal": "account users", "privileges": [{"privilege": "MODIFY"}]}]}
    r.api = lambda m, p, query=None, body=None: eff
    st2 = r.store()
    assert st2.open(create=False, verify_protection=False) and st2.untrusted
    assert isinstance(_exc(lambda: r.store().open(create=False)), R.Unprotected)


def _owner_runner(owner, owner_kind, extra_writers=(), owner_grants=True, fail=None):
    """A lab preflight runner whose catalog is owned by `owner`, with write grants for the caller, the owner (unless
    owner_grants is False) and `extra_writers`. owner_kind: the SCIM kind(s) that have identities named `owner` (a
    str, a list of kinds, or None); fail: a SCIM path whose lookup errors."""
    kinds = [owner_kind] if isinstance(owner_kind, str) else list(owner_kind or [])
    sp_app = "a" * 8 + "-0000-0000-0000-" + "a" * 12
    eff = {"privilege_assignments": [
        {"principal": "someone", "privileges": [{"privilege": "ALL_PRIVILEGES"}, {"privilege": "MANAGE"}]},
    ] + ([{"principal": owner, "privileges": [{"privilege": "ALL_PRIVILEGES"}, {"privilege": "MANAGE"}]}]
         if owner_grants and owner != "someone" else []) + [
        {"principal": "account users", "privileges": [{"privilege": "READ_METADATA", "inherited_from_type": "METASTORE"}]}]
        + [{"principal": x, "privileges": [{"privilege": "MODIFY"}]} for x in extra_writers]}
    scim = {"service_principal": ("ServicePrincipals", "applicationId"), "user": ("Users", "userName"),
            "group": ("Groups", "displayName")}

    def api(m, p, query=None, body=None):
        if "effective-permissions/" in p:
            return eff
        for kind, (path, key) in scim.items():
            if p.endswith("/scim/v2/" + path):
                if fail and fail == path:
                    raise RuntimeError("HTTP 503")
                n = kinds.count(kind)
                return {"Resources": [{key: owner, "id": f"{kind}-{i}"} for i in range(n)]}
        return {"Resources": []}
    r, w, tables, fs = _preflight_runner("lab")
    w.api_client = NS(do=api)
    w.catalogs = NS(get=lambda c: NS(name=c, owner=owner))
    r._trusted = None                                   # resolve the owner for real
    return r, w, tables, fs, sp_app


def test_si_catalog_owned_by_a_service_principal_is_trusted():
    """Live case: a dedicated catalog owned by a provisioning service principal, which also holds ALL PRIVILEGES +
    MANAGE. The owner can always write in its own catalog, so it is trusted; nobody else is."""
    app = "a" * 8 + "-0000-0000-0000-" + "a" * 12
    r, w, tables, fs, _ = _owner_runner(app, "service_principal")
    assert r.trusted_writers() == {"someone", app}
    assert not [1 for _, i, _ in r.preflight()["blockers"] if i == "catalog write access"]
    # anyone else with write access is still refused
    r2, *_ = _owner_runner(app, "service_principal", extra_writers=["account users"])
    stop = [d for _, i, d in r2.preflight()["blockers"] if i == "catalog write access"]
    assert stop and "account users" in stop[0] and app not in stop[0]
    # a user owner is trusted the same way
    r3, *_ = _owner_runner("owner@example.invalid", "user")
    assert "owner@example.invalid" in r3.trusted_writers()


def test_si_catalog_owned_by_a_group_or_unknown_is_not_trusted():
    r, w, tables, fs, _ = _owner_runner("lab_owners", "group")
    assert r.trusted_writers() == {"someone"}
    stop = [d for _, i, d in r.preflight()["blockers"] if i == "catalog write access"]
    assert stop and "lab_owners" in stop[0] and "a group" in stop[0]
    # an owner that doesn't resolve to exactly one identity, or isn't a valid name, is not trusted
    app = "b" * 8 + "-0000-0000-0000-" + "b" * 12
    r2, *_ = _owner_runner(app, None)
    assert r2.trusted_writers() == {"someone"}
    assert R.resolve_owner(NS(api_client=NS(do=lambda *a, **k: {"Resources": [{}]})), 'x" or "1')[0] is None


def _write_stop(r):
    return [d for _, i, d in r.preflight()["blockers"] if i == "catalog write access"]


def test_si_catalog_owner_must_resolve_unambiguously_independent_of_grants():
    """Review item 1: the owner's type is never inferred from its spelling, and a group is refused even when no
    explicit write grant shows up for it."""
    app = "a" * 8 + "-0000-0000-0000-" + "a" * 12
    # a group owner with no explicit grants at all: still refused (it can write as the owner)
    r, *_ = _owner_runner("lab_owners", "group", owner_grants=False)
    stop = _write_stop(r)
    assert stop and "its owner isn't trusted" in stop[0] and "a group" in stop[0]
    # a name a user AND a group share: ambiguous, refused (an e-mail-like name is not proof of a user)
    r, *_ = _owner_runner("owner@example.invalid", ["user", "group"], owner_grants=False)
    assert "a group" in _write_stop(r)[0] and "owner@example.invalid" not in r.trusted_writers()
    # a UUID-shaped name that is also a group's displayName: refused
    r, *_ = _owner_runner(app, ["service_principal", "group"])
    assert _write_stop(r) and app not in r.trusted_writers()
    # two users, or a user and a service principal, with the name: ambiguous
    for kinds in (["user", "user"], ["user", "service_principal"]):
        r, *_ = _owner_runner("owner@example.invalid", kinds, owner_grants=False)
        assert "doesn't resolve to exactly one" in _write_stop(r)[0], kinds
    # nothing resolves, or a lookup fails: refused
    r, *_ = _owner_runner("owner@example.invalid", None, owner_grants=False)
    assert "doesn't resolve to exactly one" in _write_stop(r)[0]
    r, *_ = _owner_runner(app, "service_principal", fail="Groups")
    assert "can't be resolved" in _write_stop(r)[0] and app not in r.trusted_writers()
    # accepted: a single service principal owner, and the deployer as owner (with or without explicit grants)
    r, *_ = _owner_runner(app, "service_principal")
    assert not _write_stop(r) and r.trusted_writers() == {"someone", app}
    r, *_ = _owner_runner("someone", "user")
    assert not _write_stop(r) and r.owner_refusal() is None
    # the identity store applies the same owner rule (a group owner without grants makes it untrusted)
    r, w, *_ = _owner_runner("lab_owners", "group", owner_grants=False)
    w.tables = NS(get=lambda full: NS(owner="someone", table_id="t"))
    assert "catalog owner" in raises(lambda: r.store(r._dep).check_protected(), R.Unprotected)


def test_si_identity_store_trusts_the_same_single_identity_owner():
    app = "a" * 8 + "-0000-0000-0000-" + "a" * 12
    r, w, tables, fs, _ = make()
    r._trusted, r._owner_refusal = {"someone", app}, None
    eff = {"privilege_assignments": [{"principal": app, "privileges": [
        {"privilege": "ALL_PRIVILEGES", "inherited_from_type": "CATALOG", "inherited_from_name": "cat"}]}]}
    r.api = lambda m, p, query=None, body=None: eff
    st = r.store(create_generation=True)
    assert st.open(create=True)                                                 # protected: owner only
    eff["privilege_assignments"].append({"principal": "account users", "privileges": [{"privilege": "MODIFY"}]})
    assert isinstance(_exc(lambda: r.store().open(create=False)), R.Unprotected)


def test_si_model_service_denial_names_the_service_and_execute():
    """Live finding: Unity Gateway denies an outsider with "User does not have permission to use model service
    '<c.s.svc>'". That names the exact service (and implies EXECUTE), so G-01/G-02/G-03 record 'denied', not SKIP."""
    from checks import classify, denial_clause
    svc = "ai_lab_test.labtest_genai_lab.labtest_chat"
    body = ('{"error_code":"PERMISSION_DENIED","message":"User does not have permission to use model service '
            f"'{svc}'\"}}")
    assert denial_clause(body) == ("EXECUTE", svc)
    assert classify(body, targets=[svc], privileges=["EXECUTE"], status_code=403) == "denied"
    assert classify(body.replace("labtest_chat", "other"), targets=[svc], privileges=["EXECUTE"], status_code=403) \
        == "unrelated"                                                          # another service: not this control
    assert classify(body, targets=[svc], privileges=["SELECT"], status_code=403) == "unrelated"   # other privilege
    assert classify('{"error_code":"PERMISSION_DENIED","message":"User does not have permission"}', targets=[svc],
                    privileges=["EXECUTE"], status_code=403) == "unrelated"     # generic 403: never denied


def test_si_live_evidence_state_wording():
    r, w, tables, fs, _ = make(action="results")
    w.jobs = NS(get=lambda jid: NS(settings=NS(schedule=NS(quartz_cron_expression="c1"),
                                               parameters=[NS(name="evidence_run_id", default="s1")])))
    assert R.Runner.live_evidence_state(r, 8, {"cron": "c1", "suite": "s1", "at": "t"}).startswith("the verified schedule")


def _pending_setup(deny=True):
    """A lab deployment with one receipted service principal and one receipted group; the account refuses deleting
    service principals (deny=True), as a workspace admin sees it in some accounts (seen live)."""
    from test_runner import PermissionDenied
    r, w, tables, fs, calls = make()
    live = {"501": {"id": "501", "displayName": "labtest-outsider", "applicationId": "app-501"},
            "601": {"id": "601", "displayName": "labtest_outsiders"}}

    def api(method, path, query=None, body=None):
        if path.startswith(R.ACCOUNT_SCIM):
            sid = path.rsplit("/", 1)[1]
            if method == "DELETE":
                if deny and "/ServicePrincipals/" in path:
                    raise PermissionDenied("Either missing permissions to delete app-501 or deleting own account")
                live.pop(sid, None)
                return {}
            if sid not in live:
                raise NotFound("SCIM_404")
            return live[sid]
        return {}
    r.api = api
    ws_sps = {"501": NS(id="501", display_name="labtest-outsider", application_id="app-501")}

    def sp_get(sid):
        if sid not in ws_sps:
            raise NotFound(f"SP {sid}")
        return ws_sps[sid]
    w.service_principals = NS(get=sp_get, delete=lambda sid: ws_sps.pop(sid, None))
    st = r.store(create_generation=True)
    st.open(create=True)
    st.add_receipt("service_principal", "outsider", "labtest-outsider", "501", "app-501",
                   {"confirmed_absent_before": True, "marker": "genie-governance-lab:labtest-outsider"})
    st.add_receipt("group", "outsiders", "labtest_outsiders", "601", "",
                   {"confirmed_absent_before": True, "marker": "genie-governance-lab:labtest_outsiders"})
    exp = "/Workspace/Users/someone/genai_governance_lab_exports/export.csv"
    fs.files[exp] = "a\r\n1\r\n"
    r.export = lambda dep: {"path": exp, "sha256": R.sha256(fs.files[exp])}
    r.run_job = lambda key, params: {"state": "SUCCESS", "run_id": 1, "url": "u"}
    r._notebook_result = lambda res: {"state": res["state"]}
    destroyed = []

    def destroy(kind, rid, cp, st_):
        destroyed.append((kind, rid))
        if kind == "runner_tables" and st_:
            st_.drop()
        if kind == "bundle_folder":
            for p in [p for p in fs.files if p.startswith(ROOT + "/")]:
                del fs.files[p]
    r._destroy = destroy
    return r, w, tables, fs, live, ws_sps, destroyed


def test_si_uninstall_finishes_everything_else_while_service_principals_wait_for_an_account_admin():
    """Live finding: a workspace admin can delete the lab's account groups but not its account service principals.
    Everything else proven is removed; the service principals lose their workspace assignment and wait, recorded."""
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    msg = raises(lambda: r.teardown(apply=True), R.PendingAccountAdmin)
    assert "labtest-outsider" in msg and "account admin" in msg and "app-501" in msg
    assert "601" not in live and "501" in live                                 # group deleted, SP waits
    assert "501" not in ws_sps                                                  # its workspace access is removed
    assert [k for k, _ in destroyed][-1] == "bundle_folder"                     # the rest was removed
    home = [p for p in fs.files if "teardown-checkpoint-" in p]
    cp = R.unseal(fs.files[home[0]], "cp")
    assert not cp["complete"] and cp["phases"]["identities"] == "pending_account_admin"
    assert {x["state"] for x in cp["receipts"] if x["kind"] == "service_principal"} == {"pending_account_admin"}
    # an account admin deletes it; the next uninstall resumes from the home checkpoint and completes
    del live["501"]
    r2, w2, *_ = make(fs=fs, tables=tables)
    r2.api, r2.w.service_principals = r.api, w.service_principals
    r2._dep = None
    r2.w.jobs = NS(list=lambda name=None: [], get=_job_gone)                                    # the deployment is gone
    r2._destroy = lambda *a: (_ for _ in ()).throw(AssertionError("nothing left to destroy"))
    out = r2.teardown(apply=True)
    assert out["phases"]["identities"] == "done"
    cp = R.unseal(fs.files[home[0]], "cp")
    assert cp["complete"] and {x["state"] for x in cp["receipts"]} == {"deleted"}


def test_si_pending_identities_survive_a_folder_failure_after_the_store_was_dropped():
    """Review item 2 (reproduction): identities pending an account admin, the identity store already dropped, then
    the folder cleanup fails. The resume must use the sealed checkpoint's receipts, not stop on the missing tables."""
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    real = r._destroy

    def failing(kind, rid, cp, st_):
        if kind == "bundle_folder":
            raise R.Stop("couldn't delete x (TEMPORARILY_UNAVAILABLE): uninstall again to resume")
        return real(kind, rid, cp, st_)
    r._destroy = failing
    assert "uninstall again to resume" in raises(lambda: r.teardown(apply=True))
    home = [p for p in fs.files if "teardown-checkpoint-" in p]
    cp = R.unseal(fs.files[home[0]], "cp")
    assert "runner_tables:cat.lab_s" in cp["phases"]["destroyed"] and "bundle_folder:" + ROOT not in \
        cp["phases"]["destroyed"] and cp["phases"]["identities"] == "pending_account_admin"
    assert not [t for t in tables.t if "identity_receipts" in t]               # the store tables are gone

    def resumed():
        r2, w2, *_ = make(fs=fs, tables=tables)
        r2.api, r2.w.service_principals = r.api, w.service_principals
        r2._dep = None
        r2.w.jobs = NS(list=lambda name=None: [], get=_job_gone)                                # the deployment's jobs are gone
        r2._destroy = real
        return r2
    # a tampered checkpoint copy is refused (its checksum no longer matches), nothing more is done
    good = fs.files[home[0]]
    fs.files[home[0]] = good.replace("pending_account_admin", "deleted")
    n = len(destroyed)
    assert "checksum" in raises(lambda: resumed().teardown(apply=True))
    assert len(destroyed) == n
    fs.files[home[0]] = good
    # resume 1: the folder cleanup completes; the service principal still waits for an account admin
    msg = raises(lambda: resumed().teardown(apply=True), R.PendingAccountAdmin)
    assert "labtest-outsider" in msg and [k for k, _ in destroyed][-1] == "bundle_folder"
    cp = R.unseal(fs.files[home[0]], "cp")
    assert "bundle_folder:" + ROOT in cp["phases"]["destroyed"] and not cp["complete"]
    assert {x["state"] for x in cp["receipts"] if x["kind"] == "service_principal"} == {"pending_account_admin"}
    # an account admin deletes it: the next resume confirms the 404 and completes
    del live["501"]
    out = resumed().teardown(apply=True)
    cp = R.unseal(fs.files[home[0]], "cp")
    assert out["phases"]["identities"] == "done" and cp["complete"]
    assert {x["state"] for x in cp["receipts"]} == {"deleted"}


def test_si_still_present_service_principal_keeps_the_checkpoint_open():
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    raises(lambda: r.teardown(apply=True), R.PendingAccountAdmin)
    home = [p for p in fs.files if "teardown-checkpoint-" in p]
    r2, w2, *_ = make(fs=fs, tables=tables)
    r2.api, r2.w.service_principals = r.api, w.service_principals
    r2._dep = None
    r2.w.jobs = NS(list=lambda name=None: [], get=_job_gone)
    assert "account admin" in raises(lambda: r2.teardown(apply=True), R.PendingAccountAdmin)    # not yet deleted
    assert not R.unseal(fs.files[home[0]], "cp")["complete"]


def test_si_unresolved_receipts_are_retried_on_the_next_uninstall():
    """Live finding: a receipt an earlier attempt marked unresolved was skipped on the rerun (only 'active' ones were
    processed), so the identity phase would have counted as done and the identity been left untracked."""
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup(deny=False)
    st = r.store()
    st.open(create=False)
    for rec in st.receipts():
        st.set_receipt_state(rec, "unresolved", "delete failed: an earlier attempt")
    r.teardown(apply=True)
    assert "501" not in live and "601" not in live                               # both retried and deleted


def test_si_unassign_refuses_a_workspace_identity_that_no_longer_matches():
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    ws_sps["501"] = NS(id="501", display_name="renamed", application_id="app-501")
    msg = raises(lambda: r.teardown(apply=True))
    assert "no longer matches the receipt" in msg and "501" in ws_sps and not destroyed


def _git_folder(objects):
    """Workspace API fake for a Git folder: {repo-relative path: object type}; anything else is not found."""
    root = "/Users/someone/labtestgf-genai-governance-lab"

    def get_status(path):
        rel = R.ws_path(path)[len(root) + 1:]
        if rel not in objects:
            raise NotFound(path)
        return NS(object_type=NS(value=objects[rel]))
    return NS(workspace=NS(get_status=get_status)), "/Workspace" + root


def test_si_git_folder_notebooks_are_classified_through_the_workspace_api():
    """Live finding: in a Git folder the /Workspace FUSE view lists a notebook without its extension and refuses to
    read it (Errno 95), so every synced notebook was refused as 'not in the bundle source'."""
    w, src = _git_folder({"databricks.yml": "FILE", "src/notebooks/20_audit_settings": "NOTEBOOK",
                          "src/lib/checks.py": "FILE", "src/dashboards/results.lvdash.json": "DASHBOARD"})
    kind_of = lambda rel: R.workspace_kind(w, src, rel)  # noqa: E731
    objects = {"files/databricks.yml": "FILE", "files/src/notebooks/20_audit_settings": "NOTEBOOK",
               "files/src/lib/checks.py": "FILE", "files/src/dashboards/results.lvdash.json": "FILE",
               "state/deployment.json": "FILE"}
    assert R.source_mismatches(objects, src, kind_of) == []
    # fail closed: a foreign notebook, a type mismatch, a missing source
    bad = R.source_mismatches({**objects, "files/src/notebooks/foreign": "NOTEBOOK",
                               "files/src/lib/checks.py": "NOTEBOOK"}, src, kind_of)
    assert any("foreign" in b and "not in the bundle source" in b for b in bad)
    assert any("checks.py" in b and "as a FILE" in b for b in bad)
    w2, src2 = _git_folder({"src/notebooks/20_audit_settings": "NOTEBOOK"})            # no databricks.yml
    assert "isn't available" in R.source_mismatches(objects, src2, lambda rel: R.workspace_kind(w2, src2, rel))[0]
    # the runner picks the Workspace API for a source in the workspace, the file system for a local checkout
    r, *_ = make()
    assert r.source_kind_of("/Workspace/Users/someone/repo") is not None and r.source_kind_of("/home/x/repo") is None


def test_si_macos_local_checkout_under_users_is_read_from_the_file_system():
    """Owner's bug: on macOS a checkout at /Users/<me>/... was sent to the Workspace API ('source isn't available')."""
    import tempfile
    from unittest import mock
    r, *_ = make()
    with tempfile.TemporaryDirectory() as tmp:
        src = "/Users/someone/Documents/tmp/genai-governance-lab"
        local = os.path.join(tmp, "checkout")
        os.makedirs(os.path.join(local, "src", "lib"))
        open(os.path.join(local, "databricks.yml"), "w").close()
        open(os.path.join(local, "src", "lib", "checks.py"), "w").close()
        real_isfile, real_isdir, real_open = os.path.isfile, os.path.isdir, open
        fake = lambda p: p.replace(src, local, 1) if p.startswith(src) else p          # noqa: E731
        with mock.patch.dict(os.environ, {}, clear=False) as env, \
                mock.patch("os.path.isfile", lambda p: real_isfile(fake(p))), \
                mock.patch("os.path.isdir", lambda p: real_isdir(fake(p))), \
                mock.patch("os.path.exists", lambda p: os.path.lexists(fake(p))), \
                mock.patch("builtins.open", lambda p, *a, **k: real_open(fake(str(p)), *a, **k)):
            env.pop("DATABRICKS_RUNTIME_VERSION", None)
            assert r.source_kind_of(src) is None                                          # the file system
            assert R.source_mismatches({"files/src/lib/checks.py": "FILE"}, src) == []
            assert r.source_kind_of(src + "-missing") is None
            assert "isn't available" in R.source_mismatches({}, src + "-missing")[0]


def test_si_git_folder_inside_databricks_uses_the_workspace_api():
    from unittest import mock
    r, *_ = make()
    with mock.patch.dict(os.environ, {"DATABRICKS_RUNTIME_VERSION": "17.3"}):
        assert r.source_kind_of("/Workspace/Users/someone/genai-governance-lab") is not None
        assert r.source_kind_of("/Users/someone/genai-governance-lab") is not None
    with mock.patch.dict(os.environ, {}, clear=True):
        assert r.source_kind_of("/Workspace/Users/someone/genai-governance-lab") is not None
    # a DASHBOARD that isn't a .lvdash.json, or any other object type, is no counterpart
    w3, src3 = _git_folder({"databricks.yml": "FILE", "x": "DASHBOARD", "y": "DIRECTORY"})
    assert R.workspace_kind(w3, src3, "x") is None and R.workspace_kind(w3, src3, "y") is None


def test_si_unassign_tolerates_flapping_reads_but_needs_three_not_founds_in_a_row():
    """Live finding: right after a workspace SCIM delete the service principal is reported found / not found
    alternately for minutes, so the first verification (24 reads) failed."""
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    sp = ws_sps["501"]
    reads = iter([True, False, True, True, False, False, True, False, False, False])   # True = still found
    deletes = []

    def get(sid):
        if next(reads, False):
            return sp
        raise NotFound(sid)
    w.service_principals = NS(get=lambda sid: sp if sid == "501" and not deletes else get(sid),
                              delete=lambda sid: deletes.append(sid))
    rec = {"scim_id": "501", "display_name": "labtest-outsider", "application_id": "app-501"}
    assert r._unassign_service_principal(rec) == "unassigned from this workspace (verified)"
    assert len(deletes) >= 2                                                    # repeated when it reappeared
    # never three in a row within the bound: not verified (fail closed)
    w.service_principals = NS(get=lambda sid: sp, delete=lambda sid: None)
    assert "didn't verifiably go away" in r._unassign_service_principal(rec)


def test_si_checkpoint_never_recreates_a_destroyed_deployment_folder():
    """Live finding: a resumed uninstall saved the deployment-folder copy of its checkpoint after the folder was gone,
    leaving <root>/runner/teardown_checkpoint.json behind."""
    r, w, tables, fs, _ = make()
    gen = r.generation(r._dep, create=True)
    root_cp = f"{ROOT}/runner/teardown_checkpoint.json"
    cp = {"generation": gen, "phases": {"destroyed": []}}
    w.workspace = NS(get_status=lambda p: NS(object_type=NS(value="DIRECTORY")))
    r.save_checkpoint(cp, r._dep)
    assert root_cp in fs.files                                                  # folder there: both copies
    del fs.files[root_cp]
    cp["phases"]["destroyed"].append(f"bundle_folder:{ROOT}")
    r.save_checkpoint(cp, r._dep)                                               # recorded destroyed: home only
    assert root_cp not in fs.files and any("teardown-checkpoint-" in p for p in fs.files)
    cp["phases"]["destroyed"] = []
    w.workspace = NS(get_status=lambda p: (_ for _ in ()).throw(NotFound(p)))
    r.save_checkpoint(cp, r._dep)                                               # folder gone (404): home only
    assert root_cp not in fs.files


def test_si_resume_after_account_admin_does_not_recreate_the_folder():
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    raises(lambda: r.teardown(apply=True), R.PendingAccountAdmin)
    del live["501"]
    r2, w2, *_ = make(fs=fs, tables=tables)
    r2.api, r2.w.service_principals = r.api, w.service_principals
    r2._dep = None
    r2.w.jobs = NS(list=lambda name=None: [], get=_job_gone)
    r2.w.workspace = NS(get_status=lambda p: (_ for _ in ()).throw(NotFound(p)))
    r2.teardown(apply=True)
    assert not [p for p in fs.files if p.startswith(ROOT + "/")]                # nothing written under the folder
