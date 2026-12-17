"""Tests for run modes and the run register: a lab install runs LAB (personas, sandbox, every test) and AUDIT (only
the read-only workspace checks) into the same tables; one row per run in suite_runs; the RUN_AUDIT notebook; the
results dashboard (two global filters MODE and RUN, RUN labelled by its start time in the display time zone,
defaults = the latest finished run of the selected mode). Run through: python3 src/lib/test_checks.py (no Databricks
needed)."""
import io
import json
import os
import re
import subprocess
import sys
from contextlib import redirect_stderr
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lab_cli as CLI  # noqa: E402
import notebook_steps as S  # noqa: E402
import runner as R  # noqa: E402
from checks import RUN_MODES, SUITE_RUNS_COLS  # noqa: E402
from testsupport_fakes import ACCOUNT, FakeTables, make, raises  # noqa: E402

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
    from testsupport_notebooks import World, _detect
    text = open(os.path.join(REPO, "RUN_AUDIT.py")).read()
    assert 'purpose="run_audit"' in text and "widgets." not in text and "steps.run(" in text
    assert S.RUN_MODE_OF == {"run": "", "run_audit": "AUDIT", "uninstall": "", "evidence": ""}
    w = World()
    w.deploy("audit")
    from testsupport_notebooks import _stops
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
    assert set(pages) == {"overview", "history", "results", "compare", "inventory", "filters"}
    filt = pages["filters"]
    assert filt["pageType"] == "PAGE_TYPE_GLOBAL_FILTERS"
    widgets = [l["widget"] for l in filt["layout"]]
    assert [w["spec"]["frame"]["title"] for w in widgets] == ["MODE", "RUN"]
    assert all(w["spec"]["widgetType"] == "filter-single-select" for w in widgets)
    for p in DASH["pages"]:            # no other global filter; page filters: Inventory's Category, Compare's pickers
        if p["name"] == "compare":
            page_filters = [l["widget"] for l in p["layout"] if l["widget"].get("spec", {}).get("widgetType",
                                                                                               "").startswith("filter")]
            assert [w["spec"]["frame"]["title"] for w in page_filters] == ["BASE RUN", "COMPARE RUN", "Change"]
            for w, kw in zip(page_filters, ("base_run", "compare_run")):
                assert {q["query"]["datasetName"] for q in w["queries"] if "parameters" in q["query"]} == \
                    {"compare", "compare_runs"} == set(S_PARAM(kw))
                assert w["queries"][0]["query"]["datasetName"] == f"{kw}_options"
        elif p["name"] != "filters":
            page_filters = [l["widget"] for l in p["layout"]
                            if str(l["widget"].get("spec", {}).get("widgetType", "")).startswith(("filter", "range"))]
            if p["name"] == "inventory":
                assert [w["spec"]["frame"]["title"] for w in page_filters] == ["Category"]
                assert all("parameters" not in q["query"] for w in page_filters for q in w["queries"])
                assert {q["query"]["datasetName"] for q in page_filters[0]["queries"]} == {"inventory_summary",
                                                                                         "inventory_detail"}
            else:
                assert not page_filters, p["name"]
    mode_w, run_w = widgets
    for w, kw, opts in ((mode_w, "mode", "mode_options"), (run_w, "run", "run_options")):
        enc = w["spec"]["encodings"]["fields"]
        assert {e.get("parameterName") for e in enc if "parameterName" in e} == {kw}
        bound = {q["query"]["datasetName"] for q in w["queries"] if "parameters" in q["query"]}
        assert bound == set(S_PARAM(kw))
        assert any(q["query"]["datasetName"] == opts and "fields" in q["query"] for q in w["queries"])
    assert set(S_PARAM("mode")) == set(S_PARAM("run")) | {"compare", "compare_runs"}   # RUN: not on Compare
    # every parameterized dataset declares mode / run / run_id (Compare's: mode / base_run / compare_run), default
    # empty (= the default run) except the run pickers': their explicit default option (same rule)
    gen = _gen()
    defaults = {"mode": "", "run_id": "", "run": gen.RUN_DEFAULT, **gen.CMP_DEFAULTS}
    for d in DASH["datasets"]:
        if "parameters" in d:
            kws = ("mode", "base_run", "compare_run") if d["name"] in ("compare", "compare_runs") else \
                ("mode", "run", "run_id")
            assert [(p["keyword"], p["defaultSelection"]["values"]["values"]) for p in d["parameters"]] == \
                [(k, [{"value": defaults[k]}]) for k in kws]


