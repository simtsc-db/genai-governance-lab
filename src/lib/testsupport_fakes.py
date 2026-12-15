"""Shared test support (not a test module): the runner fakes, structured SDK-like errors and fixture builders the
test modules use. No Databricks needed. Named testsupport_* so test discovery (pytest's test_*.py) never collects it;
the suite entry point is python3 src/lib/test_checks.py.

Every fake raises a class named like the SDK's errors (NotFound, PermissionDenied), because the runner treats only
STRUCTURED errors as evidence. Specialised race / denial fakes stay local to the test that needs them.
"""
import json
import os
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner as R  # noqa: E402
from checks import identity_marker  # noqa: E402

ACCOUNT = "0" * 8 + "-0000-0000-0000-" + "0" * 12
ROOT = "/Workspace/Users/someone/.bundle/b/workspace"
BUNDLE_DEP = NS(kind="BUNDLE", metadata_file_path=ROOT + "/state/metadata.json")   # a job deployed from ROOT


class NotFound(Exception):
    error_code = "NOT_FOUND"


class PermissionDenied(Exception):
    error_code = "PERMISSION_DENIED"


class FakeTables:
    """In-memory stand-in for runner.Tables (same methods)."""

    def __init__(self):
        self.t, self.ops, self.n = {}, [], 0

    def exists(self, full):
        return full in self.t

    def create(self, full, columns, comment, props):
        if full in self.t:
            raise RuntimeError("TABLE_ALREADY_EXISTS")
        self.n += 1
        cols = {c.split()[0]: c.split()[1].lower() for c in columns.split(", ")} if columns else {}
        self.t[full] = {"rows": [], "props": dict(props), "id": f"tid-{self.n}", "owner": "someone", "cols": cols}
        self.ops.append(("create", full))

    def columns(self, full):
        return dict(self.t[full].get("cols") or {})

    def add_columns(self, full, columns):
        for c in columns.split(", "):
            self.t[full].setdefault("cols", {})[c.split()[0].strip("`")] = c.split()[1].lower()
        self.ops.append(("add_columns", full))

    def props(self, full):
        return dict(self.t[full]["props"])

    def rows(self, full, where=None):
        return [dict(r) for r in self.t[full]["rows"] if all(r.get(k) == v for k, v in (where or {}).items())]

    def insert(self, full, row):
        self.t.setdefault(full, {"rows": [], "props": {}, "id": "ext", "owner": "someone"})["rows"].append(dict(row))
        self.ops.append(("insert", full))

    def update(self, full, where, values):
        for r in self.t[full]["rows"]:
            if all(r.get(k) == v for k, v in where.items()):
                r.update(values)
        self.ops.append(("update", full))

    def drop(self, full):
        self.t.pop(full)
        self.ops.append(("drop", full))


