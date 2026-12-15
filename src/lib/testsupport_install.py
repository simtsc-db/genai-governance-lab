"""Shared test support (not a test module): the fixture builders of the simple-install tests (test_install*.py),
moved verbatim from test_simple_install.py. Named testsupport_* so test discovery never collects it; the suite entry
point is python3 src/lib/test_checks.py."""
import os
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner as R  # noqa: E402
from testsupport_fakes import ACCOUNT, ROOT, NotFound, make  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


def _needs_sdk():
    import importlib.util
    import unittest
    if importlib.util.find_spec("databricks") is None or importlib.util.find_spec("databricks.sdk") is None:
        raise unittest.SkipTest("databricks-sdk not installed")


def _sealed_copy(kinds: dict) -> dict:
    """A checkpoint's copy of a sealed inventory (previous-version format: dashboards / warehouses only), checksummed."""
    inv = {"deployment_id": "d", "seq": 1, "objects": {}, "dirs": [], **kinds}
    inv["sha256"] = R.inventory_sha(inv)
    return inv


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


# ---------------------------------------------------------------------------------------------- resume, schedule
IDENT = {"apps": {"clinician": "a1", "pii_reader": "a2", "outsider": "a3"}}


# ---------------------------------------------------------------------------------------------- preflight, confirm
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


def _exc(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return e
    raise AssertionError("expected an exception")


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


def first_seal(r):
    """The confirmed first seal: the checksum preflight showed, then the seal bound to it."""
    return r.reseal_inventory(r._dep, "first seal confirmed with run",
                              confirmed_sha=r.proposed_inventory(r._dep)["sha256"])
