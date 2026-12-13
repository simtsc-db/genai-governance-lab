"""Tests for run modes and the run register: a lab install runs LAB (personas, sandbox, every test) and AUDIT (only
the read-only workspace checks) into the same tables; one row per run in suite_runs; the RUN_AUDIT notebook; the
results dashboard (two global filters MODE and RUN, RUN labelled by its UTC start time, defaults = the latest finished
run of the selected mode). Run through: python3 src/lib/test_checks.py (no Databricks needed)."""
import json
import os
import re
import subprocess
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lab_cli as CLI  # noqa: E402
import notebook_steps as S  # noqa: E402
import runner as R  # noqa: E402
from checks import RUN_MODES, SUITE_RUNS_COLS  # noqa: E402
from test_runner import ACCOUNT, FakeTables, make, raises  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
DASH = json.load(open(os.path.join(REPO, "src", "dashboards", "results.lvdash.json")))


# ---------------------------------------------------------------------------------------------- mode routing
def _cfg(**kw):
    raw = {"action": "run", "target": "lab", "catalog": "cat", "prefix": "labtest", "account_id": ACCOUNT}
    raw.update(kw)
    return R.parse_config(raw)


def test_rm_config_routes_each_install_to_its_modes():
    assert (_cfg().run_label, _cfg().run_suite) == ("LAB", "demo")                 # lab install: LAB by default
    assert (_cfg(run_mode="AUDIT").run_label, _cfg(run_mode="audit").run_suite) == ("AUDIT", "audit")
    a = _cfg(target="audit", account_id="")
    assert (a.run_label, a.run_suite) == ("AUDIT", "audit")                       # audit install: AUDIT only
    assert "LAB runs need the lab install" in raises(lambda: _cfg(target="audit", run_mode="LAB"), R.ConfigError)
    assert "AUDIT or LAB" in raises(lambda: _cfg(run_mode="demo"), R.ConfigError)
    assert RUN_MODES == {"LAB": "demo", "AUDIT": "audit"}
    assert [s for s, _ in R.run_plan("audit")] == ["audit"]
    assert [s for s, _ in R.run_plan("demo")][0] == "setup" and R.run_plan("demo")[-1] == ("audit", "lab_audit")
    # the deployment must support the mode
    r, *_ = make(action="run", mode="audit", account_id="")
    r._dep.jobs = {"lab_audit": "2"}
    r.cfg = R.parse_config({"action": "run", "target": "audit", "catalog": "cat", "prefix": "labtest"})
    assert r.run_suite_for(r._dep) == "audit"
    object.__setattr__(r.cfg, "run_mode", "LAB")
    assert "need the lab install" in raises(lambda: r.run_suite_for(r._dep))


def test_rm_shell_audit_flag():
    a = CLI.parse_args(["run", "--audit"])
    assert a.audit and CLI.config_for("run", "lab", {"catalog": "c", "prefix": "pp"}, run_mode="AUDIT").run_label \
        == "AUDIT"
    assert CLI.config_for("run", "lab", {"catalog": "c", "prefix": "pp"}).run_label == "LAB"
    for cmd in (["uninstall", "--audit"], ["evidence", "--audit"], ["install", "lab", "--audit"]):
        try:
            CLI.parse_args(cmd)
            raise AssertionError(cmd)
        except SystemExit:
            pass
    for cmd in ("run", "preflight", "results"):
        assert CLI.parse_args([cmd, "--audit"]).audit


def test_rm_resume_never_crosses_modes():
    rows = [{"run_id": "lab-1", "step": "setup", "state": "SUCCESS", "ts": "1", "generation": "g"},
            {"run_id": "aud-1", "step": "audit", "state": "FAILED", "ts": "2", "generation": "g"}]
    modes = {"lab-1": "LAB", "aud-1": "AUDIT"}
    keep = lambda want: (lambda rid: R.suite_mode_label(modes, rid, "LAB") == want)
    assert R.resume_decision(rows, R.run_plan("demo"), "g", keep("LAB")) == ("lab-1", {"setup"})
    assert R.resume_decision(rows, R.run_plan("audit"), "g", keep("AUDIT")) == ("aud-1", set())
    assert R.suite_mode_label({}, "old", "LAB") == "LAB"                    # suites of an earlier version
    fin = [{"run_id": "aud-2", "step": "audit", "state": "SUCCESS", "ts": "3", "generation": "g"}]
    modes["aud-2"] = "AUDIT"
    assert R.finished_suite(rows + fin, R.run_plan("demo"), "g", keep("LAB")) is None     # evidence: LAB runs only
    assert R.finished_suite(rows + fin, R.run_plan("audit"), "g", keep("AUDIT")) == "aud-2"