def test_rm_compare_pickers_each_have_their_own_options_dataset():
    """BASE RUN / COMPARE RUN follow the working RUN filter pattern: a single-select whose options are the cmp_label
    field of a dataset no other widget uses, plus the parameter on compare and compare_runs. A filter's selection
    filters every widget of its page on the dataset of its options field (not the filter itself), so with one shared
    options dataset each picker's selection (empty by default) emptied the other's options."""
    page = next(p for p in DASH["pages"] if p["name"] == "compare")
    widgets = [l["widget"] for l in page["layout"]]
    by_name = {w["name"]: w for w in widgets}
    datasets = {d["name"]: d for d in DASH["datasets"]}
    for name, title, kw in (("filter_cmp_base", "BASE RUN", "base_run"),
                            ("filter_cmp_compare", "COMPARE RUN", "compare_run")):
        w = by_name[name]
        assert w["spec"]["widgetType"] == "filter-single-select" and w["spec"]["frame"]["title"] == title
        opts = f"{kw}_options"
        assert w["queries"][0] == {"name": f"opts_{name[len('filter_'):]}", "query": {
            "datasetName": opts, "fields": [{"name": "cmp_label", "expression": "`cmp_label`"}],
            "disaggregated": False}}
        enc = w["spec"]["encodings"]["fields"]
        assert enc[0] == {"fieldName": "cmp_label", "displayName": title, "queryName": w["queries"][0]["name"]}
        assert [e["parameterName"] for e in enc[1:]] == [kw, kw]
        assert {q["query"]["datasetName"] for q in w["queries"][1:]} == {"compare_runs", "compare"}
        assert all(q["query"]["parameters"] == [{"name": kw, "keyword": kw}] for q in w["queries"][1:])
        assert "parameters" not in datasets[opts]                     # the options don't depend on any picker
        others = {q["query"]["datasetName"] for o in widgets if o is not w for q in o.get("queries", ())}
        assert opts not in others, opts                               # no other picker filters these options
    gen = _gen()                                                      # the same query but for the default option
    base_q, cmp_q = ("".join(datasets[f"{k}_options"]["queryLines"]) for k in ("base_run", "compare_run"))
    assert base_q.replace(gen.CMP_DEFAULTS["base_run"], gen.CMP_DEFAULTS["compare_run"]) == cmp_q != base_q
    assert "compare_options" not in datasets
    # the same rule everywhere: a filter's options dataset is used by no other widget of its page, and a global
    # filter's by no widget at all except that filter
    glob = [l["widget"] for p in DASH["pages"] if p["pageType"] == "PAGE_TYPE_GLOBAL_FILTERS" for l in p["layout"]]
    for p in DASH["pages"]:
        ws = [l["widget"] for l in p["layout"]]
        for w in ws:
            if w.get("spec", {}).get("widgetType") != "filter-single-select":
                continue
            opts = {q["query"]["datasetName"] for q in w["queries"] if "fields" in q["query"]}
            scope = [o for pp in DASH["pages"] for l in pp["layout"] for o in [l["widget"]]] if w in glob else ws
            used = {q["query"]["datasetName"] for o in scope if o is not w for q in o.get("queries", ())
                    if "fields" in q["query"]}
            assert not opts & used, (w["name"], opts & used)


def _gen():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gen_dashboard", os.path.join(REPO, "scripts", "gen_dashboard.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def S_PARAM(keyword):
    return _gen().param_datasets(keyword)


