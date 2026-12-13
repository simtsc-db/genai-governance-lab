"""Tests for the Git-folder notebooks (RUN, UNINSTALL, EVIDENCE) and notebook_steps.py: the deployment is detected
(none / one / both targets / databricks.yml mismatch / account ID inference), the notebooks have no action, target,
catalog, prefix, warehouse or confirm setting (the one exception: a `target` widget when both targets are deployed),
Run all runs only what the preflight cell showed, and the uninstall cell removes nothing unless the UNINSTALL notebook's
`confirm` widget (default false) is true.
Run through: python3 src/lib/test_checks.py (no Databricks needed)."""
import functools
import json
import os
import re
import sys
import tempfile
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import notebook_steps as S  # noqa: E402
import runner as R  # noqa: E402
from test_runner import ROOT, NotFound, fixture_inventory, make, raises, unseal_fixture  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
NOTEBOOKS = ("RUN.py", "RUN_AUDIT.py", "UNINSTALL.py", "EVIDENCE.py")
ACC = "1" * 8 + "-2222-3333-4444-" + "5" * 12          # built, so no literal UUID sits in this file
USER = "someone"


# ---------------------------------------------------------------------------------------------- fakes
def _state(target, catalog="cat", prefix="pfx", own_wh=None, jobs=None):
    st = {"resources.jobs.lab_audit": {"__id__": "11" if target == "audit" else "21"},
          "resources.schemas.lab": {"__id__": f"{catalog}.{prefix}_genai_{target}"}}
    if target == "lab":
        st["resources.jobs.lab_setup"] = {"__id__": "22"}
    if own_wh:
        st["resources.sql_warehouses.lab_warehouse"] = {"__id__": own_wh}
    for k, v in (jobs or {}).items():
        st[f"resources.jobs.{k}"] = {"__id__": v}
    return json.dumps({"state": st})


def _job(jid, target, catalog="cat", prefix="pfx", wh="wh1", mode=None, user=USER):
    root = R.bundle_root(user, target)
    return NS(job_id=int(jid), settings=NS(
        deployment=NS(kind="BUNDLE", metadata_file_path=f"{root}/state/metadata.json"),
        tasks=[NS(task_key="settings", notebook_task=NS(
            notebook_path=f"{root}/files/src/notebooks/20_audit_settings",
            base_parameters={"catalog": catalog, "schema": f"{prefix}_genai_{target}", "mode": mode or target}))],
        parameters=[NS(name="warehouse_id", default=wh)]))


