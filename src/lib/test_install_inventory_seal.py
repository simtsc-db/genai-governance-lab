"""Tests for the simple install's sealed inventory: the deployment record, the first seal, reseal after a
redeploy (bound to the confirmed checksum), and how the bundle source is classified (Git folder, local checkout).
Split from test_simple_install.py; shared fixture builders live in testsupport_install.py.
Run through: python3 src/lib/test_checks.py (no Databricks needed; tests that need databricks-sdk are reported as
skipped when it isn't installed)."""
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner as R  # noqa: E402
import lab_cli as CLI  # noqa: E402
from testsupport_fakes import ACCOUNT, ROOT, NotFound, make, raises  # noqa: E402
from testsupport_install import (DASH, DEPLOY_DOC, IDENT, RECORDED, WS_ROOT, _exc, _folder, _preflight_runner, _wh,  # noqa: E402
                                 first_seal)


def _inv(doc, r):
    """The live inventory of deployment record `doc` with the fixture deployment's bundle resources (its state)."""
    return R.inventory_from(doc, {k: getattr(r._dep, k, None) or {} for k in R.INVENTORY_KINDS})


# ---------------------------------------------------------------------------------------------- dashboard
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


# ---------------------------------------------------------------------------------------------- review fixes
def test_si_deployed_objects_come_from_the_bundle_record():
    assert RECORDED["files/src/notebooks/20_audit_settings"] == "NOTEBOOK" and RECORDED["files/databricks.yml"] == "FILE"
    assert RECORDED["state/deployment.json"] == "FILE" and "state/unowned.txt" not in RECORDED
    assert R.deployed_objects(None) == {} and R.deployed_objects({"files": []}) == {}      # no deployment ID
    bad = R.deployed_objects({"id": "x", "files": [{"local_path": "../escape"}, {"local_path": "/abs"},
                                                   {"local_path": "a//b"}]})
    assert not [k for k in bad if k.startswith("files/")]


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