def test_rm_run_pickers_default_to_their_first_option():
    """RUN, BASE RUN, COMPARE RUN: no blank entry. The options dataset lists the explicit default option first, the
    same value is the parameter's default on every dataset the filter sets (so it shows selected), and the selection
    SQL treats it as empty (the default rule; behaviour: test_dashboard_sql.py)."""
    gen = _gen()
    datasets = {d["name"]: d for d in DASH["datasets"]}
    widgets = {l["widget"]["name"]: l["widget"] for p in DASH["pages"] for l in p["layout"]}
    for name, kw, label in (("filter_run", "run", gen.RUN_DEFAULT),
                            ("filter_cmp_base", "base_run", gen.CMP_DEFAULTS["base_run"]),
                            ("filter_cmp_compare", "compare_run", gen.CMP_DEFAULTS["compare_run"])):
        w = widgets[name]
        opts_ds, field = w["queries"][0]["query"]["datasetName"], w["queries"][0]["query"]["fields"][0]["name"]
        q = "".join(datasets[opts_ds]["queryLines"])
        assert f"SELECT '{label}' AS {field}, NULL AS started_at, NULL AS run_id, 0 AS opt_ord" in q
        assert q.rstrip().endswith("ORDER BY opt_ord, started_at DESC, run_id DESC")
        assert "LIMIT" not in q.split("AS opt_ord", 1)[1]                    # every run
        for qq in w["queries"][1:]:
            p = next(p for p in datasets[qq["query"]["datasetName"]]["parameters"] if p["keyword"] == kw)
            assert p["defaultSelection"]["values"]["values"] == [{"value": label}]
        assert label.startswith("(") and label < "0" and "'" not in label   # sorts first, never a real label
        assert gen.picked(kw) == f":{kw} NOT IN ('', '{label}')"
        for ds in ("results", "selection") if kw == "run" else ("compare", "compare_runs"):
            assert gen.picked(kw) in "".join(datasets[ds]["queryLines"]), (kw, ds)


def _sql(name):
    return "".join(next(d for d in DASH["datasets"] if d["name"] == name)["queryLines"])


def test_rm_dashboard_run_label_defaults_and_cascade():
    runs = _sql("results")
    # RUN: start in the display time zone, the zone and the run ID's tag (the whole ID where tags collide), so a label
    # names exactly one run; an unfinished run says so. The zone: the LATEST run's (UTC when it has none). Times are
    # converted from the UTC instant, independent of the session time zone. Never a hard-coded ' UTC'.
    local = ("convert_timezone('UTC', z.tz, timestampadd(MICROSECOND, unix_micros(r.started_at), "
             "TIMESTAMP_NTZ'1970-01-01 00:00:00')) AS started_local")
    assert local in runs and "to_utc_timestamp" not in runs and "from_utc_timestamp" not in runs
    assert "coalesce((SELECT run_tz FROM reg ORDER BY started_at DESC, run_id DESC LIMIT 1), 'UTC') AS tz" in runs
    assert "' UTC'" not in runs and "CASE WHEN same_tag > 1 THEN run_id ELSE substr(run_id, -6) END" in runs
    assert "CASE WHEN finished THEN '' ELSE ' (unfinished)' END) AS run_label" in runs
    # defaults: empty MODE = LAB if the install has LAB runs, else AUDIT; empty RUN = its default run (the latest
    # SUCCESS run, else the latest finished, else the latest; behaviour: test_dashboard_sql.py)
    assert "coalesce(nullif(:mode, '')" in runs and "THEN 'LAB'" in runs
    assert "WHEN r.default_rank = 1 AND r.run_mode = p.sel_mode THEN 2" in runs
    assert "PARTITION BY run_mode ORDER BY CASE WHEN finished AND coalesce(status, 'SUCCESS') = 'SUCCESS' THEN 0" in runs
    assert "(r.status IS NULL OR (r.finished_at IS NOT NULL AND r.status <> 'RUNNING')) AS finished" in runs
    # RUN options: every run of the selected mode (they cascade from MODE), newest first, no limit
    opts = _sql("run_options")
    assert "FROM runs r CROSS JOIN pick p\n  WHERE r.run_mode = p.sel_mode\n) o\nORDER BY opt_ord, started_at DESC" \
        in opts and "LIMIT" not in opts.split("SELECT r.run_label", 1)[1]
    # any run of the mode is selectable, and :run resolves to a run ID only if exactly one run has that label
    assert "WHERE :run NOT IN ('', '" + _gen().RUN_DEFAULT + "') AND r.run_label = :run AND r.run_mode = p.sel_mode" \
        in runs
    assert "WHEN c.n = 1 AND r.run_id = c.run_id THEN 1" in runs
    # modes of earlier versions (audit / demo) are read as AUDIT / LAB
    assert "WHEN 'DEMO' THEN 'LAB'" in runs
    # Overview: latest per mode, not filtered; Compare: its default base is the run of the same mode before it
    assert "parameters" not in next(d for d in DASH["datasets"] if d["name"] == "overview")
    assert "(l.started_at < c.started_at OR (l.started_at = c.started_at AND l.run_id < c.run_id))" in _sql("compare")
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
            if spec.get("widgetType") == "custom-vega-viz":         # Run history: Vega-Lite over run_history
                names = [f["name"] for q in w["queries"] for f in q["query"]["fields"]]
                assert [f["fieldName"] for f in spec["encodings"]["fields"]] == names
                assert spec["data"]["queryName"] == w["queries"][0]["name"] and spec["version"] == 1
                vl = json.loads(spec["jsonSpec"]["spec"])
                assert vl["data"] == {"name": "databricks_query"}
                assert set(vl["transform"][0]["fold"]) | {vl["encoding"]["x"]["field"]} <= set(names)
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


