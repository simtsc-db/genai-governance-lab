"""Tests for the simple install: two targets, one runner (shell and Git folder), discovery, resume, the evidence
schedule, the preflight table and confirmation, the bundle dashboard resource, the ./lab CLI, docs and the wrapper.
Split from test_simple_install.py; shared fixture builders live in testsupport_install.py.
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
from testsupport_fakes import ACCOUNT, BUNDLE_DEP, ROOT, make, raises  # noqa: E402
from testsupport_install import IDENT, REPO, _exc, _needs_sdk, _preflight_runner, _wh, _yaml  # noqa: E402


# ---------------------------------------------------------------------------------------------- targets / bundle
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


def test_si_docs_and_gitignore():
    assert ".lab.env" in open(os.path.join(REPO, ".gitignore")).read().split()
    for doc in ("README.md", os.path.join("docs", "workspace-setup.md")):
        t = open(os.path.join(REPO, doc)).read()
        assert "Upgrading from the previous version" in t and "with the version that created it" in t or \
            "**with that version**" in t, doc
    ws = open(os.path.join(REPO, "docs", "workspace-setup.md")).read()
    assert "latest suite only" in ws.lower() and "./lab evidence" in ws and "never deleted recursively" in ws


# ---------------------------------------------------------------------------------------------- first seal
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