def _audit_run_on_lab_install(state="SUCCESS"):
    r, w, tables, fs, _ = make(action="run", run_mode="AUDIT")
    started = []

    def job(key, params):
        started.append((key, dict(params)))
        tables.insert("cat.lab_s.test_results", {"run_id": params.get("suite_run_id")})
        return {"state": state, "run_id": 7, "url": "u", "error": "boom" if state != "SUCCESS" else ""}
    r.run_job = job
    r.base_params = lambda suite, groups: {"suite_run_id": suite}
    r.setup_personas = r.personas = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no personas in AUDIT"))
    r.schedule_evidence = lambda *a, **k: (_ for _ in ()).throw(AssertionError("no evidence schedule in AUDIT"))
    r.result_rows = lambda suite=None: [{"status": "PASS"}, {"status": "PASS"}, {"status": "FAIL"},
                                        {"status": "MANUAL"}]
    return r, tables, started


def test_rm_audit_run_on_a_lab_install_runs_only_the_audit_job():
    r, tables, started = _audit_run_on_lab_install()
    suite = r.run()
    assert [k for k, _ in started] == ["lab_audit"]                           # no setup, personas, collect
    assert started[0][1]["mode"] == "audit" and started[0][1]["suite_run_id"] == suite
    assert r.generation_record(r._dep)["suite_modes"] == {suite: "AUDIT"}
    (row,) = tables.rows("cat.lab_s.suite_runs")
    assert row["run_id"] == suite and row["mode"] == "AUDIT" and row["status"] == "SUCCESS"
    assert row["run_by"] == "someone" and row["started_from"] == "shell" and row["finished_at"] >= row["started_at"]
    assert (row["n_pass"], row["n_fail"], row["n_manual"], row["n_skip"]) == (2, 1, 1, 0)
    assert row["warehouse"] == "w1"                         # the warehouse name (the fake has no lookup: its ID)
    # then a LAB run on the same install: a new suite (the finished AUDIT run is never resumed), same tables
    r.cfg = R.Config(**{**{f: getattr(r.cfg, f) for f in R.Config.__dataclass_fields__}, "run_mode": ""})
    assert r.cfg.run_label == "LAB" and r.resume_point(r._dep) == (None, set())


def test_rm_failed_run_is_recorded_failed():
    r, tables, started = _audit_run_on_lab_install(state="FAILED")
    raises(r.run)
    (row,) = tables.rows("cat.lab_s.suite_runs")
    assert row["status"] == "FAILED" and row.get("finished_at") and row["mode"] == "AUDIT"


def test_rm_register_evolves_an_earlier_table_additively():
    r, w, tables, fs, _ = make(action="run", mode="audit", account_id="")
    r._dep.jobs = {"lab_audit": "2"}
    r.generation(r._dep, create=True)
    r.record_results_absence(r._dep)
    r.create_and_seal_results_tables(r._dep)
    full = "cat.lab_s.suite_runs"
    assert set(tables.columns(full)) == {c.split()[0] for c in SUITE_RUNS_COLS.split(", ")}     # a new install
    tables.t[full]["cols"] = {"run_id": "string", "mode": "string", "started_at": "timestamp"}   # an earlier one
    r.evolve_register(r._dep)
    assert set(tables.columns(full)) == {c.split()[0] for c in SUITE_RUNS_COLS.split(", ")}
    assert tables.ops.count(("add_columns", full)) == 1
    r.evolve_register(r._dep)                                                    # nothing left to add
    assert tables.ops.count(("add_columns", full)) == 1
    tables.t[full]["cols"]["status"] = "int"                                     # incompatible: stops, no write
    assert "incompatible columns" in raises(lambda: r.evolve_register(r._dep))
    tables.t[full]["id"] = "replaced"                                            # not the sealed table: refused
    tables.t[full]["cols"].pop("warehouse")
    tables.t[full]["cols"]["status"] = "string"
    raises(lambda: r.evolve_register(r._dep))
    assert tables.ops.count(("add_columns", full)) == 1
    # the job notebooks' first-writer MERGE names its columns (it works on the wider table)
    src = open(os.path.join(REPO, "src", "lib", "checks.py")).read()
    assert "INSERT (run_id, mode, started_at) VALUES (s.run_id, s.mode, s.started_at)" in src and "INSERT *" not in src
    assert R.register_counts({"PASS": 3, "PENDING": 1}) == {"n_pass": 3, "n_fail": 0, "n_skip": 0, "n_manual": 0,
                                                            "n_info": 0, "n_pending": 1, "n_missing": 0}