def test_rm_inference_table_recorded_when_it_appears_after_the_last_step():
    """Seen live: the platform writes the model service's inference table asynchronously, after the last step.
    Its ID is recorded the first time the runner sees it: after each step, at the end of run, after evidence and at
    the start of uninstall (before the checkpoint copies the record); a resumed uninstall takes the recorded ID."""
    r, w, tables, fs, _ = make(action="uninstall")
    r.generation(r._dep, create=True)
    r.record_inference_absence(r._dep)                       # absent before the first request
    full = r.inference_table_full()
    tables.t[full] = {"rows": [], "props": {}, "id": "inf-late", "owner": "someone"}   # appears after the steps
    r.seal_inference_table(r._dep)
    assert r.generation_record(r._dep)["inference_table"]["table_id"] == "inf-late"
    src = open(os.path.join(REPO, "src", "lib", "runner.py")).read()
    run = src.split("    def run(self, resume_id", 1)[1].split("\n    def ", 1)[0]
    assert run.index("self.schedule_evidence(") < run.index("self.seal_inference_table(dep)") < \
        run.index('self.register_end(dep, suite, "SUCCESS")')
    ev = src.split("    def evidence(self, shown", 1)[1].split("\n    def ", 1)[0]
    assert "self.seal_inference_table(dep)" in ev
    td = src.split("    def teardown(self, apply: bool)", 1)[1].split("\n    def ", 1)[0]
    assert td.index("self.seal_inference_table(dep)") < td.index('"inference_table": gen_rec.get("inference_table")')
    assert 'cp["inference_table"] = gen_rec["inference_table"]' in td            # a resumed uninstall


# ---------------------------------------------------------------------------------------------- uninstall resume
def test_rm_store_dropped_in_progress_needs_the_sealed_checkpoints_proof():
    sch = "cat.lab_s"
    base = {"bundle_resources": [["model_service", "cat.lab_s.x_chat"], ["dashboard", "d1"],
                                 ["runner_tables", sch], ["schema", sch], ["job", "2"]],
            "phases": {"identities": "pending_account_admin",
                       "destroyed": ["model_service:cat.lab_s.x_chat", "dashboard:d1"]},
            "receipts": [{"kind": "service_principal", "state": "pending_account_admin"}]}
    gone = {"receipts": False, "bindings": False}
    assert R.store_dropped_in_progress(base, sch, gone)                   # the live case: runner_tables in progress
    alt = json.loads(json.dumps(base))
    alt["phases"]["destroyed"].remove("dashboard:d1")                     # an earlier resource isn't destroyed
    assert not R.store_dropped_in_progress(alt, sch, gone)
    assert not R.store_dropped_in_progress(base, sch, {"receipts": True, "bindings": False})   # a table is there
    for ph in ("unresolved", None):                                       # the identities phase didn't finish
        alt = json.loads(json.dumps(base))
        alt["phases"]["identities"] = ph
        assert not R.store_dropped_in_progress(alt, sch, gone)
    alt = dict(base, receipts=[])                                         # no receipts kept in the checkpoint
    assert not R.store_dropped_in_progress(alt, sch, gone)
    alt = json.loads(json.dumps(base))
    alt["phases"]["destroyed"].append(f"runner_tables:{sch}")             # already done: another path
    assert not R.store_dropped_in_progress(alt, sch, gone)
    assert not R.store_dropped_in_progress(None, sch, gone) and not R.store_dropped_in_progress(base, sch, {})


