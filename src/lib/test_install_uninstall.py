"""Tests for the simple install's uninstall: plan then confirmation, the bundle dashboard, and the deployment
folder (only proven recorded content is deleted, never recursively; record files last; checkpoints).
Split from test_simple_install.py; shared fixture builders live in testsupport_install.py.
Run through: python3 src/lib/test_checks.py (no Databricks needed; tests that need databricks-sdk are reported as
skipped when it isn't installed)."""
import json
import os
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner as R  # noqa: E402
from testsupport_fakes import ROOT, NotFound, make, raises  # noqa: E402
from testsupport_install import (DASH, DEPLOY_DOC, RECORDED, TITLE, WS_ROOT, _exc, _folder, _sealed_copy, first_seal)  # noqa: E402


# ---------------------------------------------------------------------------------------------- preflight, confirm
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


# ---------------------------------------------------------------------------------------------- review fixes
STATE_WITH_DASH = json.dumps({"state": {"resources.dashboards.lab_results": {"__id__": "d1"}}})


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


# ---------------------------------------------------------------------------------------------- first seal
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