def test_rm_uninstall_export_has_every_run():
    r, w, tables, fs, _ = make(action="uninstall")
    tables.t["cat.lab_s.suite_runs"] = {"rows": [{"run_id": "b", "started_at": "2"}, {"run_id": "a", "started_at": "1"}],
                                        "props": {}, "id": "x", "owner": "someone"}
    r.result_rows = lambda suite=None: [{"suite_run_id": suite, "test_id": "T", "status": "PASS"}]
    assert [x["suite_run_id"] for x in r.all_result_rows()] == ["a", "b"]       # oldest first, every run
    src = open(os.path.join(REPO, "src", "lib", "runner.py")).read()
    body = src.split("    def export(self, dep: Deployment) -> dict:", 1)[1].split("\n    def ", 1)[0]
    assert "self.all_result_rows()" in body


def test_rm_audit_job_mode_comes_from_its_job_parameter():
    params = [NS(name="mode", default="lab"), NS(name="warehouse_id", default="w")]
    assert R.deployed_task_mode({"mode": R.JOB_PARAM_MODE}, params) == "lab"
    assert R.deployed_task_mode({"mode": "audit"}, []) == "audit"              # a deployment of an earlier version
    assert R.suite_mode_of(R.deployed_task_mode({"mode": R.JOB_PARAM_MODE}, params)) == "demo"


# ---------------------------------------------------------------------------------------------- RUN_AUDIT notebook
def test_rm_run_audit_notebook_guards():
    from test_notebooks import World, _detect
    text = open(os.path.join(REPO, "RUN_AUDIT.py")).read()
    assert 'purpose="run_audit"' in text and "widgets." not in text and "steps.run(" in text
    assert S.RUN_MODE_OF == {"run": "", "run_audit": "AUDIT", "uninstall": "", "evidence": ""}
    w = World()
    w.deploy("audit")
    from test_notebooks import _stops
    msg = _stops(lambda: _detect(w, purpose="run_audit"))
    assert "audit install" in msg and "Use the RUN notebook" in msg
    w = World()
    w.deploy("lab")                                         # no account ID anywhere: an AUDIT run doesn't need one
    lab, out = _detect(w, purpose="run_audit")
    assert lab.cfg.run_label == "AUDIT" and lab.cfg.run_suite == "audit" and "run mode   AUDIT" in out
    assert not w.created and lab.started_from == "git_folder"
    w2 = World()
    w2.deploy("lab")
    w2.config_account = ACCOUNT
    lab2, out2 = _detect(w2)                                # RUN on the same lab install: LAB
    assert lab2.cfg.run_label == "LAB" and "run mode   LAB" in out2