def _runner_tables_case(inference_id):
    r, w, tables, fs, _ = make(action="uninstall")
    tables.t["cat.lab_s.lab_runner_steps"] = {"rows": [], "props": {R.KIND_PROP: "steps"}, "id": "s", "owner": "x"}
    full = r.inference_table_full()
    tables.t[full] = {"rows": [], "props": {}, "id": "inf-1", "owner": "x"}
    dropped = []
    st = NS(full={"receipts": "cat.lab_s.lab_identity_receipts", "bindings": "cat.lab_s.lab_persona_bindings"},
            drop=lambda: dropped.append("store"))
    saved = []
    r.save_checkpoint = lambda cp, dep, root_too=True: saved.append(json.loads(json.dumps(cp, default=str)))
    cp = {"deployment": r._dep.as_dict(), "inference_table": {"table": full, "absent_before": True,
                                                               "table_id": inference_id}}
    return r, tables, st, cp, dropped, saved, full


def test_rm_unprovable_inference_table_is_left_and_the_rest_removed():
    """Seen live: the inference table exists before the first run (Deploy creates it with the service), so no ID is
    ever recorded. It is never dropped: left for manual review, with its schema and the deployment folder; every
    other proven resource is still removed and uninstall ends listing what is left."""
    r, tables, st, cp, dropped, saved, full = _runner_tables_case(None)   # no ID recorded
    cp["inference_table"]["absent_before"] = False
    assert r._destroy("runner_tables", "cat.lab_s", cp, st) is None        # the step itself completes
    assert full in tables.t and "cat.lab_s.lab_runner_steps" not in tables.t and dropped == ["store"]
    assert cp["left_for_manual_review"] == [["tables", "inference_table", full]]
    assert "existed before the first run" in cp["left_reasons"][full]
    # the schema: only the left table is still in it -> left too (never dropped); anything else in it -> stop
    r.schema_inventory = lambda rid: {"table": [full.rsplit(".", 1)[-1]]}
    sqls = []
    r.sql = NS(run=lambda q, **k: sqls.append(q))
    assert r._destroy("schema", "cat.lab_s", cp, None) == R.LEFT and not sqls
    assert ["schemas", "lab", "cat.lab_s"] in cp["left_for_manual_review"]
    r.schema_inventory = lambda rid: {"table": [full.rsplit(".", 1)[-1], "someone_elses"]}
    assert "not empty" in raises(lambda: r._destroy("schema", "cat.lab_s", cp, None)) and not sqls
    # the deployment folder is kept while anything is left
    assert r._destroy("bundle_folder", r.bound_root(), cp, None) == R.LEFT
    # a table that IS provable is still dropped by the same step (other test) and an ID mismatch is never dropped
    r2, tables2, st2, cp2, dropped2, _, full2 = _runner_tables_case("other-id")
    r2._destroy("runner_tables", "cat.lab_s", cp2, st2)
    assert full2 in tables2.t and cp2["left_for_manual_review"][0][2] == full2


def test_rm_runner_tables_records_the_store_drop_in_the_checkpoint():
    r, tables, st, cp, dropped, saved, full = _runner_tables_case("inf-1")
    r._destroy("runner_tables", "cat.lab_s", cp, st)
    assert dropped == ["store"] and full not in tables.t and "cat.lab_s.lab_runner_steps" not in tables.t
    assert saved and saved[0]["identity_store_dropped"]["tables"] == sorted(st.full.values())   # saved at once
    src = open(os.path.join(REPO, "src", "lib", "runner.py")).read()
    td = src.split("    def teardown(self, apply: bool)", 1)[1].split("\n    def ", 1)[0]
    assert 'bool((cp or {}).get("identity_store_dropped"))' in td and "store_dropped_in_progress(" in td