class World:
    """A workspace with 0, 1 or 2 deployments of this bundle by USER (files by path, jobs by ID)."""

    def __init__(self):
        self.files, self.jobs, self.widgets, self.created = {}, {}, {}, []
        self.account_rows, self.config_account = None, ""
        self.deleted = []

    def deploy(self, target, catalog="cat", prefix="pfx", wh="wh1", own=False, mode=None):
        root = R.bundle_root(USER, target)
        self.files[f"{root}/state/resources.json"] = _state(target, catalog, prefix, own_wh=wh if own else None)
        self.files[f"{root}/state/metadata.json"] = json.dumps({"config": {"bundle": {"target": target}}})
        jid = "11" if target == "audit" else "21"
        self.jobs[jid] = _job(jid, target, catalog, prefix, wh, mode)
        return root

    def deploy_other(self, user, target, catalog="cat", prefix="pfx", jid="77"):
        """Another user's deployment with the same catalog, prefix and job name (its own bundle root)."""
        root = R.bundle_root(user, target)
        self.files[f"{root}/state/resources.json"] = json.dumps({"state": {
            "resources.jobs.lab_audit": {"__id__": jid},
            "resources.schemas.lab": {"__id__": f"{catalog}.{prefix}_genai_{target}"}}})
        self.files[f"{root}/state/metadata.json"] = json.dumps({"config": {"bundle": {"target": target}}})
        self.jobs[jid] = _job(jid, target, catalog, prefix, user=user)
        return root

    def read(self, path):
        return self.files.get(path)

    def read_text(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def client(self):
        def get(jid):
            if str(jid) not in self.jobs:
                raise NotFound(f"job {jid} does not exist")
            return self.jobs[str(jid)]

        def lst(name=None):
            return [NS(job_id=j.job_id) for j in self.jobs.values()
                    if name == f"{j.settings.tasks[0].notebook_task.base_parameters['schema'].split('_genai_')[0]}"
                               "_audit"]
        return NS(config=NS(host="https://x", account_id=self.config_account), get_workspace_id=lambda: 42,
                  current_user=NS(me=lambda: NS(user_name=USER, groups=[NS(display="admins")])),
                  jobs=NS(get=get, list=lst, delete=lambda job_id: (self.deleted.append(job_id),
                                                                     self.jobs.pop(str(job_id), None))),
                  warehouses=NS(get=lambda i: NS(name="lab wh", enable_serverless_compute=True, cluster_size="2X-Small",
                                                 state=NS(value="STOPPED"), warehouse_type=NS(value="PRO"))))

    def dbutils(self):
        world = self

        def get(k):
            if k not in world.widgets:
                raise ValueError(f"no widget {k}")
            return world.widgets[k]

        def make(kind):
            def create(k, default, *a):
                world.created.append((kind, k))
                world.widgets.setdefault(k, default)
            return create
        return NS(widgets=NS(get=get, text=make("text"), dropdown=make("dropdown")))

    def spark(self):
        def sql(stmt, args=None):
            if self.account_rows is None:
                raise PermissionError("TABLE_OR_VIEW_NOT_FOUND system.access.workspaces_latest")
            return NS(collect=lambda: [NS(asDict=lambda r=r: r) for r in self.account_rows])
        return NS(sql=sql)


def _git_folder(catalog="cat", prefix="pfx", choice="existing", existing_id="wh1", target_vars=None):
    """A Git folder copy: databricks.yml with these defaults and include lines, plus warehouse/existing.yml."""
    import yaml
    d = tempfile.mkdtemp()
    b = yaml.safe_load(open(os.path.join(REPO, "databricks.yml")))
    b["variables"]["catalog"]["default"] = catalog
    b["variables"]["prefix"]["default"] = prefix
    b["include"] = list(b["include"]) + [R.WAREHOUSE_CHOICES[c] for c in (
        ("existing", "created") if choice == "both" else (choice,) if choice else ())]
    if target_vars:
        b["targets"] = {**b["targets"], **target_vars}
    os.makedirs(os.path.join(d, "warehouse"))
    with open(os.path.join(d, "databricks.yml"), "w") as f:
        yaml.safe_dump(b, f)
    with open(os.path.join(d, "warehouse", "existing.yml"), "w") as f:
        yaml.safe_dump({"variables": {"warehouse_id": {"description": "x", **(
            {"default": existing_id} if existing_id else {})}}}, f)
    return d


def _detect(world, purpose="run", root=None, **gf):
    logs = []
    lab = S.detect(world.dbutils(), world.spark(), lambda rows: None, root or _git_folder(**gf), purpose,
                   w=world.client(), log=logs.append, read=world.read,
                   runner_cls=functools.partial(R.Runner, read_text=world.read_text, sleep=lambda s: None,
                                                tables=NS(), sql=NS()))
    return lab, "\n".join(map(str, logs))


def _stops(fn):
    try:
        fn()
    except S.StepStop as e:
        return str(e)
    raise AssertionError("expected the cell to stop")


# ---------------------------------------------------------------------------------------------- detection
def test_nb_detect_none_deployed_says_deploy_first():
    w = World()
    assert R.detect_deployments(USER, w.read, lambda j: None) == []
    msg = _stops(lambda: _detect(w))
    assert "Deploy first" in msg and "databricks.yml" in msg and not w.created


def test_nb_detect_one_deployment_prints_it_and_creates_no_widget():
    w = World()
    root = w.deploy("audit", catalog="ai_cat", prefix="labnb", wh="wh9")
    lab, out = _detect(w, catalog="ai_cat", prefix="labnb", existing_id="wh9")
    assert lab.cfg.target == "audit" and lab.cfg.full_schema == "ai_cat.labnb_genai_audit"
    assert lab.cfg.prefix == "labnb" and lab.cfg.warehouse_id == "wh9" and lab.cfg.action == "run"
    assert lab.found.root == root and lab.deployment().root == root
    for want in ("target     audit", "catalog    ai_cat", "prefix     labnb", "[wh9]", root):
        assert want in out, (want, out)
    assert w.created == []                                   # no widget at all
    assert "account" not in out                              # the audit target needs no account ID


def test_nb_detect_lab_own_warehouse_choice_b():
    w = World()
    w.config_account = ACC
    w.deploy("lab", wh="whown", own=True)
    lab, out = _detect(w, choice="created", existing_id="")
    assert lab.cfg.target == "lab" and lab.cfg.warehouse_id == "whown" and lab.cfg.account_id == ACC
    assert "the lab's own warehouse" in out and "the workspace client configuration" in out
    assert [k for _, k in w.created] == ["manual_app_ids", "manual_groups"]   # optional lab-only fallback


def test_nb_detect_both_targets_asks_for_target_only_then():
    w = World()
    w.deploy("audit")
    w.deploy("lab", catalog="cat", prefix="pfx")
    msg = _stops(lambda: _detect(w))
    assert "Both targets are deployed" in msg and "'target' widget" in msg
    assert w.created == [("dropdown", "target")] and w.widgets["target"] == R.NO_CHOICE
    w.widgets["target"] = "audit"
    lab, out = _detect(w)
    assert lab.cfg.target == "audit" and "chosen in the target widget" in out
    assert raises(lambda: R.choose_deployment(R.detect_deployments(USER, w.read, lambda j: w.jobs.get(str(j))),
                                              "other"))


def test_nb_detect_mismatch_with_databricks_yml_says_redeploy():
    w = World()
    w.deploy("audit", catalog="cat", prefix="pfx", wh="wh1")
    for gf, why in (({"prefix": "other"}, "prefix: databricks.yml says 'other'"),
                    ({"catalog": "main"}, "catalog: databricks.yml says 'main'"),
                    ({"existing_id": "wh2"}, "warehouse/existing.yml says 'wh2'"),
                    ({"existing_id": ""}, "(no ID)"),
                    ({"choice": None}, "enables no warehouse choice"),
                    ({"choice": "both"}, "both warehouse choices"),
                    ({"choice": "created"}, "the deployment uses the existing warehouse wh1")):
        msg = _stops(lambda: _detect(w, **gf))
        assert "doesn't match" in msg and "Redeploy" in msg and why in msg, (gf, msg)
    # a target-level override in databricks.yml counts, as in the bundle itself
    msg = _stops(lambda: _detect(w, target_vars={"audit": {"variables": {"prefix": "zz"}}}))
    assert "prefix: databricks.yml says 'zz'" in msg
    # UNINSTALL still removes the deployment as deployed, and says so
    lab, out = _detect(w, purpose="uninstall", prefix="other")
    assert lab.cfg.prefix == "pfx" and lab.cfg.action == "uninstall" and "databricks.yml has changed" in out
    # and the lab's own warehouse vs an existing one
    w2 = World()
    w2.deploy("audit", wh="whown", own=True)
    assert "the deployment uses the lab's own warehouse whown" in _stops(lambda: _detect(w2, existing_id="whown"))


def test_nb_detect_inconsistent_or_partial_deployment():
    w = World()
    root = w.deploy("audit")
    w.jobs.pop("11")                                         # the audit job is gone: a partly removed deployment
    assert "is gone" in _stops(lambda: _detect(w))
    lab, out = _detect(w, purpose="uninstall")               # UNINSTALL may still finish it
    assert lab.cfg.full_schema == "cat.pfx_genai_audit" and "uninstall removes what is left" in out
    w = World()
    w.deploy("audit", mode="lab")
    assert "suite" in _stops(lambda: _detect(w))
    w = World()
    w.files[R.bundle_root(USER, "audit") + "/state/resources.json"] = "{not json"
    assert "not valid JSON" in _stops(lambda: _detect(w))
    assert "for the lab target" in _stops(lambda: _detect(_audit_world(), purpose="evidence"))
    assert root.startswith("/Workspace/Users/someone/.bundle/genai-governance-lab/")


def _audit_world():
    w = World()
    w.deploy("audit")
    return w


def test_nb_found_from_state_is_pure_and_strict():
    st = R.parse_bundle_state(json.loads(_state("audit", "c", "p1")))
    f = R.found_from_state("audit", "/r", st, _job(11, "audit", "c", "p1", "w7"))
    assert (f.catalog, f.prefix, f.warehouse_id, f.problem) == ("c", "p1", "w7", "")
    assert "no lab schema" in R.found_from_state("audit", "/r", {"schemas": {}}, None).problem
    bad = R.parse_bundle_state(json.loads(_state("audit", "c", "p1")))
    bad["schemas"]["lab"] = "c.p1_genai_lab"
    assert "no lab schema" in R.found_from_state("audit", "/r", bad, None).problem
    assert "runs for c.other" in R.found_from_state("audit", "/r", st, _job(11, "audit", "c", "other")).problem
    assert "no warehouse_id" in R.found_from_state("audit", "/r", st, _job(11, "audit", "c", "p1", "")).problem
    assert "invalid" in R.found_from_state("audit", "/r", st, _job(11, "audit", "c", "p1", "w;x")).problem


# ---------------------------------------------------------------------------------------------- account ID
def test_nb_account_id_inference_chain():
    rec = R.seal({"binding": f"{ACC}|42|lab|/r|cat.s|p|p"})
    assert R.infer_account_id(ACC, None, lambda: []) == (ACC, "the workspace client configuration")
    assert R.infer_account_id("", rec, lambda: []) == (ACC, "the identity store record of an earlier run")
    tampered = rec.replace("42", "43")
    assert R.infer_account_id("", tampered, lambda: [{"account_id": ACC}])[1] == "system.access.workspaces_latest"
    assert R.infer_account_id("", None, lambda: [{"account_id": ACC}, {"account_id": ACC}])[0] == ACC
    two = ACC[:-1] + "6"
    assert R.infer_account_id("", None, lambda: [{"account_id": ACC}, {"account_id": two}])[0] == ""
    v, why = R.infer_account_id("not-a-uuid", None, lambda: (_ for _ in ()).throw(PermissionError("denied")))
    assert v == "" and "denied" in why
    assert R.account_from_record(R.seal({"binding": "audit-only|42"})) == ""


def test_nb_account_id_widget_only_when_it_cant_be_inferred():
    w = World()
    w.deploy("lab")
    msg = _stops(lambda: _detect(w))
    assert "account_id widget" in msg and "Account console" in msg
    assert ("text", "account_id") in w.created
    w.widgets["account_id"] = ACC
    lab, out = _detect(w)
    assert lab.cfg.account_id == ACC and "from the account_id widget" in out
    w = World()
    w.deploy("lab")
    w.account_rows = [{"account_id": ACC}]                  # system.access.workspaces_latest readable
    lab, out = _detect(w)
    assert lab.cfg.account_id == ACC and ("text", "account_id") not in w.created
    w = World()
    root = w.deploy("lab")
    w.files[f"{root}/runner/identity_store.json"] = R.seal({"binding": f"{ACC}|42|lab|{root}|cat.pfx_genai_lab"})
    lab, out = _detect(w)
    assert lab.cfg.account_id == ACC and "earlier run" in out


# ---------------------------------------------------------------------------------------------- notebook files
def _cells(nb: str) -> list:
    """The code cells of a Databricks source notebook (markdown and %pip cells dropped)."""
    text = open(os.path.join(REPO, nb)).read()
    assert text.startswith("# Databricks notebook source\n"), nb
    out = []
    for c in text.split("# COMMAND ----------")[1:]:
        c = c.strip()
        if c and not c.startswith("# MAGIC"):
            out.append(c)
    return out


CONFIRM_CELL = 'dbutils.widgets.dropdown("confirm", "false", ["false", "true"], "confirm: true = remove what the plan cell shows")'


def test_nb_notebooks_have_no_action_or_target_widget_and_only_uninstall_has_confirm():
    for nb in NOTEBOOKS:
        text = open(os.path.join(REPO, nb)).read()
        for gone in ("action", "confirm=yes", "WIDGETS", "ACTIONS", "CONFIRM ="):
            assert gone not in text, (nb, gone)                # no action widget, no CONFIRM-edit mechanism left
        assert 'purpose="' in text and "steps.detect(" in text, nb
        if nb != "UNINSTALL.py":
            assert "widgets." not in text, nb                  # RUN and EVIDENCE: no widget of their own
    # UNINSTALL: exactly one widget call, in its first code cell: the confirm dropdown, default false
    text = open(os.path.join(REPO, "UNINSTALL.py")).read()
    assert text.count("dbutils.widgets.") == 1 and _cells("UNINSTALL.py")[0].splitlines()[-1] == CONFIRM_CELL
    assert (S.CONFIRM_WIDGET, S.CONFIRM_CHOICES, S.CONFIRM_LABEL) == (
        "confirm", ("false", "true"), "confirm: true = remove what the plan cell shows")      # the same widget
    assert S.CONFIRM_CHOICES[0] == "false"                     # the default
    src = open(os.path.join(REPO, "src", "lib", "notebook_steps.py")).read()
    made = re.findall(r"dbutils\.widgets\.(text|dropdown)\(\s*([A-Z_]+|k)", src)
    assert sorted(made) == [("dropdown", "CONFIRM_WIDGET"), ("dropdown", "TARGET_WIDGET"), ("text", "ACCOUNT_WIDGET"),
                            ("text", "k")], made
    assert S.MANUAL_WIDGETS == ("manual_app_ids", "manual_groups") and S.TARGET_WIDGET == "target"
    # the step order of each notebook
    order = {"RUN.py": ["steps.detect(", "steps.preflight(", "steps.run(", "steps.results(", "exit"],
             "UNINSTALL.py": ['dbutils.widgets.dropdown("confirm"', "steps.detect(", "steps.uninstall_plan(",
                              "steps.confirmed(dbutils)", "steps.confirm_widget(dbutils)", "exit"],
             "EVIDENCE.py": ["steps.detect(", "steps.evidence_check(", "steps.evidence(", "exit"]}
    for nb, want in order.items():
        cells = _cells(nb)
        pos = [next(i for i, c in enumerate(cells) if w in c) for w in want]
        assert pos == sorted(pos), (nb, pos)
    cell = next(c for c in _cells("UNINSTALL.py") if "steps.uninstall(" in c)
    assert cell == 'UNINSTALLED = steps.uninstall(lab, globals().get("PLAN"), steps.confirmed(dbutils), dbutils=dbutils)'
    assert "uninstall" not in " ".join(_cells("RUN.py")) and "evidence" not in " ".join(_cells("RUN.py"))


class _Exit(Exception):
    pass


class Widgets:
    """The notebook's widget panel: values survive Run all and restartPython; creating an existing widget keeps its
    value (as in a notebook); a removed widget can be created again (later cell) at its default. No setter."""

    def __init__(self):
        self.values, self.log = {}, []

    def dropdown(self, name, default, choices, label=""):
        assert default in choices
        self.log.append(("create", name))
        self.values.setdefault(name, default)

    def get(self, name):
        if name not in self.values:
            raise ValueError(f"InputWidgetNotDefined: {name}")
        return self.values[name]

    def remove(self, name):
        self.log.append(("remove", name))
        self.values.pop(name)


def _run_all(nb: str, lab, edit=None, widgets=None) -> dict:
    """Run all: every code cell of the notebook in order, like a notebook session; the detect cell gets `lab`.
    Stops at the first failing cell (as Run all does). Returns the session's globals."""
    steps = NS(**{k: getattr(S, k) for k in dir(S) if not k.startswith("__")})
    steps.detect = lambda *a, **k: lab
    exits = []
    g = {"dbutils": NS(library=NS(restartPython=lambda: None),
                       notebook=NS(exit=lambda v: (exits.append(v), (_ for _ in ()).throw(_Exit()))),
                       widgets=widgets if widgets is not None else Widgets(), entry_point=None),
         "spark": None, "display": lambda x: None, "__name__": "__nb__"}
    for c in _cells(nb):
        if c.startswith("# Setup"):
            g.update(ROOT=REPO, steps=steps, json=json, os=os, sys=sys)
            continue
        c = edit(c) if edit else c
        try:
            exec(compile(c, nb, "exec"), g)
        except _Exit:
            break
        except S.StepStop as e:
            g["_stopped"] = str(e)
            break
    g["_exits"] = exits
    return g


def _pf_runner(blockers=(), inventory="unsealed", sha="a" * 64):
    """A runner whose preflight is faked (the real one is tested elsewhere) but whose confirmation logic is real."""
    r, *_ = make(action="run", mode="audit")
    r._dep = R.Deployment(root=ROOT, state_dir=ROOT + "/state", target="audit", jobs={"lab_audit": "2"},
                          schemas={"lab": r.cfg.full_schema}, audit_mode="audit", warehouse_id="w1")
    st = {"blockers": list(blockers), "inventory": inventory, "sha": sha, "calls": [], "sealed": []}

    def preflight(echo=True):
        st["calls"].append(echo)
        rep = {"blockers": list(st["blockers"]), "rows": [(R.ST_RUN, "suite", "start")] +
               [(R.ST_STOP, i, d) for _, i, d in st["blockers"]], "inventory": st["inventory"],
               "proposed_inventory_sha": st["sha"], "root": ROOT, "resume": None, "personas": None}
        if echo:
            rep["token"] = r.issue_token("preflight", rep)
        return rep

    class Sealed(Exception):
        pass

    def reseal(dep, why, confirmed_sha=None, by_install=False):
        st["sealed"].append(confirmed_sha)
        raise Sealed()                                        # stop the run right after the first change
    r.preflight, r.reseal_inventory = preflight, reseal
    r.require_deployed_files = lambda *a, **k: None
    r.generation = lambda dep, create=False: "gen-20260101T000000Z-00000000"
    r.found = R.Found(target="audit", root=ROOT, catalog="cat", prefix="labtest", warehouse_id="w1")
    return r, st, Sealed


def test_nb_run_all_refuses_run_after_stop_rows():
    r, st, _ = _pf_runner(blockers=[(R.ST_STOP, "workspace admin", "not an admin")])
    g = _run_all("RUN.py", r)
    assert "PREFLIGHT" in g and "STOP rows" in g["_stopped"] and "workspace admin" in g["_stopped"]
    assert st["calls"] == [True] and not st["sealed"]         # never re-checked, nothing sealed or run
    assert "SUITE" not in g and "RESULTS" not in g and not g["_exits"]
    # also directly: the runner refuses a shown preflight with STOP rows
    assert "STOP rows" in raises(lambda: r.run(shown=g["PREFLIGHT"]))


def test_nb_run_binds_to_the_checksum_the_preflight_cell_showed():
    r, st, Sealed = _pf_runner()
    try:
        _run_all("RUN.py", r)
        raise AssertionError("the run cell should have reached the seal")
    except Sealed:
        pass
    assert st["calls"] == [True, False]                       # shown once, re-checked quietly by the run cell
    assert st["sealed"] == ["a" * 64]                         # exactly the checksum the preflight cell showed
    # the inventory changed between the preflight cell and the run cell: stop, nothing sealed
    r, st, _ = _pf_runner()
    shown = S.preflight(r)
    st["sha"] = "b" * 64
    msg = _stops(lambda: S.run(r, shown))
    assert "has changed since" in msg and "preflight cell again" in msg and not st["sealed"]
    # single use: the same report can't confirm a second run
    assert "no preflight shown" in _stops(lambda: S.run(r, shown))
    # a report from another session (another runner), a hand-made one, or none at all
    r2, st2, _ = _pf_runner()
    for fake in (shown, {"blockers": [], "token": "0" * 32}, {"blockers": []}, "yes"):
        assert "no preflight shown" in _stops(lambda: S.run(r2, fake)), fake
    assert "preflight cell first" in _stops(lambda: S.run(r2, None))
    assert not st2["sealed"] and st2["calls"] == []
    # the shell path is unchanged: preflight, then the prompt
    r3, st3, _ = _pf_runner()
    r3.confirm = lambda text: False
    assert "not confirmed" in raises(lambda: r3.run(), R.NotConfirmed) and st3["calls"] == [True]


def _plan_runner():
    r, *_ = make(action="uninstall", mode="audit")
    st = {"applied": [], "sealed": [], "resources": [("job", "2"), ("bundle_folder", ROOT)], "sha": None}

    def teardown(apply):
        if apply:
            st["applied"].append(True)
            return {"export": "x", "phases": {}}
        rep = {"apply": False, "generation": "gen-1", "bundle_resources": list(st["resources"])}
        if st["sha"]:
            rep["proposed_inventory_sha"] = st["sha"]
        rep["token"] = r.issue_token("uninstall plan", rep)
        return rep
    r.teardown = teardown
    r._teardown_context = lambda apply: (r._dep, None, "gen-1")
    r.bundle_resources = lambda dep, rec: list(st["resources"])
    r.generation_record = lambda dep: {}
    r.proposed_inventory = lambda dep: {"sha256": st["sha"]}
    r.reseal_inventory = lambda dep, why, confirmed_sha=None, by_install=False: st["sealed"].append(confirmed_sha)
    r.found = R.Found(target="audit", root=ROOT, catalog="cat", prefix="labtest", warehouse_id="w1")
    return r, st


def test_nb_uninstall_cell_refuses_without_confirm():
    r, st = _plan_runner()
    logs = []
    r.log = logs.append
    panel = Widgets()
    g = _run_all("UNINSTALL.py", r, widgets=panel)            # Run all, the confirm widget at its default
    assert panel.values == {"confirm": "false"} and g["UNINSTALLED"] == {"removed": False} and not st["applied"]
    assert any("NOT CONFIRMED: nothing was removed" in str(x) and "bundle_folder" in str(x) for x in logs)
    assert json.loads(g["_exits"][0])["uninstall"] == {"removed": False}
    assert ("remove", "confirm") not in panel.log              # nothing removed: the widget isn't touched either
    for not_true in (None, "True", 1, "yes"):                 # only the literal True removes
        assert S.uninstall(r, g["PLAN"], not_true) == {"removed": False}
    for value in ("TRUE", "yes", "1", ""):                    # the widget confirms only with exactly "true"
        assert S.confirmed(NS(widgets=NS(get=lambda n, v=value: v))) is False
    assert S.confirmed(NS(widgets=NS(get=lambda n: (_ for _ in ()).throw(ValueError(n))))) is False   # no widget
    assert not st["applied"]


def test_nb_uninstall_with_confirm_true_removes_and_resets_the_widget():
    r, st = _plan_runner()
    panel = Widgets()
    _run_all("UNINSTALL.py", r, widgets=panel)                # a first Run all creates the widget at false
    panel.values["confirm"] = "true"                          # the user selects true in the widget panel
    g = _run_all("UNINSTALL.py", r, widgets=panel)            # Run all again (or the cell re-runs on the change)
    assert g["UNINSTALLED"]["removed"] is True and st["applied"] == [True] and g["UNINSTALLED"]["confirm_reset"]
    # reset: the uninstall cell removed the widget, the next cell re-created it at its default
    assert panel.values == {"confirm": "false"} and panel.log[-2:] == [("remove", "confirm"), ("create", "confirm")]
    _run_all("UNINSTALL.py", r, widgets=panel)                # the next Run all only shows the plan again
    assert st["applied"] == [True]
    # a run where the widget can't be removed (e.g. a job run): the uninstall is done, the report says so
    logs = []
    r.log = logs.append
    stuck = NS(get=lambda n: "true", remove=lambda n: (_ for _ in ()).throw(RuntimeError("not supported")),
               dropdown=lambda *a: None)
    out = S.uninstall(r, S.uninstall_plan(r), S.confirmed(NS(widgets=stuck)), dbutils=NS(widgets=stuck))
    assert out["removed"] is True and out["confirm_reset"] is False and any("set it back to false" in x for x in logs)


def test_nb_uninstall_widget_true_still_needs_this_sessions_plan():
    r, st = _plan_runner()
    panel = Widgets()
    panel.values["confirm"] = "true"                          # already true when the notebook is opened
    # without the plan cell: refused (the plan cell is what the removal is bound to)
    g = _run_all("UNINSTALL.py", r, widgets=panel, edit=lambda c: "" if "steps.uninstall_plan(" in c else c)
    assert "plan cell first" in g["_stopped"] and not st["applied"]
    # a plan of another session (another runner) or a hand-made one: refused
    other, _ = _plan_runner()
    assert "no uninstall plan shown" in _stops(lambda: S.uninstall(r, S.uninstall_plan(other), True))
    assert "no uninstall plan shown" in _stops(lambda: S.uninstall(r, {"token": "x" * 32}, True))
    # the deployment changed after the plan cell: stops, nothing removed
    plan = S.uninstall_plan(r)
    st["resources"].insert(0, ("job", "99"))
    assert "has changed since" in _stops(lambda: S.uninstall(r, plan, S.confirmed(NS(widgets=panel))))
    assert not st["applied"] and panel.values["confirm"] == "true"   # not reset: nothing was uninstalled


def test_nb_uninstall_removes_only_what_the_plan_cell_showed():
    r, st = _plan_runner()
    st["sha"] = "c" * 64
    plan = S.uninstall_plan(r)
    st["resources"].insert(0, ("job", "99"))                  # the deployment changed after the plan cell
    msg = _stops(lambda: S.uninstall(r, plan, True))
    assert "has changed since" in msg and "plan cell again" in msg and not st["applied"] and not st["sealed"]
    plan = S.uninstall_plan(r)
    assert S.uninstall(r, plan, True)["removed"] is True and st["sealed"] == ["c" * 64] and st["applied"] == [True]
    assert "no uninstall plan shown" in _stops(lambda: S.uninstall(r, plan, True))      # single use
    assert "plan cell first" in _stops(lambda: S.uninstall(r, None, True))
    assert st["applied"] == [True]


def test_nb_evidence_runs_only_the_checked_suite():
    r, *_ = make(action="evidence", mode="demo")
    st = {"suite": "s1", "jobs": []}

    def check(echo=True):
        rep = {"suite": st["suite"], "job": "x_evidence", "sealed_table_ids": "{}", "personas": "a,b,c", "root": ROOT}
        if echo:
            rep["token"] = r.issue_token("evidence check", rep)
        return rep
    r.evidence_check = check
    r.run_job = lambda key, params: (st["jobs"].append(params), {"state": "SUCCESS", "url": "u"})[1]
    r.results = lambda dep=None, suite=None: {"rows": [], "suite": st["suite"]}
    shown = S.evidence_check(r)
    st["suite"] = "s2"                                        # a newer suite finished in between
    assert "has changed since" in _stops(lambda: S.evidence(r, shown)) and not st["jobs"]
    shown = S.evidence_check(r)
    assert S.evidence(r, shown) == {"suite": "s2"}
    assert st["jobs"][0]["evidence_run_id"] == "s2" and st["jobs"][0]["persona_apps"] == "a,b,c"
    assert "no evidence check shown" in _stops(lambda: S.evidence(r, shown))


def test_nb_docs_describe_the_step_notebooks():
    readme = open(os.path.join(REPO, "README.md")).read()
    setup = open(os.path.join(REPO, "docs", "workspace-setup.md")).read()
    for doc in (readme, setup):
        assert "UNINSTALL" in doc and "EVIDENCE" in doc and "`confirm`" in doc and "`false`" in doc
        assert "action=" not in doc and "confirm=yes" not in doc and "CONFIRM" not in doc
    flat = " ".join(setup.replace("**", "").split())
    assert "Run Accessed Commands" in flat and "Set it back to `false` afterwards" in flat


# ---------------------------------------------------------------------------------------------- bound deployment root
OTHER = "another-user"


def test_nb_partial_state_never_selects_another_users_deployment():
    """The review's reproduction: this user's state references a deleted audit job, another user has a matching
    deployment (same catalog, prefix, job name). UNINSTALL must stop; nothing of the other root is listed or deleted."""
    w = World()
    mine = w.deploy("audit")
    w.jobs.pop("11")                                         # this user's audit job is gone (partial state)
    other = w.deploy_other(OTHER, "audit")
    msg = _stops(lambda: _detect(w, purpose="uninstall"))
    assert other in msg and mine in msg and "manual review" in msg and not w.deleted
    # the runner on its own, bound to this user's root: plan, apply, preflight and evidence all stop
    cfg = R.parse_config({"action": "uninstall", "target": "audit", "catalog": "cat", "prefix": "pfx"})
    r = R.Runner(w.client(), None, cfg, log=lambda *a: None, read_text=w.read_text, tables=NS(), sql=NS(),
                 bound_root=mine)
    for act in (lambda: r.teardown(apply=False), lambda: r.uninstall(), lambda: r.deployment()):
        assert other in raises(act) and not w.deleted
    assert r._dep is None                                   # never even cached
    # the shell default (no recorded root) is this user's own bundle root: the same refusal
    r2 = R.Runner(w.client(), None, cfg, log=lambda *a: None, read_text=w.read_text, tables=NS(), sql=NS())
    assert r2.bound_root() == mine and other in raises(r2.deployment) and not w.deleted
    # before the fix the workspace-wide search chose it; it still exists there, unbound:
    assert R.find_deployment(w.client(), cfg, w.read_text, other).root == other


def test_nb_teardown_refuses_resources_of_another_root():
    w = World()
    mine = w.deploy("audit")
    w.deploy_other(OTHER, "audit")
    w.jobs.pop("77")                                        # only this user's deployment is discoverable
    cfg = R.parse_config({"action": "uninstall", "target": "audit", "catalog": "cat", "prefix": "pfx"})
    r = R.Runner(w.client(), None, cfg, log=lambda *a: None, read_text=w.read_text, tables=NS(), sql=NS(),
                 bound_root=mine)
    assert r.deployment().root == mine
    w.jobs["77"] = _job("77", "audit", user=OTHER)          # a job of the other root slipped into the list
    assert "isn't in the bundle state" in raises(lambda: r._destroy("job", "77", {}, None)) and not w.deleted
    r._dep.jobs["lab_x"] = "78"                             # in this root's state, but not a bundle job at all
    r._td_sealed = fixture_inventory(r._dep)                # ... and even sealed: the root check decides
    w.jobs["78"] = NS(job_id=78, settings=NS(deployment=None, tasks=[]))
    assert "not a bundle job" in raises(lambda: r._destroy("job", "78", {}, None)) and not w.deleted
    r._dep.jobs["lab_y"] = "77"                             # in this root's state, deployed from the other root
    r._td_sealed = fixture_inventory(r._dep)
    assert R.bundle_root(OTHER, "audit") in raises(lambda: r._destroy("job", "77", {}, None)) and not w.deleted
    del r._dep.jobs["lab_x"], r._dep.jobs["lab_y"]
    r._td_sealed = fixture_inventory(r._dep)
    assert "not the deployment root" in raises(lambda: r._destroy("bundle_folder", R.bundle_root(OTHER, "audit"),
                                                                   {}, None))
    r._destroy("job", "11", {}, None)                       # its own job: deleted
    assert w.deleted == [11]


def _resume_runner(foreign_job=False):
    r, w, *_ = make(action="uninstall")
    dep = r._dep
    r._dep = None
    jobs = {}
    if foreign_job:                                          # another root's deployment matches by name and schema
        other = R.bundle_root(OTHER, "lab")
        jobs["9"] = NS(job_id=9, settings=NS(deployment=NS(kind="BUNDLE", metadata_file_path=other +
                                                           "/state/metadata.json"), tasks=[], parameters=[]))
        r.read_text = lambda p: json.dumps({"state": {"resources.jobs.lab_audit": {"__id__": "9"},
                                                      "resources.schemas.lab": {"__id__": r.cfg.full_schema}}}) \
            if p == other + "/state/resources.json" else (_ for _ in ()).throw(FileNotFoundError(p))
    w.jobs = NS(list=lambda name=None: [NS(job_id=int(k)) for k in jobs], get=lambda j: jobs[str(j)])
    r._newer_generation = lambda cp: None
    gen = "gen-20260101T000000Z-00000000"

    def cp_for(root):
        d = {**dep.as_dict(), "root": root}
        return {"deployment": d, "generation": gen, "complete": False,
                "binding": R.make_binding(r.account_id(), "42", d["target"], root, r.cfg, dep.mode)}
    return r, cp_for


def test_nb_checkpoint_recovery_is_bound_to_the_root():
    # a matching deployment at another root: Stop, so checkpoint recovery never starts
    r, cp_for = _resume_runner(foreign_job=True)
    r.home_checkpoints = lambda: (_ for _ in ()).throw(AssertionError("checkpoint recovery must not start"))
    msg = raises(lambda: r._teardown_context(apply=True))
    assert R.bundle_root(OTHER, "lab") in msg and "manual review" in msg and r._dep is None
    # no deployment anywhere, only a checkpoint of another root: not resumed
    r, cp_for = _resume_runner()
    r.home_checkpoints = lambda: [("home/cp-other.json", cp_for(R.bundle_root(OTHER, "lab")))]
    msg = raises(lambda: r._teardown_context(apply=True))
    assert "only for other deployment roots" in msg and r._dep is None and not r._resumed
    # the normal partial uninstall of this root's own deployment still resumes from its checkpoint
    r, cp_for = _resume_runner()
    r.home_checkpoints = lambda: [("home/cp-other.json", cp_for(R.bundle_root(OTHER, "lab"))),
                                  ("home/cp-mine.json", cp_for(ROOT))]
    dep, cp, gen = r._teardown_context(apply=True)
    assert dep.root == ROOT and r._resumed and gen == cp["generation"] and r.deployment().root == ROOT


def test_nb_partial_own_deployment_uninstall_still_detects():
    w = World()
    mine = w.deploy("audit")
    w.jobs.pop("11")                                        # interrupted uninstall, no other deployment anywhere
    lab, out = _detect(w, purpose="uninstall")
    assert lab.bound_root() == mine and "uninstall removes what is left" in out and not w.deleted
    assert isinstance(_raises_any(lab.deployment), R.NoDeployment)   # only a checkpoint of this root may resume


def _raises_any(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return e
    raise AssertionError("expected an exception")


def test_nb_shell_records_and_binds_the_install_root():
    import lab_cli as CLI
    src = open(os.path.join(REPO, "src", "lib", "lab_cli.py")).read()
    assert 's["root"] = bundle_root(me.user_name, target)' in src
    assert src.count("bound_root=") == 3 and 'bound_root=s.get("root") or None' in src
    args = CLI.parse_args(["run"])
    assert CLI.merged_settings(args, {"catalog": "c", "root": "/Workspace/Users/u/.bundle/x/lab"})["root"] == \
        "/Workspace/Users/u/.bundle/x/lab"


# ---------------------------------------------------------------------------------------------- every job write is proven
class _Jobs:
    """jobs API fake that records every write; jobs by ID with their deployment root."""

    def __init__(self, roots: dict, schedule: bool = False):
        self.roots, self.writes = roots, []
        self.schedule = schedule

    def get(self, jid):
        jid = str(jid)
        if jid not in self.roots:
            raise NotFound(f"job {jid} does not exist")
        root = self.roots[jid]
        return NS(job_id=int(jid), run_as_user_name=None, settings=NS(
            deployment=NS(kind="BUNDLE", metadata_file_path=root + "/state/metadata.json") if root else None,
            schedule=NS(quartz_cron_expression="c") if self.schedule else None, parameters=[],
            tasks=[NS(task_key="t", notebook_task=NS(notebook_path=f"{ROOT}/files/nb_{jid}", base_parameters={}))]))

    def __getattr__(self, op):
        if op in R.JOB_WRITES:
            return lambda *a, **k: self.writes.append((op, a, k))
        raise AttributeError(op)


def _foreign_evidence_runner(action="uninstall"):
    """A lab deployment at ROOT whose bundle state names, as lab_evidence, a job deployed from another root."""
    r, w, *_ = make(action=action)
    r._dep.jobs["lab_evidence"] = "8"
    jobs = _Jobs({**{v: ROOT for k, v in r._dep.jobs.items() if k != "lab_evidence"},
                  "8": R.bundle_root(OTHER, "lab")}, schedule=True)
    w.jobs = jobs
    return r, jobs


def test_nb_foreign_evidence_job_stops_uninstall_before_any_change():
    r, jobs = _foreign_evidence_runner()
    other = R.bundle_root(OTHER, "lab")
    for act in (lambda: r.teardown(apply=False), lambda: r.teardown(apply=True), lambda: r.uninstall()):
        assert other in raises(act)
        assert jobs.writes == []                          # no update (schedule), run_now or delete recorded
    assert other in raises(lambda: r.unschedule_evidence(r._dep)) and jobs.writes == []


def test_nb_foreign_job_in_the_run_path_stops_before_run_now_or_update():
    r, jobs = _foreign_evidence_runner(action="run")
    other = R.bundle_root(OTHER, "lab")
    r.require_deployed_files = lambda *a, **k: None
    r.reseal_inventory = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must stop before the seal"))
    r.confirm = lambda text: True
    assert other in raises(lambda: r.run()) and jobs.writes == []
    assert other in raises(lambda: r.run_job("lab_evidence", {})) and jobs.writes == []
    assert other in raises(lambda: R.Runner.schedule_evidence(r, r._dep, "s1", {"apps": {p: "a" for p in R.PERSONAS}},
                                                                    "{}", [])) and jobs.writes == []
    persona = r._dep.jobs["lab_persona_clinician"]
    jobs.roots[persona] = other                           # a persona job of the other root: run_as never set
    assert other in raises(lambda: r.ensure_run_as(int(persona), "1" * 8 + "-1111-1111-1111-" + "1" * 12,
                                                  "clinician")) and jobs.writes == []
    assert other in raises(lambda: r.evidence()) and jobs.writes == []


def test_nb_own_jobs_still_work():
    r, w, *_ = make(action="uninstall")
    jobs = _Jobs({v: ROOT for v in r._dep.jobs.values()}, schedule=True)
    w.jobs = jobs
    r._dep.jobs["lab_evidence"] = "8"
    jobs.roots["8"] = ROOT
    r.require_own_jobs(r._dep)
    jobs.schedule = True
    seen = {"n": 0}
    orig = jobs.get

    def get(jid):                                         # the schedule reads back as removed after the update
        j = orig(jid)
        if jobs.writes:
            j.settings.schedule = None
        return j
    jobs.get = get
    assert r.unschedule_evidence(r._dep) == "schedule removed (verified)"
    assert jobs.writes[0][0] == "update" and jobs.writes[0][2]["job_id"] == 8
    app = "1" * 8 + "-1111-1111-1111-" + "1" * 12
    persona = r._dep.jobs["lab_persona_clinician"]
    jobs.get = lambda jid: NS(**{**vars(orig(jid)), "run_as_user_name": app if len(jobs.writes) > 1 else None})
    assert r.ensure_run_as(int(persona), app, "clinician") == "bound"
    assert jobs.writes[1][0] == "update" and jobs.writes[1][2]["job_id"] == int(persona)
    jobs.get = orig
    r._delete = lambda fn, get, what: fn()
    r._gone = lambda fn, what: seen.__setitem__("n", seen["n"] + 1)
    r._destroy("job", persona, {}, None)
    assert jobs.writes[2] == ("delete", (), {"job_id": int(persona)}) and seen["n"] == 1


def test_nb_every_job_write_goes_through_own_job():
    """Grep-style: every jobs.update / reset / run_now / delete / submit call in the runner is inside job_write, and
    every job_write call site and job permission change is preceded by the root proof."""
    import ast
    src = open(os.path.join(REPO, "src", "lib", "runner.py")).read()
    tree = ast.parse(src)
    owner = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                owner.setdefault(id(node), fn.name)
    writes, perm_calls = [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            f = node.func
            base = f.value
            if f.attr in R.JOB_WRITES and isinstance(base, ast.Attribute) and base.attr == "jobs":
                writes.append((node.lineno, owner.get(id(node))))
            if f.attr in ("set", "update") and isinstance(base, ast.Attribute) and base.attr == "permissions":
                perm_calls.append((node.lineno, owner.get(id(node))))
    assert writes == [], f"direct job writes outside job_write: {writes}"
    assert "return getattr(self.w.jobs, op)(job_id=int(job_id), **kw)" in src
    body = src.split("    def job_write(", 1)[1].split("\n    def ", 1)[0]
    assert body.index("self.own_job(job_id)") < body.index("getattr(self.w.jobs, op)")
    assert not re.search(r"\.jobs\.(update|reset|run_now|delete|submit|set_permissions|update_permissions)\(", src)
    # job ACLs: none are changed today; the ACL helpers prove a 'jobs' object before any change
    for fn in ("grant_source_read", "_remove_acl_entry"):
        body = src.split(f"    def {fn}(", 1)[1].split("\n    def ", 1)[0]
        assert 'if otype == "jobs":\n            self.own_job(oid)' in body, fn
    assert {f for _, f in perm_calls} <= {"grant_warehouse_use", "grant_source_read", "_remove_acl_entry"}, perm_calls
    assert R.JOB_WRITES == ("update", "reset", "run_now", "delete", "submit")
    for other in ("lab_cli.py", "notebook_steps.py", "checks.py"):     # no other module writes to a job at all
        text = open(os.path.join(REPO, "src", "lib", other)).read()
        assert not re.search(r"\.jobs\.(update|reset|run_now|delete|submit|set_permissions|update_permissions)\(",
                             text), other
    assert issubclass(R.ForeignJob, R.Stop)
