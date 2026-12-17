"""Tests for the simple install's SQL warehouse: no discovery, the deployed warehouse only, the warehouse SQL
backend, the ./lab warehouse picker and choice files, the bundle's own warehouse and its ACL.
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
from testsupport_fakes import ACCOUNT, NotFound, make, raises  # noqa: E402
from testsupport_install import (REPO, _exc, _needs_sdk, _preflight_runner, _sealed_copy, _warehouses, _wh, _yaml)  # noqa: E402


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


# ---------------------------------------------------------------------------------------------- review fixes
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


# ---------------------------------------------------------------------------------------------- redeploy resets
# A bundle redeploy rewrites the warehouse ACL from the bundle's own permissions (owner only) and drops the persona
# groups' CAN_USE entries the runner added with receipts. The next run restores them under those receipts.
def _redeploy_runner():
    _needs_sdk()
    r, w, tables, fs, _ = make(action="run")
    st = r.store(create_generation=True)
    st.open(create=True)
    owner = NS(user_name="owner", group_name=None, service_principal_name=None,
               all_permissions=[NS(permission_level=NS(value="IS_OWNER"), inherited=False)])
    acl = {"warehouses": [owner], "directories": []}
    updates = []

    def update(otype, oid, access_control_list=None):
        for req in access_control_list:
            updates.append((otype, req.group_name or req.service_principal_name))
            acl[otype].append(NS(group_name=req.group_name, user_name=None,
                                 service_principal_name=req.service_principal_name,
                                 all_permissions=[NS(permission_level=req.permission_level, inherited=False)]))

    def set_(otype, oid, access_control_list=None):
        acl[otype] = [NS(group_name=q_.group_name, user_name=q_.user_name,
                         service_principal_name=q_.service_principal_name,
                         all_permissions=[NS(permission_level=q_.permission_level, inherited=False)])
                      for q_ in access_control_list]
    w.permissions = NS(get=lambda otype, oid: NS(access_control_list=list(acl[otype])), update=update, set=set_)
    live = {"g1": "labtest_clinicians", "g2": "labtest_pii_readers", "g3": "labtest_outsiders"}

    def get_group(gid):
        if gid not in live:
            raise NotFound(f"group {gid}")
        return NS(id=gid, display_name=live[gid])
    w.groups = NS(list=lambda filter=None: [NS(id=i, display_name=n) for i, n in live.items()
                                            if f'"{n}"' in (filter or "")], get=get_group)
    logs = []
    r.log = lambda m, *a, **k: logs.append(str(m))
    groups = {"clinicians": "labtest_clinicians", "pii_readers": "labtest_pii_readers",
              "all_facilities": "labtest_all_facilities", "outsiders": "labtest_outsiders"}
    return r, w, st, acl, groups, logs, updates, owner


def _wh_groups(acl):
    return {a.group_name: sorted(_v(p.permission_level) for p in a.all_permissions)
            for a in acl["warehouses"] if a.group_name}


def _v(x):
    return getattr(x, "value", x)


def _acl_receipts(st):
    return sorted((x["role"], x["scim_id"], x["state"]) for x in st.receipts() if x["kind"] == "acl")


def test_si_redeploy_reset_restores_every_group_without_a_second_receipt():
    r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
    assert r.grant_warehouse_use(groups, st) == ["labtest_clinicians", "labtest_pii_readers", "labtest_outsiders"]
    first = _acl_receipts(st)
    assert len(first) == 3
    acl["warehouses"] = [owner]                                  # the redeploy: the bundle's permissions only
    updates.clear()
    assert r.grant_warehouse_use(groups, st) == []               # nothing NEW: no STOP, no add_receipt
    assert _acl_receipts(st) == first                            # the same three receipts, none added
    assert _wh_groups(acl) == {g: ["CAN_USE"] for g in ("labtest_clinicians", "labtest_pii_readers",
                                                         "labtest_outsiders")}
    assert len(updates) == 3
    assert sum("restored after redeploy" in m for m in logs) == 3
    assert r.grant_warehouse_use(groups, st) == [] and _acl_receipts(st) == first    # then idempotent
    # uninstall after the restore removes exactly the receipted entries, the owner stays
    for rec in [x for x in st.receipts() if x["kind"] == "acl"]:
        assert r._receipt_decision(rec)[0] == "remove"
        ok, why = r._remove_acl_entry(rec)
        assert ok, why
    assert _wh_groups(acl) == {} and acl["warehouses"] == [owner]


def test_si_partially_restored_state_restores_the_rest():
    r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
    r.grant_warehouse_use(groups, st)
    first = _acl_receipts(st)
    acl["warehouses"] = [a for a in acl["warehouses"] if a.group_name in (None, "labtest_clinicians")]
    updates.clear()
    assert r.grant_warehouse_use(groups, st) == []
    assert sorted(g for _, g in updates) == ["labtest_outsiders", "labtest_pii_readers"]   # clinicians untouched
    assert _acl_receipts(st) == first and len(_wh_groups(acl)) == 3


def test_si_receipted_entry_at_another_level_stops_and_is_not_changed():
    r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
    r.grant_warehouse_use(groups, st)
    for a in acl["warehouses"]:
        if a.group_name == "labtest_clinicians":
            a.all_permissions = [NS(permission_level=NS(value="CAN_MANAGE"), inherited=False)]
    before = _wh_groups(acl)
    updates.clear()
    msg = raises(lambda: r.grant_warehouse_use(groups, st))
    assert "not the lab's to change" in msg and "labtest_clinicians" in msg
    assert not updates and _wh_groups(acl) == before and len(_acl_receipts(st)) == 3


def test_si_no_receipt_absent_grants_with_receipt_and_unreceipted_entry_is_never_adopted():
    r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
    acl["warehouses"].append(NS(group_name="labtest_outsiders", user_name=None, service_principal_name=None,
                                all_permissions=[NS(permission_level=NS(value="CAN_MANAGE"), inherited=False)]))
    assert r.grant_warehouse_use(groups, st) == ["labtest_clinicians", "labtest_pii_readers"]
    assert {x[0] for x in _acl_receipts(st)} == {"warehouses|w1|clinicians", "warehouses|w1|pii_readers"}
    assert _wh_groups(acl)["labtest_outsiders"] == ["CAN_MANAGE"]                    # kept as it is, not recorded
    assert not any("restored" in m for m in logs)


def test_si_receipt_of_another_group_id_is_not_used_to_restore():
    r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
    r.grant_warehouse_use(groups, st)
    acl["warehouses"] = [owner]
    logs.clear()
    # the clinicians group was deleted and recreated under its name (new ID g7): the g1 receipt doesn't match it
    live_ids = {"g7": "labtest_clinicians", "g2": "labtest_pii_readers", "g3": "labtest_outsiders"}
    w.groups = NS(list=lambda filter=None: [NS(id=i, display_name=n) for i, n in live_ids.items()
                                            if f'"{n}"' in (filter or "")], get=lambda gid: NS(id=gid))
    assert r.grant_warehouse_use(groups, st) == ["labtest_clinicians"]             # a new grant, with its own receipt
    recs = _acl_receipts(st)
    assert ("warehouses|w1|clinicians", "g1", "active") in recs and ("warehouses|w1|clinicians", "g7", "active") in recs
    assert len(recs) == 4
    assert sum("restored after redeploy" in m for m in logs) == 2                    # pii_readers and outsiders only
    assert not any("restored" in m and "labtest_clinicians" in m for m in logs)


def test_si_grant_action_decisions():
    rec = {"kind": "acl", "state": "active", "role": "warehouses|w1|clinicians", "scim_id": "g1",
           "proof": json.dumps({"confirmed_absent_before": True, "before": [], "after": ["CAN_USE"], "level": "CAN_USE"})}
    assert R.receipted_acl([rec], "warehouses|w1|clinicians", "g1") is rec
    for state in ("deleted", "unresolved", "pending_account_admin"):        # any state: add_receipt's own key
        x = {**rec, "state": state}
        assert R.receipted_acl([x], "warehouses|w1|clinicians", "g1") is x
    for role, gid in (("warehouses|w2|clinicians", "g1"), ("warehouses|w1|clinicians", "g9")):
        assert R.receipted_acl([rec], role, gid) is None
    assert R.receipted_acl([{**rec, "kind": "group"}], rec["role"], "g1") is None
    assert R.acl_grant_action(None, [], "CAN_USE")[0] == "grant"
    assert R.acl_grant_action(None, ["CAN_MANAGE"], "CAN_USE")[0] == "keep"
    assert R.acl_grant_action(rec, [], "CAN_USE")[0] == "restore"
    assert R.acl_grant_action(rec, ["CAN_USE"], "CAN_USE")[0] == "present"
    assert R.acl_grant_action(rec, ["CAN_MANAGE"], "CAN_USE")[0] == "stop"
    assert R.acl_grant_action(rec, ["CAN_USE", "CAN_MANAGE"], "CAN_USE")[0] == "stop"
    for state in ("deleted", "unresolved", "pending_account_admin", ""):
        for live in ([], ["CAN_USE"], ["CAN_MANAGE"]):
            act, why = R.acl_grant_action({**rec, "state": state}, live, "CAN_USE")
            assert act == "stop" and "not active" in why, (state, live)
    assert R.acl_grant_action(rec, [], "CAN_READ")[0] == "stop"                     # another recorded level
    assert R.acl_grant_action({**rec, "proof": "{}"}, [], "CAN_USE")[0] == "stop"   # no valid proof


def test_si_non_active_receipt_stops_before_any_permission_is_written():
    """Review finding: a non-active receipt read as 'no receipt' chose 'grant', wrote CAN_USE, then add_receipt refused
    the second receipt: a granted entry whose receipt stays deleted, which uninstall skips."""
    for state in ("deleted", "unresolved", "pending_account_admin"):
        r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
        r.grant_warehouse_use(groups, st)
        rec = next(x for x in st.receipts() if x["role"] == "warehouses|w1|pii_readers")
        st.set_receipt_state(rec, state, "an earlier uninstall")
        acl["warehouses"] = [owner]                                  # the redeploy (or the uninstall) removed them
        updates.clear()
        msg = raises(lambda: r.grant_warehouse_use(groups, st))
        assert "labtest_pii_readers" in msg and f"receipt is {state}" in msg and "not active" in msg, msg
        assert "already exists" not in msg                           # stopped by the decision, not by add_receipt
        assert ("warehouses", "labtest_pii_readers") not in updates  # never written for the non-active receipt
        assert "labtest_pii_readers" not in _wh_groups(acl)
        assert updates == [("warehouses", "labtest_clinicians")]     # only the active one before it was restored
        assert len(_acl_receipts(st)) == 3 and ("warehouses|w1|pii_readers", "g2", state) in _acl_receipts(st)
        # the entry is present again (granted by hand) while the receipt is not active: still a stop, nothing written
        acl["warehouses"].append(NS(group_name="labtest_pii_readers", user_name=None, service_principal_name=None,
                                    all_permissions=[NS(permission_level=NS(value="CAN_USE"), inherited=False)]))
        updates.clear()
        assert "not active" in raises(lambda: r.grant_warehouse_use(groups, st)) and not updates
    # the notebook folder's CAN_READ: the same
    for state in ("deleted", "unresolved", "pending_account_admin"):
        r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
        r._source_object = lambda: ("/Workspace/lab/files", "directories", "d1")
        apps = {"clinician": "app-1", "outsider": "app-3"}
        r.grant_source_read(apps, st)
        st.set_receipt_state(next(x for x in st.receipts() if x["role"] == "directories|d1|clinician"), state, "x")
        acl["directories"] = []
        updates.clear()
        msg = raises(lambda: r.grant_source_read(apps, st))
        assert "clinician" in msg and "not active" in msg and not updates and acl["directories"] == []
        assert len(_acl_receipts(st)) == 2


def test_si_preflight_reports_a_non_active_receipt_as_stop():
    r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
    r._source_object = lambda: ("/Workspace/lab/files", "directories", "d1")
    r.grant_warehouse_use(groups, st)
    st.set_receipt_state(next(x for x in st.receipts() if x["role"] == "warehouses|w1|outsiders"), "deleted", "x")
    acl["warehouses"] = [owner]
    plan = r.receipted_acl_plan(r.deployment())
    assert sorted(s for s, _ in plan) == sorted([R.ST_RUN, R.ST_RUN, R.ST_STOP])
    stop = next(d for s, d in plan if s == R.ST_STOP)
    assert "labtest_outsiders" in stop and "receipt is deleted" in stop
    assert acl["warehouses"] == [owner]                                              # read only


def test_si_source_read_restored_after_redeploy_under_its_receipt():
    r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
    r._source_object = lambda: ("/Workspace/lab/files", "directories", "d1")
    apps = {"clinician": "app-1", "outsider": "app-3"}
    assert r.grant_source_read(apps, st) == ["clinician", "outsider"]
    first = _acl_receipts(st)
    acl["directories"] = []
    assert r.grant_source_read(apps, st) == []
    assert _acl_receipts(st) == first
    assert sorted(a.service_principal_name for a in acl["directories"]) == ["app-1", "app-3"]
    assert sum("restored after redeploy" in m for m in logs) == 2
    acl["directories"][0].all_permissions = [NS(permission_level=NS(value="CAN_MANAGE"), inherited=False)]
    assert "not the lab's to change" in raises(lambda: r.grant_source_read(apps, st))


def test_si_preflight_reports_the_restore_of_receipted_entries():
    r, w, st, acl, groups, logs, updates, owner = _redeploy_runner()
    r._source_object = lambda: ("/Workspace/lab/files", "directories", "d1")
    r.grant_warehouse_use(groups, st)
    assert r.receipted_acl_plan(r.deployment()) == []                               # nothing removed
    acl["warehouses"] = [a for a in acl["warehouses"] if a.group_name != "labtest_pii_readers"]
    for a in acl["warehouses"]:
        if a.group_name == "labtest_outsiders":
            a.all_permissions = [NS(permission_level=NS(value="CAN_MANAGE"), inherited=False)]
    before = _wh_groups(acl)
    plan = r.receipted_acl_plan(r.deployment())
    assert sorted(s for s, _ in plan) == sorted([R.ST_RUN, R.ST_STOP])
    run = next(d for s, d in plan if s == R.ST_RUN)
    assert "will restore CAN_USE removed by a redeploy" in run and "labtest_pii_readers" in run
    assert "not the lab's to change" in next(d for s, d in plan if s == R.ST_STOP)
    assert _wh_groups(acl) == before and len(_acl_receipts(st)) == 3                # read only
    # the preflight table carries the rows
    r2, w2, *_ = _preflight_runner("lab")
    w2.api_client = NS(do=lambda m, p, query=None, body=None: {"Resources": []})
    w2.permissions = NS(get=lambda otype, oid: NS(access_control_list=[]))
    r2.receipted_acl_plan = lambda dep: [(R.ST_RUN, "will restore CAN_USE removed by a redeploy on warehouse w9 "
                                                    "for labtest_clinicians (existing receipt kept)")]
    rows = [(s, i, d) for s, i, d in r2.preflight()["rows"] if i == "redeployed access"]
    assert rows and rows[0][0] == R.ST_RUN and "will restore CAN_USE removed by a redeploy" in rows[0][2]


def test_si_git_commit_of_a_git_folder_directory_and_a_repo():
    r, w, *_ = make(action="run")
    r.source_dir = "/Workspace/Users/someone/genai-governance-lab"
    seen = []
    status = {}

    def do(method, path, query=None, body=None):
        seen.append((method, path, query))
        return dict(status)
    w.api_client = NS(do=do)
    w.repos = NS(get=lambda rid: NS(head_commit_id=f"sha-{rid}"))
    status.update(object_type="DIRECTORY", object_id=42, is_git_folder=True)
    assert r.git_commit() == "sha-42"
    assert seen[-1] == ("GET", "/api/2.0/workspace/get-status", {"path": "/Users/someone/genai-governance-lab"})
    status.update(object_type="REPO", object_id=7, is_git_folder=None)
    assert r.git_commit() == "sha-7"
    status.clear(); status.update(object_type="DIRECTORY", object_id=9)               # a plain folder (bundle files)
    assert r.git_commit() is None
    status.update(is_git_folder=False)
    assert r.git_commit() is None
    assert all(m == "GET" for m, _, _ in seen)                                       # reads only