def _left_case():
    """The live state after the leave-behind: the inference table and the lab schema left for manual review."""
    from testsupport_fakes import NotFound
    r, w, tables, fs, _ = make(action="uninstall")
    full = r.inference_table_full()
    tables.t[full] = {"rows": [], "props": {}, "id": "inf-1", "owner": "x"}
    state = {"schema": True}
    sqls = []                                                     # the schema deletes (Unity Catalog API)

    def delete(rid, **kw):
        sqls.append((rid, kw))
        state["schema"] = False
    w.schemas = NS(get=lambda rid: NS(full_name=rid) if state["schema"] else (_ for _ in ()).throw(NotFound(rid)),
                   delete=delete)
    r.sql = NS(run=lambda q_, **k: (_ for _ in ()).throw(AssertionError("no SQL: the warehouse may be gone")))
    cp = {"deployment": r._dep.as_dict(),
          "left_for_manual_review": [["tables", "inference_table", full], ["schemas", "lab", "cat.lab_s"]],
          "left_reasons": {full: "no table ID recorded", "cat.lab_s": "holds table labrm_chat_payload"}}
    return r, w, tables, cp, sqls, full, state


def test_rm_manual_review_resolved_by_hand_is_cleared_on_resume():
    """The review's reproduction: the owner drops the unprovable inference table by hand and runs uninstall again.
    The live re-check clears that entry; the schema is then empty, dropped and verified gone, which clears its
    entry; nothing is left, so the deployment folder is no longer kept."""
    r, w, tables, cp, sqls, full, state = _left_case()
    tables.t.pop(full)                                             # dropped by hand
    assert r.recheck_manual_review(cp) is True
    assert cp["left_for_manual_review"] == [["schemas", "lab", "cat.lab_s"]]   # the schema still exists: kept
    r.schema_inventory = lambda rid: {}
    assert r._destroy("schema", "cat.lab_s", cp, None) is None and sqls == [("cat.lab_s", {})]   # no SQL, no force
    assert cp["left_for_manual_review"] == [] and cp["left_reasons"] == {}
    how = {x["id"]: x["how"] for x in cp["manual_review_resolved"]}
    assert how == {full: "live re-check on resume: structured not-found",
                   "cat.lab_s": "dropped by this uninstall once empty (verified gone)"}
    # no longer blocked: the folder step goes past the manual-review check into the folder's own proofs (the
    # fixture's path is a notebook, so those stop it here)
    msg = raises(lambda: r._destroy("bundle_folder", r.bound_root(), cp, None))
    assert "not the bundle's own folder" in msg and "manual review" not in msg
    src = open(os.path.join(REPO, "src", "lib", "runner.py")).read()
    td = src.split("    def teardown(self, apply: bool)", 1)[1].split("\n    def ", 1)[0]
    assert "if resumed_cp and cp.get(\"left_for_manual_review\") and self.recheck_manual_review(cp):" in td


def test_rm_manual_review_still_present_or_unreadable_stays_blocked():
    from testsupport_fakes import PermissionDenied
    r, w, tables, cp, sqls, full, state = _left_case()
    assert r.recheck_manual_review(cp) is False and len(cp["left_for_manual_review"]) == 2      # still present
    r.schema_inventory = lambda rid: {"table": [full.rsplit(".", 1)[-1]]}
    assert r._destroy("schema", "cat.lab_s", cp, None) == R.LEFT and not sqls                  # still held
    assert r._destroy("bundle_folder", r.bound_root(), cp, None) == R.LEFT                     # folder kept
    w.tables = NS(get=lambda full_: (_ for _ in ()).throw(PermissionDenied("denied")))         # unreadable
    tables.t.pop(full)
    assert r.live_presence("tables", full) == "unknown" and r.recheck_manual_review(cp) is False
    assert ["tables", "inference_table", full] in cp["left_for_manual_review"] and "manual_review_resolved" not in cp
    assert r.live_presence("vector_indexes", "x") == "unknown"                 # a kind it can't read: kept


