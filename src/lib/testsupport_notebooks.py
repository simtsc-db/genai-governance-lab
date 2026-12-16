"""Shared test support (not a test module): the Git-folder notebook fakes (a workspace with 0, 1 or 2 deployments of
the bundle, a Git folder copy, notebook_steps.detect against them) used by test_notebooks.py and test_run_modes.py.
Named testsupport_* so test discovery never collects it; the suite entry point is python3 src/lib/test_checks.py."""
import functools
import json
import os
import sys
import tempfile
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import notebook_steps as S  # noqa: E402
import runner as R  # noqa: E402
from testsupport_fakes import NotFound  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
USER = "someone"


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
        parameters=[NS(name="warehouse_id", default=wh), NS(name="display_timezone", default="Asia/Singapore")]))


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