# ---------------------------------------------------------------------------------------------- dashboard
def test_rm_dashboard_has_exactly_two_global_filters():
    pages = {p["name"]: p for p in DASH["pages"]}
    assert set(pages) == {"overview", "history", "results", "compare", "filters"}
    filt = pages["filters"]
    assert filt["pageType"] == "PAGE_TYPE_GLOBAL_FILTERS"
    widgets = [l["widget"] for l in filt["layout"]]
    assert [w["spec"]["frame"]["title"] for w in widgets] == ["MODE", "RUN"]
    assert all(w["spec"]["widgetType"] == "filter-single-select" for w in widgets)
    for p in DASH["pages"]:                                 # no other filter anywhere
        if p["name"] != "filters":
            assert not any(str(l["widget"].get("spec", {}).get("widgetType", "")).startswith(("filter", "range"))
                           for l in p["layout"]), p["name"]
    mode_w, run_w = widgets
    for w, kw, opts in ((mode_w, "mode", "mode_options"), (run_w, "run", "run_options")):
        enc = w["spec"]["encodings"]["fields"]
        assert {e.get("parameterName") for e in enc if "parameterName" in e} == {kw}
        bound = {q["query"]["datasetName"] for q in w["queries"] if "parameters" in q["query"]}
        assert bound == set(S_PARAM())
        assert any(q["query"]["datasetName"] == opts and "fields" in q["query"] for q in w["queries"])
    # every parameterized dataset declares mode / run / run_id, default empty (= the latest)
    for d in DASH["datasets"]:
        if d["name"] in S_PARAM():
            assert [(p["keyword"], p["defaultSelection"]["values"]["values"]) for p in d["parameters"]] == \
                [("mode", [{"value": ""}]), ("run", [{"value": ""}]), ("run_id", [{"value": ""}])]


def S_PARAM():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gen_dashboard", os.path.join(REPO, "scripts", "gen_dashboard.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m.PARAM_DATASETS


def _sql(name):
    return "".join(next(d for d in DASH["datasets"] if d["name"] == name)["queryLines"])


def test_rm_dashboard_run_label_defaults_and_cascade():
    runs = _sql("results")
    # RUN is shown only as its UTC start time (seconds only when two runs of a mode start in the same minute)
    assert "to_utc_timestamp(started_at, current_timezone())" in runs
    assert "'yyyy-MM-dd HH:mm'" in runs and "'yyyy-MM-dd HH:mm:ss'" in runs and "' UTC') AS run_label" in runs
    # defaults: empty MODE = LAB if the install has LAB runs, else AUDIT; empty RUN = latest finished run of it
    assert "coalesce(nullif(:mode, '')" in runs and "THEN 'LAB'" in runs
    assert "WHEN r.finished_rank = 1 AND r.run_mode = p.sel_mode THEN 2" in runs
    assert "(status IS NULL OR (finished_at IS NOT NULL AND status <> 'RUNNING')) AS finished" in runs
    # RUN options: finished runs of the selected mode only (they cascade from MODE), newest first
    opts = _sql("run_options")
    assert "WHERE r.run_mode = p.sel_mode AND r.finished ORDER BY r.started_at DESC" in opts
    # modes of earlier versions (audit / demo) are read as AUDIT / LAB
    assert "WHEN 'DEMO' THEN 'LAB'" in runs
    # Overview: latest per mode, not filtered; Compare: against the previous run of the same mode
    assert "parameters" not in next(d for d in DASH["datasets"] if d["name"] == "overview")
    assert "r.run_mode = s.run_mode AND r.finished AND r.started_at < s.started_at" in _sql("compare")
    # the runner reads the same results dataset, by run ID or the latest of its mode
    assert R.results_query(DASH).startswith(runs) and R.result_args("AUDIT") == {"mode": "AUDIT", "run": "",
                                                                                   "run_id": ""}
    assert R.result_args("LAB", "suite-1")["run_id"] == "suite-1"


def test_rm_dashboard_is_generated_and_fields_bind():
    out = subprocess.run([sys.executable, os.path.join(REPO, "scripts", "gen_dashboard.py"), "--check"],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    for p in DASH["pages"]:
        assert p["layoutVersion"] == "GRID_V1"
        for l in p["layout"]:
            w = l["widget"]
            spec = w.get("spec") or {}
            if spec.get("widgetType") in ("table", "bar", "line"):
                names = {f["name"] for q in w["queries"] for f in q["query"]["fields"]}
                enc = spec["encodings"]
                used = [c["fieldName"] for c in enc.get("columns", [])] + \
                    [enc[k]["fieldName"] for k in ("x", "color") if k in enc] + \
                    ([enc["y"]["fieldName"]] if "fieldName" in enc.get("y", {}) else
                     [f["fieldName"] for f in enc.get("y", {}).get("fields", [])])
                assert set(used) <= names, (w["name"], set(used) - names)
    for d in DASH["datasets"]:
        assert all(ln.endswith("\n") for ln in d["queryLines"]) and not re.search(r"(?<!DISTINCT )\bFROM \w+\.\w+", "".join(
            d["queryLines"])), d["name"]                    # bare table names only