def test_rm_run_history_chart_is_time_by_status():
    """Run history: x = the run's start (temporal, display zone), y = tests per status, one series per status with
    its fixed color and marker shape, a legend, a tooltip; MODE filters it (run_history is a parameterized dataset)."""
    hist = next(p for p in DASH["pages"] if p["name"] == "history")
    w = next(l["widget"] for l in hist["layout"] if l["widget"]["name"] == "hist_trend")
    assert w["queries"][0]["query"]["datasetName"] == "run_history" and "run_history" in S_PARAM("mode")
    vl = json.loads(w["spec"]["jsonSpec"]["spec"])
    assert vl["encoding"]["x"] == {"field": "started_iso", "type": "temporal", "title": "Run start (display time zone)",
                                   "axis": {"format": "%Y-%m-%d %H:%M", "labelAngle": 0, "labelOverlap": True}}
    color = vl["encoding"]["color"]
    assert color["scale"]["domain"] == ["PASS", "FAIL", "SKIP", "MANUAL", "INFO", "PENDING", "MISSING"]
    assert dict(zip(color["scale"]["domain"], color["scale"]["range"]))["FAIL"] == "#E34948"
    assert dict(zip(color["scale"]["domain"], color["scale"]["range"]))["PASS"] == "#008300"
    assert color["legend"] and [l["mark"]["type"] for l in vl["layer"]] == ["line", "point"]
    point = vl["layer"][1]
    assert point["mark"]["size"] >= 64 and point["encoding"]["shape"]["scale"]["domain"] == color["scale"]["domain"]
    assert {t["field"] for t in point["encoding"]["tooltip"]} == {"run", "status", "tests"}
    sql = _sql("run_history")
    assert ("concat(substr(string(r.started_local), 1, 10), 'T', substr(string(r.started_local), 12, 8)) "
            "AS started_iso") in sql and "date_format" not in sql
    assert "FROM runs r CROSS JOIN pick p WHERE r.run_mode = p.sel_mode" in sql


def test_rm_display_timezone_from_the_deployment_into_the_register():
    """display_timezone: a bundle variable, deployed as the audit job's parameter; the runner reads it from the
    deployed job and records it (validated) in each run's register row; stored times stay UTC."""
    import yaml
    from testsupport_notebooks import World
    bundle = yaml.safe_load(open(os.path.join(REPO, "databricks.yml")))
    assert bundle["variables"]["display_timezone"]["default"] == "Asia/Singapore"
    job = yaml.safe_load(open(os.path.join(REPO, "resources", "lab_audit.job.yml")))["resources"]["jobs"]["lab_audit"]
    assert {"name": "display_timezone", "default": "${var.display_timezone}"} in job["parameters"]
    assert "display_timezone STRING" in SUITE_RUNS_COLS
    w = World()
    root = w.deploy("audit")
    cfg = R.parse_config({"action": "preflight", "target": "audit", "catalog": "cat", "prefix": "pfx"})
    assert R.find_deployment(w.client(), cfg, w.read_text, root).display_timezone == "Asia/Singapore"
    assert [R.display_zone(v) for v in ("Asia/Singapore", "utc", "Etc/UTC", " Europe/Berlin ", "", None,
                                        "Mars/Olympus", "SGT", "+08:00", "Asia/Singapore'; DROP")] == \
        ["Asia/Singapore", "UTC", "UTC", "Europe/Berlin", None, None, None, None, None, None]
    r, tables, _ = _audit_run_on_lab_install()
    r._dep.display_timezone = "Asia/Singapore"
    r.run()
    (row,) = tables.rows("cat.lab_s.suite_runs")
    assert row["display_timezone"] == "Asia/Singapore"
    logs = []
    r2, tables2, _ = _audit_run_on_lab_install()
    r2._dep.display_timezone, r2.log = "Mars/Olympus", logs.append
    r2.run()
    (row2,) = tables2.rows("cat.lab_s.suite_runs")
    assert row2["display_timezone"] == "UTC"                 # recorded as UTC: what the log and the dashboard say
    assert any("display_timezone 'Mars/Olympus'" in str(m) and "the dashboard shows UTC" in str(m) for m in logs)
    logs3 = []
    r3, tables3, _ = _audit_run_on_lab_install()
    r3._dep.display_timezone, r3.log = None, logs3.append     # a job deployed before display_timezone existed
    r3.run()
    assert tables3.rows("cat.lab_s.suite_runs")[0]["display_timezone"] == "UTC"
    assert any("has no display_timezone" in str(m) for m in logs3)
    # a resumed run overwrites the zone too (an unusable value never leaves an earlier zone in place)
    r2._dep.display_timezone = "Asia/Singapore"
    r2.register_start(r2._dep, row2["run_id"])
    r2._dep.display_timezone = "Mars/Olympus"
    r2.register_start(r2._dep, row2["run_id"])
    assert tables2.rows("cat.lab_s.suite_runs")[0]["display_timezone"] == "UTC"