class FakeFS:
    def __init__(self):
        self.files = {}

    def read(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write(self, path, text):
        self.files[path] = text

    def list(self, folder):
        folder = folder.rstrip("/") + "/"
        return [p for p in self.files if p.startswith(folder) and "/" not in p[len(folder):]]


def _uc_get(tables, full):
    """Unity Catalog tables.get fake: a structured NotFound for a missing table."""
    if full not in tables.t:
        raise NotFound(f"TABLE_DOES_NOT_EXIST: {full}")
    return NS(table_id=tables.t[full]["id"], owner=tables.t[full]["owner"])


class _Cfg(R.Config):
    """Test config: the schema is pinned to lab_s (production derives <prefix>_genai_<target>)."""

    @property
    def schema(self):
        return "lab_s"


ACTION = {"teardown-apply": "uninstall", "teardown-plan": "uninstall-plan", "resume": "run", "personas": "run",
          "evidence": "run"}


def cfg_of(action="uninstall", mode="demo", **kw):
    c = R.parse_config({"action": ACTION.get(action, action), "target": {"demo": "lab"}.get(mode, mode),
                        "catalog": "cat", "prefix": "labtest", "warehouse_id": "w1", "account_id": ACCOUNT,
                        "confirm": "yes", **kw})
    return _Cfg(**{f: getattr(c, f) for f in R.Config.__dataclass_fields__})


def make(action="teardown-apply", mode="demo", api=None, tables=None, fs=None, jobs_offset=0, **kw):
    cfg = cfg_of(action, mode, **kw)
    tables = tables or FakeTables()
    calls = []

    def do(method, path, query=None, body=None):
        calls.append((method, path, query, body))
        if api:
            return api(method, path, query, body)
        return {}
    w = NS(config=NS(host="https://x"), api_client=NS(do=do), get_workspace_id=lambda: 42,
           current_user=NS(me=lambda: NS(user_name="someone", groups=[NS(display="admins")])),
           tables=NS(get=lambda full: _uc_get(tables, full)),
           workspace=NS(get_status=lambda path: NS(object_type="NOTEBOOK")),
           jobs=NS(get=lambda jid: NS(settings=NS(deployment=BUNDLE_DEP, tasks=[NS(task_key="t", notebook_task=NS(
               notebook_path=f"{ROOT}/files/src/notebooks/nb_{jid}", base_parameters={}))]))))
    fs = fs or FakeFS()

    def read(path):                     # the bundle state: the fixture deployment's, unless a test wrote its own
        if path == ROOT + "/state/resources.json" and path not in fs.files:
            return json.dumps(state_of(r._dep))
        return fs.read(path)
    r = R.Runner(w, spark=None, cfg=cfg, log=lambda *a: None, read_text=read, write_text=fs.write,
                 sleep=lambda s: None, tables=tables, list_dir=fs.list, bound_root=ROOT)
    # run-time discovery and the parts of `run` that talk to other services (tested separately)
    r._wh, r._endpoints = ("w1", "test warehouse"), {}
    r._trusted, r._owner_refusal = {"someone"}, None   # catalog owner verified (tested in test_simple_install)
    r.preflight = lambda: {"blockers": [], "personas": "bound", "rows": []}
    r.schedule_evidence = lambda *a, **k: None
    if cfg.action != "results":                 # the results tests use the real one
        r.results = lambda dep=None, suite=None: {}
    r._dep = R.Deployment(root=ROOT, state_dir=ROOT + "/state", target="lab",
                          jobs={k: str(i + jobs_offset) for k, i in (
                              ("lab_setup", 1), ("lab_audit", 2), ("lab_teardown", 3), ("lab_collect", 4),
                              ("lab_persona_clinician", 5), ("lab_persona_pii_reader", 6),
                              ("lab_persona_outsider", 7))},
                          schemas={"lab": "cat.lab_s", "lab_tools": "cat.lab_s_tools"},
                          model_services={"lab_chat": "cat.lab_s.labtest_chat"}, source_root=ROOT + "/files",
                          audit_mode="demo", warehouse_id="w1")
    seal_fixture(r)
    return r, w, tables, fs, calls


def state_of(dep) -> dict:
    """state/resources.json (direct engine) recording exactly the deployment's resources."""
    st = {}
    for kind in R.INVENTORY_KINDS:
        for k, v in sorted((getattr(dep, kind, None) or {}).items()) if dep else ():
            st[f"resources.{kind}.{k}"] = {"__id__": v}
    return {"state": st}


def fixture_inventory(dep) -> dict:
    """A sealed inventory (every kind) proving exactly the fixture deployment's resources."""
    inv = {"deployment_id": "fixture", "seq": 1, "objects": {}, "dirs": [], "kinds": list(R.INVENTORY_KINDS)}
    inv.update({k: dict(getattr(dep, k)) for k in R.INVENTORY_KINDS if getattr(dep, k, None)})
    inv["sha256"] = R.inventory_sha(inv)
    return inv


def seal_fixture(r):
    """Tests of other features don't build a sealed generation record: when the runner's own sealed inventory is
    absent or doesn't cover every kind (a hand-made one), the fixture seal of the current deployment proves it. The
    sealed-proof tests restore the real method (unseal_fixture)."""
    real = R.Runner.sealed_inventory

    def sealed(dep=None):
        v = real(r, dep)
        if v and set(R.covered_kinds(v)) == set(R.INVENTORY_KINDS):
            return v
        return fixture_inventory(dep or r._dep)
    r.sealed_inventory = sealed


def unseal_fixture(r):
    r.sealed_inventory = R.Runner.sealed_inventory.__get__(r)


def raises(fn, exc=R.Stop):
    try:
        fn()
    except exc as e:
        return str(e)
    raise AssertionError(f"expected {exc.__name__}")


def receipt(kind, role, name, scim_id, app="", proof=None):
    return {"kind": kind, "role": role, "display_name": name, "scim_id": str(scim_id), "application_id": app,
            "binding": "b", "state": "active", "note": "",
            "proof": json.dumps(proof or {"confirmed_absent_before": True, "marker": identity_marker(name)})}


# ---------------------------------------------------------------------------------------------- structured errors
class InvalidParameterValue(Exception):
    error_code = "INVALID_PARAMETER_VALUE"


class TemporarilyUnavailable(Exception):
    error_code = "TEMPORARILY_UNAVAILABLE"


class HTTPError(Exception):
    def __init__(self, status):
        super().__init__(f"{status} Client Error")
        self.response = NS(status_code=status)


class AnalysisException(Exception):
    def __init__(self, cls, msg):
        super().__init__(msg)
        self._cls = cls

    def getErrorClass(self):
        return self._cls


# ---------------------------------------------------------------------------------------------- table identity
class _IdSpark:
    """Fake Spark that allows in-place writes but rejects replacement of existing tables."""

    def __init__(self):
        import itertools
        self.t, self.sql_log, self._n = {}, [], itertools.count(1)

    def _name(self, sql):
        import re as _re
        return _re.search(r"(`[^`]+`\.`[^`]+`\.\w+)", sql).group(1)

    @staticmethod
    def _fields(columns):
        from types import SimpleNamespace as NS

        class _Type:
            def __init__(self, value):
                self.value = value.upper()

            def simpleString(self):
                return self.value.lower()

        return [NS(name=c.strip().split()[0].strip("`"), dataType=_Type(c.strip().split()[1]))
                for c in columns.split(",")]

    def sql(self, text, args=None):
        self.sql_log.append(" ".join(text.split()))
        if text.startswith("CREATE TABLE"):
            full = self._name(text)
            cols = text[text.index("(") + 1:text.rindex(")")]
            if full in self.t and "IF NOT EXISTS" not in text:
                raise RuntimeError("TABLE_ALREADY_EXISTS")
            self.t.setdefault(full, {"id": f"tid-{next(self._n)}", "fields": self._fields(cols), "rows": []})
        elif text.startswith("ALTER TABLE"):
            full = self._name(text)
            cols = text[text.index("(") + 1:text.rindex(")")]
            self.t[full]["fields"].extend(self._fields(cols))
        elif text.lstrip().startswith("MERGE INTO"):
            assert self._name(text) in self.t
        else:
            raise AssertionError(f"unexpected statement: {text[:60]}")

    def table(self, full):
        from types import SimpleNamespace as NS
        return NS(schema=NS(fields=self.t[full]["fields"]))

    def createDataFrame(self, rows, schema):
        spark = self
        fields = self._fields(schema)

        class _W:
            def __init__(self, frame):
                self.frame = frame

            def insertInto(self, full, overwrite=False):
                assert overwrite and full in spark.t
                live = [f.name for f in spark.t[full]["fields"]]
                assert self.frame.selected == live
                source = [f.name for f in fields]
                spark.t[full]["rows"] = [tuple(dict(zip(source, row))[name] for name in live) for row in rows]

            def __getattr__(self, attr):                  # saveAsTable / mode(...) would replace the table
                raise AssertionError(f"write.{attr} would replace the table")

        class _DF:
            schema = NS(fields=fields)

            def __init__(self):
                self.selected = None
                self.write = _W(self)

            def select(self, *cols):
                self.selected = list(cols)
                return self
        return _DF()


class _IdNotFound(Exception):
    error_code = "TABLE_DOES_NOT_EXIST"


def _id_workspace(spark):
    from types import SimpleNamespace as NS

    def get(full):
        parts = full.split(".")
        key = f"`{parts[0]}`.`{parts[1]}`.{parts[2]}"
        if key not in spark.t:
            raise _IdNotFound(full)
        return NS(table_id=spark.t[key]["id"])

    return NS(tables=NS(get=get))