# ./lab results without --run: the dashboard's default run, and what it skipped (review of #28)
def _reg(run_id, start, status="SUCCESS", finished=True, n_pass=5, mode="LAB"):
    return {"run_id": run_id, "mode": mode, "started_at": start, "status": status,
            "finished_at": start if finished else None, "n_pass": n_pass, "n_fail": 0, "n_skip": 0, "n_manual": 0,
            "n_info": 0, "n_missing": 149 if not n_pass else 0}


def test_rm_results_heading_names_the_shown_run_and_why():
    a, b = _reg("suite-a", "2026-12-16 10:16"), _reg("suite-b", "2026-12-17 00:36", status="FAILED", n_pass=0)
    aud = _reg("suite-x", "2026-12-18 00:00", status="FAILED", n_pass=0, mode="AUDIT")      # other mode: ignored
    assert R.results_heading([a, aud], "LAB", "suite-a") == "latest successful LAB run suite-a"
    assert R.results_heading([a, b, aud], "LAB", "suite-a") == (
        "latest successful LAB run suite-a (the newer run suite-b FAILED: no results recorded; "
        "show it with ./lab results --run suite-b)")
    c = _reg("suite-c", "2026-12-17 05:00", finished=False, status="RUNNING", n_pass=None)
    assert R.results_heading([a, b, c], "LAB", "suite-a") == (
        "latest successful LAB run suite-a (the newer run suite-c is unfinished, and 1 more newer run; "
        "show it with ./lab results --run suite-c)")
    f1 = dict(b, n_pass=3)                                                 # FAILED with results
    assert R.results_heading([f1], "LAB", "suite-b") == "latest finished LAB run suite-b (FAILED; no successful LAB run)"
    assert R.results_heading([f1, c], "LAB", "suite-b") == (
        "latest finished LAB run suite-b (FAILED; no successful LAB run; the newer run suite-c is unfinished; "
        "show it with ./lab results --run suite-c)")
    assert R.results_heading([c], "LAB", "suite-c") == "latest LAB run suite-c (unfinished; no finished LAB run)"
    assert R.results_heading([dict(a, status=None)], "LAB", "suite-a") == "latest successful LAB run suite-a"


def test_rm_results_run_option_picks_one_run():
    reg = [_reg("suite-20261216T101633Z-d82bce", "1"),
           _reg("suite-20261217T003649Z-7bf7ba", "2", status="FAILED", n_pass=0)]
    for ref in ("suite-20261217T003649Z-7bf7ba", "7bf7ba", "2026-12-17 08:36 Asia/Singapore · 7bf7ba"):
        assert R.resolve_run(reg, ref) == "suite-20261217T003649Z-7bf7ba"
    assert "no run" in raises(lambda: R.resolve_run(reg, "ffffff"))
    assert "2 runs" in raises(lambda: R.resolve_run(reg + [_reg("suite-x-00f7ba", "3")], "f7ba"))   # ambiguous
    assert CLI.parse_args(["results", "--run", "7bf7ba"]).run_ref == "7bf7ba"
    with redirect_stderr(io.StringIO()):
        try:
            CLI.parse_args(["run", "--run", "7bf7ba"])
            assert False
        except SystemExit:
            pass
    r, w, tables, fs, _ = make(action="results")
    tables.t["cat.lab_s.suite_runs"] = {"rows": reg, "props": {}, "id": "x", "owner": "someone"}
    got = []
    r.result_rows = lambda suite=None: got.append(suite) or [{"test_id": "P-01", "persona": "admin",
                                                               "status": "MISSING", "suite_run_id": suite}]
    logs = []
    r.log = logs.append
    r.results(run_ref="7bf7ba")
    assert got == ["suite-20261217T003649Z-7bf7ba"]
    assert any(x.startswith("run suite-20261217T003649Z-7bf7ba (LAB") for x in logs)
    logs.clear()
    r.result_rows = lambda suite=None: [{"test_id": "P-01", "persona": "admin", "status": "PASS",
                                         "suite_run_id": suite or "suite-20261216T101633Z-d82bce"}]
    r.results()                                                           # the default: says what it skipped
    assert any(x.startswith("latest successful LAB run suite-20261216T101633Z-d82bce (the newer run "
                            "suite-20261217T003649Z-7bf7ba FAILED: no results recorded; show it with ./lab results "
                            "--run suite-20261217T003649Z-7bf7ba) (LAB on the") for x in logs), logs
