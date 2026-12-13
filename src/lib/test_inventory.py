"""Configuration inventory (src/lib/inventory.py, notebook 22_inventory, the runner's account inventory).

Neutral INFO rows in the existing categories; records with scope, object, API / key, explicit and effective value,
inheritance and collection state; no personal data; account items only from the shell with an account login (never a
service principal) and through GET requests only. Run through: python3 src/lib/test_checks.py (no Databricks needed).
"""
import ast
import json
import os
import re
import sys
from types import SimpleNamespace as NS

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import inventory as I  # noqa: E402
import runner as R  # noqa: E402
from test_runner import make, raises  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
CAT = yaml.safe_load(open(os.path.join(REPO, "expectations", "controls.yml")))


class HTTP(Exception):
    def __init__(self, status, msg=""):
        super().__init__(msg or f"HTTP {status}")
        self.response = NS(status_code=status)


# ---------------------------------------------------------------------------------------------- catalogue
def test_inv_catalogue_entries_are_neutral_info_rows_in_existing_categories():
    inv = {k: v for k, v in CAT.items() if v.get("kind") == "inventory"}
    assert sorted(inv) == sorted(I.INVENTORY_CHECKS) and len(inv) == 25
    assert sorted(k for k, v in inv.items() if v.get("account")) == sorted(I.ACCOUNT_CHECKS)
    existing = {k[0] for k, v in CAT.items() if v.get("kind") != "inventory"}
    for tid, meta in inv.items():
        assert tid[0] in existing                                   # no new category
        assert meta["title"].endswith(" (inventory)") and meta["personas"] == ["admin"]
        assert not meta.get("expected")                             # no expected value, so never PASS / FAIL
        # numbered after every non-inventory ID of the same category
        same = [int(re.match(r"[A-Z]-(\d+)", k).group(1)) for k, v in CAT.items()
                if k[0] == tid[0] and v.get("kind") != "inventory"]
        assert int(tid[2:]) > max(same), tid
    own = json.dumps(inv) + open(os.path.join(REPO, "src", "lib", "inventory.py")).read() + \
        open(os.path.join(REPO, "src", "notebooks", "22_inventory.py")).read()
    for bad in ("genie-only", "genie only", "customer guide"):
        assert bad not in own.lower(), bad
    assert '"expected"' not in json.dumps(inv)
    rows = [r for r in __import__("checks").catalogue_rows(CAT) if r[0] in inv]
    assert all(r[4] == "" and r[5] == "audit,demo" for r in rows)      # expected '' -> INFO; both run modes


def test_inv_recorder_writes_info_for_an_inventory_check():
    import checks
    rec = object.__new__(checks.Recorder)
    rec.persona, rec.cat, rec.rows, rec.run_id, rec.job_run_id = "admin", CAT, [], "s1", ""
    rec.verdict("P-09", "anything")
    assert rec.rows[0]["status"] == "INFO" and rec.rows[0]["expected"] == ""


# ---------------------------------------------------------------------------------------------- records
def test_inv_setting_values_explicit_effective_inheritance():
    assert I.setting_values({"name": "k", "boolean_val": {"value": True}, "effective_boolean_val": {"value": True}}) \
        == (True, True, "set_here")
    assert I.setting_values({"name": "k", "effective_boolean_val": {"value": False}}) == (None, False, "default")
    assert I.setting_values({"name": "k"}) == (None, None, None)                    # unknown stays null
    assert I.setting_values({"string_val": {"value": "x"}, "effective_string_val": {"value": "y"}}) == ("x", "y",
                                                                                                         "set_here")


def test_inv_record_rejects_unknown_state_and_keeps_none_as_null():
    r = I.record("workspace", "setting", key="k")
    assert r["explicit_value"] is None and r["effective_value"] is None and r["collection_state"] == "observed"
    assert I.record("workspace", "setting", effective=False)["effective_value"] == "false"
    raises(lambda: I.record("workspace", "setting", state="guess"), ValueError)
    assert set(I.STATES) == {"observed", "empty", "partial", "denied", "not_exposed", "not_collected", "not_tested"}


def test_inv_error_states():
    assert I.error_state(HTTP(403)) == "denied"
    assert I.error_state(Exception("User does not have permission to read")) == "denied"
    assert I.error_state(HTTP(404)) == "not_exposed"
    assert I.error_state(Exception("No API found for 'GET /x'")) == "not_exposed"
    assert I.error_state(Exception("Setting x does not have external rest wrapper defined")) == "not_exposed"
    assert I.error_state(Exception("timeout")) == "not_collected"


def test_inv_principals_never_carry_personal_data():
    assert I.principal_ref("someone@example.org") == {"type": "user"}
    sp = "-".join(("a" * 8, "0" * 4, "4000", "8000", "0" * 11 + "1"))          # an application ID's shape
    assert I.principal_ref(sp) == {"type": "service_principal", "name": sp}
    assert I.principal_ref("account users") == {"type": "group", "name": "account users"}
    acl = {"access_control_list": [{"user_name": "someone@example.org", "display_name": "Some One",
                                    "all_permissions": [{"permission_level": "CAN_MANAGE", "inherited": False}]},
                                   {"group_name": "users", "all_permissions": [{"permission_level": "CAN_RUN",
                                                                               "inherited": True}]}]}
    s = I.acl_summary(acl)
    assert s == [{"type": "user", "level": "CAN_MANAGE", "inherited": False},
                 {"type": "group", "name": "users", "level": "CAN_RUN", "inherited": True}]
    assert "someone" not in json.dumps(s) and "Some One" not in json.dumps(s)
    g = I.grants_summary([{"principal": "account users", "privileges": [
        {"privilege": "EXECUTE", "inherited_from_type": "SCHEMA", "inherited_from_name": "system.ai"}]},
        {"principal": "someone@example.org", "privileges": ["SELECT"]}])
    assert g == [{"type": "group", "name": "account users", "privilege": "EXECUTE", "inherited_from": "SCHEMA:system.ai"},
                 {"type": "user", "privilege": "SELECT", "inherited_from": None}]


def test_inv_redirect_hosts_are_classes_never_host_names():
    assert I.host_class("http://localhost:8020/callback?id=123") == "loopback"
    assert I.host_class("http://127.0.0.1:33418") == "loopback"
    assert I.host_class("https://janeroe.example.org/oauth/abc123?state=x") == "other"
    assert I.host_class("https://dbc-x." + "cloud." + "databricks.com/login") == "databricks"
    assert I.host_class("https://x.databricksapps.com/cb") == "databricks"
    assert I.host_class("https://databricks.com.evil.example/cb") == "other"
    assert I.host_class("cursor://auth/callback") == "custom_scheme"
    assert I.host_class("not a url") == "invalid"


def test_inv_oauth_integration_record():
    custom = {"integration_id": "i-1", "client_id": "c-1", "name": "My MCP bridge", "confidential": False,
              "redirect_urls": ["http://localhost:8020/cb?x=secret-id", "https://bridge.example.org/cb/abc"],
              "scopes": ["all-apis", "offline_access"], "user_authorized_scopes": ["sql"], "created_by": 4242,
              "create_time": "2026-01-01T00:00:00Z", "token_access_policy": {
                  "access_token_ttl_in_minutes": 60, "refresh_token_ttl_in_minutes": 10080,
                  "enable_single_use_refresh_tokens": False}}
    r = I.integration_record(custom, False, True)
    a = json.loads(r["attributes"])
    assert r["object_id"] == "i-1" and r["key"] == I.name_hash("My MCP bridge") and r["scope"] == "account"
    assert "bridge" not in json.dumps(r).lower()
    assert a["kind"] == "custom" and a["all_apis"] is True and a["confidential"] is False
    assert a["redirect_host_classes"] == ["loopback", "other"] and "redirect_hosts" not in a
    assert a["ai_or_mcp_hints"] == ["mcp"] and a["created"] == "2026-01-01T00:00:00Z" and "creator_type" not in a
    assert a["access_token_ttl_min"] == 60 and a["refresh_token_ttl_min"] == 10080
    assert a["ai_assistant_integration"] is None and a["ai_assistant_setting"] is None
    dumped = json.dumps(r)
    assert "secret-id" not in dumped and "/cb" not in dumped and "4242" not in dumped   # no URLs, no creator ID
    pub = I.integration_record({"app_id": "p-1", "integration_id": "p-1", "name": "Claude Code", "created_by": 0,
                                "token_access_policy": {}}, True, False)
    pa = json.loads(pub["attributes"])
    assert pa["kind"] == "published" and pa["ai_assistant_integration"] == "claude code" and pub["key"] == "Claude Code"
    assert pa["ai_assistant_setting"] is False and pa["ai_or_mcp_hints"] == ["claude"]
    assert pa["scopes"] is None and pa["all_apis"] is None                              # unknown stays null
    assert set(I.AI_ASSISTANT_APPS) == {"claude", "claude code", "chatgpt", "codex", "cursor"}
    assert set(I.AI_HINTS) == {"claude", "cursor", "chatgpt", "openai", "codex", "copilot", "mcp", "gemini",
                               "windsurf"}


def test_inv_endpoint_types():
    assert I.endpoint_type({"config": {"served_entities": [{"external_model": {"name": "x"}}]}}) == "external_model"
    assert I.endpoint_type({"config": {"served_entities": [{"min_provisioned_throughput": 0}]}}) == \
        "provisioned_throughput"
    assert I.endpoint_type({"task": "agent/v1/responses", "config": {"served_entities": [{}]}}) == "agent"
    assert I.endpoint_type({"name": "databricks-x", "config": {}}) == "foundation_model"
    assert I.endpoint_type({"config": {"served_entities": [{"entity_name": "m"}]}}) == "custom_model"
    assert I.endpoint_type({}) == "other"


def test_inv_system_table_states():
    assert I.system_table_state(HTTP(403), None, None)[0] == "denied"
    assert I.system_table_state(HTTP(404), None, None) == ("not_exposed", {"metadata": "not visible",
                                                                            "query": "not tested"})
    assert I.system_table_state(None, HTTP(403), None) == ("denied", {"metadata": "visible", "query": "denied"})
    assert I.system_table_state(None, None, [])[0] == "empty"
    assert I.system_table_state(None, None, [{"x": 1}])[0] == "observed"


def test_inv_summary_and_detail_rows_capped_with_truncated_flag():
    recs = [I.record("workspace", "setting", key=f"k{i}") for i in range(5)] + \
        [I.record("workspace", "setting", key="d", state="denied")]
    text, ev = I.summary("P-09", recs, cap=4, headline="h", collected_by="notebook")
    assert {k: ev[k] for k in ("collection_state", "records", "states", "truncated", "detail_rows", "cap")} == \
        {"collection_state": "partial", "records": 6, "states": {"observed": 5, "denied": 1}, "truncated": True,
         "detail_rows": 4, "cap": 4}
    assert "observed 5, denied 1" in text and "capped at 4" in text and I.DETAIL_TABLE in text
    rows = I.detail_rows("s1", "P-09", recs, "notebook", cap=4)
    assert len(rows) == 4 and [r["seq"] for r in rows] == [0, 1, 2, 3]
    assert list(rows[0]) == I.DETAIL_COLS
    assert [c.split()[0] for c in I.DETAIL_TABLE_COLS.split(", ")] == I.DETAIL_COLS
    assert I.DETAIL_CAP == 2000


def test_inv_network_budget_and_workspace_helpers():
    pol = {"egress": {"network_access": {"restriction_mode": "RESTRICTED_ACCESS",
                                         "policy_enforcement": {"enforcement_mode": "DRY_RUN"},
                                         "allowed_internet_destinations": [{"destination": "pypi.org"}]}},
           "ingress_dry_run": {"public_access": {"restriction_mode": "FULL_ACCESS"}}}
    m = I.network_modes(pol)
    assert m["egress_restriction"] == "RESTRICTED_ACCESS" and m["egress_enforcement"] == "DRY_RUN"
    assert m["egress_internet_destinations"] == 1 and m["ingress"] is None
    assert m["ingress_dry_run"] == {"public_access": "FULL_ACCESS"}
    assert I.budget_targets({"filter": {"workspace_id": {"operator": "IN", "values": [11, 42]}}}, "42")
    assert not I.budget_targets({"filter": {"tags": []}}, "42")
    assert I.workspace_match({"deployment_name": "dbc-abc"}, "https://dbc-abc.cloud.example.org") is None
    assert "another deployment" in I.workspace_match({"deployment_name": "other"}, "https://dbc-abc.example.org")
    assert "no workspace" in I.workspace_match(None, "https://dbc-abc.example.org")


def test_inv_account_profile_must_be_a_persons_account_login():
    ok = NS(host="https://accounts.example.org", account_id="a-1", auth_type="databricks-cli",
            client_secret=None)
    assert I.account_profile_problem(ok) is None
    assert "service principal" in I.account_profile_problem(NS(**{**vars(ok), "auth_type": "oauth-m2m"}))
    assert "service principal" in I.account_profile_problem(NS(**{**vars(ok), "client_secret": "s"}))
    assert "account_id" in I.account_profile_problem(NS(**{**vars(ok), "account_id": None}))
    assert "account console" in I.account_profile_problem(NS(**{**vars(ok), "host": "https://dbc-x.example.org"}))


def test_inv_find_keys():
    got = I.find_keys({"config": {"agent_mode": "ENABLED", "tools": [{"mode": "Jane's tool"}], "x": {"mode_on": True}}},
                      re.compile("mode", re.I))
    assert got == {"config.agent_mode": "ENABLED", "config.tools[0].mode": I.name_hash("Jane's tool"),
                   "config.x.mode_on": True}                         # enums and booleans kept, free text hashed


# ---------------------------------------------------------------------------------------------- read-only
def test_inv_collectors_are_read_only():
    """inventory.py makes no modifying call: its REST access is the GET-only ReadOnly class, its SQL only SELECT."""
    src = open(os.path.join(REPO, "src", "lib", "inventory.py")).read()
    tree = ast.parse(src)
    ro = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "ReadOnly")
    assert sorted(f.name for f in ro.body if isinstance(f, ast.FunctionDef)) == ["__init__", "get", "pages"]
    assert '"GET"' in src and not re.search(r'"(POST|PUT|PATCH|DELETE)"', src)
    assert ".do(" in src and src.count(".do(") == 1                                   # only inside ReadOnly.get
    for m in re.finditer(r'self\.sql\(\s*(f?)"([^"]*)', src):
        assert m.group(2).lstrip().upper().startswith("SELECT"), m.group(2)
    writes = {"create", "update", "delete", "set", "put", "patch", "trash", "drop", "insert", "set_permissions",
              "update_permissions", "start", "stop"}
    calls = [n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    assert not [c for c in calls if c in writes or c.startswith(("create_", "update_", "delete_", "set_"))]


class FakeApi:
    """api_client fake that answers GETs from a {path prefix: response} map and records every call."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def do(self, method, path, query=None, body=None, **kw):
        self.calls.append((method, path))
        for prefix, v in sorted(self.routes.items(), key=lambda kv: -len(kv[0])):
            if path.startswith(prefix):
                if isinstance(v, Exception):
                    raise v
                return v(path, query) if callable(v) else v
        raise HTTP(404, f"no route {path}")


def _setting(v):
    return NS(as_dict=lambda: {"boolean_val": {"value": v}, "effective_boolean_val": {"value": v}})


def _account(routes):
    api = FakeApi(routes)
    meta = [{"name": "ai_assistant_oauth_apps", "display_name": "AI assistants"},
            {"name": "account_device_code_authorization"}, {"name": "unity_aigw_budget"}]
    a = NS(config=NS(account_id="acc-1", host="https://accounts.example.org", auth_type="databricks-cli",
                     client_secret=None), api_client=api,
           settings_v2=NS(list_account_settings_metadata=lambda: [NS(as_dict=lambda m=m: m) for m in meta],
                          get_public_account_setting=lambda n: _setting(n != "account_device_code_authorization")))
    return a, api


ACC_ROUTES = {
    "/api/2.0/accounts/acc-1/oauth2/published-app-integrations": {"apps": [
        {"app_id": "p1", "integration_id": "p1", "name": "ChatGPT", "created_by": 0, "token_access_policy": {}}]},
    "/api/2.0/accounts/acc-1/oauth2/custom-app-integrations": {"apps": [
        {"integration_id": "c1", "name": "team tool", "created_by": 7, "confidential": True, "scopes": ["sql"],
         "redirect_urls": ["https://tool.example.org/cb"], "token_access_policy": {}}]},
    "/api/2.0/accounts/acc-1/ip-access-lists": {"ip_access_lists": [
        {"label": "office", "list_type": "ALLOW", "enabled": True, "address_count": 3}]},
    "/api/2.0/accounts/acc-1/workspaces/42/network": {"network_policy_id": "np-1", "workspace_id": 42},
    "/api/2.0/accounts/acc-1/workspaces/42": {"deployment_name": "x", "aws_region": "ap-southeast-1"},
    "/api/2.0/accounts/acc-1/network-policies/np-1": {"network_policy_id": "np-1", "egress": {"network_access": {
        "restriction_mode": "FULL_ACCESS"}}},
    "/api/2.0/accounts/acc-1/network-policies": {"items": [
        {"network_policy_id": "np-1"}, {"network_policy_id": "account-policy",
                                        "ingress_dry_run": {"public_access": {"restriction_mode": "FULL_ACCESS"}}}]},
    "/api/2.1/accounts/acc-1/budgets": {"budgets": [
        {"budget_configuration_id": "b1", "display_name": "ws budget", "filter": {"workspace_id": {"values": [42]}},
         "alert_configurations": [{"time_period": "MONTH", "quantity_threshold": "100", "action_configurations": [
             {"action_type": "EMAIL_NOTIFICATION", "target": "someone@example.org"}]}]},
        {"budget_configuration_id": "b2", "display_name": "other", "filter": {"workspace_id": {"values": [9]}}}]},
    "/api/2.0/accounts/acc-1/budget-policies": {"policies": [{"policy_id": "bp1", "policy_name": "p",
                                                              "binding_workspace_ids": [42]}]},
}


def test_inv_account_collectors_use_only_get_and_record_no_personal_data():
    a, api = _account(dict(ACC_ROUTES))
    res = I.AccountInventory(a, "42", "https://x.example.org").collect()
    assert list(res) == list(I.ACCOUNT_CHECKS)
    assert api.calls and all(m == "GET" for m, _ in api.calls)
    dumped = json.dumps(res)
    assert "someone@example.org" not in dumped and "/cb" not in dumped
    p10 = {r["key"]: r for r in res["P-10"][0]}
    assert p10["account_device_code_authorization"]["effective_value"] == "false"
    p11 = res["P-11"][0]
    ints = {r["key"]: json.loads(r["attributes"]) for r in p11 if r["object_type"] == "oauth_integration"}
    assert ints["ChatGPT"]["ai_assistant_integration"] == "chatgpt" and ints["ChatGPT"]["ai_assistant_setting"] is True
    custom = ints[I.name_hash("team tool")]
    assert custom["redirect_host_classes"] == ["other"] and "team tool" not in dumped and "tool.example" not in dumped
    assert json.loads(res["P-14"][0][0]["effective_value"]) == {"lists": 1, "enabled": 1, "allow": 1, "block": 0,
                                                                "addresses": 3}
    att = next(r for r in res["P-15"][0] if r["object_type"] == "network_attachment")
    assert att["effective_value"] == '"np-1"'
    acct = next(r for r in res["P-15"][0] if r["object_id"] == "account-policy")
    assert json.loads(acct["attributes"])["ingress_dry_run"] is True
    c04 = res["C-04"][0]
    assert json.loads(next(r for r in c04 if r["object_type"] == "budget" and r["key"] == "count")
                      ["effective_value"]) == {"all": 2, "this_workspace": 1}
    assert [r["object_id"] for r in c04 if r["object_type"] == "budget" and r["object_id"]] == ["b1"]
    b1 = json.loads(next(r for r in c04 if r["object_id"] == "b1")["attributes"])
    assert b1 == {"targets_this_workspace": True, "alerts_configured": True, "blocking_actions_configured": False,
                  "threshold_count": 1}                                    # no amounts, no targets of alerts
    assert "100" not in json.dumps(c04)
    assert [r["object_id"] for r in c04 if r["object_type"] == "budget_policy" and r["object_id"]] == ["bp1"]


def test_inv_account_read_errors_become_collection_states():
    routes = dict(ACC_ROUTES)
    routes["/api/2.0/accounts/acc-1/ip-access-lists"] = HTTP(403)
    routes["/api/2.1/accounts/acc-1/budgets"] = HTTP(404, "No API found")
    a, _ = _account(routes)
    res = I.AccountInventory(a, "42", "https://x").collect()
    assert res["P-14"][0][0]["collection_state"] == "denied"
    assert next(r for r in res["C-04"][0] if r["object_type"] == "budget")["collection_state"] == "not_exposed"


def test_inv_workspace_collect_survives_a_failing_collector():
    w = NS(api_client=FakeApi({}))
    inv = I.WorkspaceInventory(w, lambda s: [], "42")
    inv.p09 = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    res = inv.collect(only=["P-09", "O-04"])
    assert res["P-09"][0][0]["collection_state"] == "not_collected" and "boom" not in res["P-09"][0][0]["attributes"]
    assert json.loads(res["P-09"][0][0]["attributes"])["error"] == {"class": "RuntimeError", "code": None}
    # O-04 with tables.get missing on the fake: every table not_collected, never a crash
    assert len(res["O-04"][0]) == 3


def test_inv_workspace_settings_and_subsets():
    meta = [{"name": "enable_genie_web_search", "display_name": "Web search"}, {"name": "managed_mcp_servers"},
            {"name": "gmail_connector"}, {"name": "other"}]
    w = NS(api_client=FakeApi({}), workspace_settings_v2=NS(
        list_workspace_settings_metadata=lambda: [NS(as_dict=lambda m=m: m) for m in meta],
        get_public_workspace_setting=lambda n: NS(as_dict=lambda: {"effective_boolean_val": {"value": True}})
        if n != "other" else (_ for _ in ()).throw(HTTP(403))))
    inv = I.WorkspaceInventory(w, lambda s: [], "42")
    p09 = inv.p09()[0]
    assert [r["key"] for r in p09] == sorted(m["name"] for m in meta)
    assert {r["key"]: r["collection_state"] for r in p09}["other"] == "denied"
    assert [r["key"] for r in inv.a06()[0]] == ["enable_genie_web_search"]
    assert [r["key"] for r in inv.t03()[0]] == ["managed_mcp_servers"]
    assert inv.p09()[0][0]["inheritance"] == "default"


# ---------------------------------------------------------------------------------------------- runner / shell
def test_inv_runner_without_account_profile_marks_account_items_not_collected():
    r, *_ = make(action="run", mode="audit")
    st, item, detail = r.account_inventory_check()
    assert st == R.ST_MANUAL and "not_collected" in detail and "--account-profile" in detail


def test_inv_runner_refuses_a_service_principal_account_profile():
    r, *_ = make(action="run", mode="audit")
    r.account = NS(config=NS(host="https://accounts.example.org", account_id="acc-1", auth_type="oauth-m2m",
                             client_secret="s"), api_client=FakeApi({}))
    st, _, detail = r.account_inventory_check()
    assert st == R.ST_STOP and "service principal" in detail


def test_inv_runner_checks_the_workspace_is_in_the_account():
    api = {"/api/2.0/preview/scim/v2/Me": lambda p, q: {"X-Databricks-Org-Id": "42"}}

    def do(method, path, query=None, body=None, **kw):
        return api[path](path, query)
    r, w, *_ = make(action="run", mode="audit")
    w.api_client = NS(do=do)
    r.account, acc_api = _account({"/api/2.0/accounts/acc-1/workspaces/42": {"deployment_name": "x"}})
    r.host = "https://x.example.org"
    assert r.account_inventory_check()[0] == R.ST_RUN
    r.host = "https://y.example.org"
    st, _, detail = r.account_inventory_check()
    assert st == R.ST_STOP and "another deployment" in detail


def test_inv_runner_writes_summary_and_detail_rows_after_the_sealed_id_check():
    r, w, tables, *_ = make(action="run", mode="audit")
    r.generation(r._dep, create=True)
    r.record_results_absence(r._dep)
    sealed = json.loads(r.create_and_seal_results_tables(r._dep))
    assert I.DETAIL_TABLE in sealed
    many = []
    tables.insert_many = lambda full, cols, rows: many.append((full, cols, rows))
    checked = []
    orig = R.verify_sealed_table_id
    R.verify_sealed_table_id = lambda full, ids, ws=None: checked.append(full) or orig(full, ids, ws)
    try:
        results = {tid: (I.not_collected_records(tid), "h") for tid in I.ACCOUNT_CHECKS}
        r.write_inventory(r._dep, "s1", results, "shell")
    finally:
        R.verify_sealed_table_id = orig
    res = tables.t["cat.lab_s.test_results"]["rows"]
    assert sorted(x["test_id"] for x in res) == sorted(I.ACCOUNT_CHECKS)
    assert all(x["status"] == "INFO" and x["expected"] == "" for x in res)
    assert many and many[0][0] == f"cat.lab_s.{I.DETAIL_TABLE}" and len(many[0][2]) == len(I.ACCOUNT_CHECKS)
    assert all(x["collected_by"] == "shell" and x["collection_state"] == "not_collected" for x in many[0][2])
    assert checked.count(f"cat.lab_s.{I.DETAIL_TABLE}") == 1 and checked.count("cat.lab_s.test_results") == 5


def test_inv_detail_table_added_to_a_generation_sealed_before_it():
    """A generation sealed by the previous version (four tables) gets the detail table created and sealed on its next
    run, with the same absence proof; one that existed before is never adopted."""
    r, w, tables, *_ = make(action="run", mode="audit")
    r.generation(r._dep, create=True)
    old = tuple(t for t in R.AUDIT_RESULT_TABLES if t != I.DETAIL_TABLE)
    for t in old:
        tables.create(f"cat.lab_s.{t}", R.AUDIT_RESULT_COLUMNS[t], "c", {})
    r.update_generation(r._dep, lambda g: g.__setitem__("results_tables", {
        t: {"absent_before": True, "table_id": tables.t[f"cat.lab_s.{t}"]["id"]} for t in old}))
    r.record_results_absence(r._dep)                       # records the new table's absence once
    sealed = json.loads(r.create_and_seal_results_tables(r._dep, retry=True))
    assert set(sealed) == set(R.AUDIT_RESULT_TABLES)
    assert sealed[I.DETAIL_TABLE] == tables.t[f"cat.lab_s.{I.DETAIL_TABLE}"]["id"]
    # the same upgrade with a detail table that already existed: refused, nothing created
    r2, w2, t2, *_ = make(action="run", mode="audit")
    r2.generation(r2._dep, create=True)
    for t in old:
        t2.create(f"cat.lab_s.{t}", R.AUDIT_RESULT_COLUMNS[t], "c", {})
    t2.create(f"cat.lab_s.{I.DETAIL_TABLE}", I.DETAIL_TABLE_COLS, "c", {})
    r2.update_generation(r2._dep, lambda g: g.__setitem__("results_tables", {
        t: {"absent_before": True, "table_id": t2.t[f"cat.lab_s.{t}"]["id"]} for t in old}))
    r2.record_results_absence(r2._dep)
    assert "absence proof" in raises(lambda: r2.create_and_seal_results_tables(r2._dep, retry=True))


def test_inv_audit_step_passes_the_account_flag_and_collects_after_success():
    src = open(os.path.join(REPO, "src", "lib", "runner.py")).read()
    steps = src.split("    def _run_steps(self", 1)[1].split("\n    def ", 1)[0]
    assert 'params["account_inventory"] = "shell" if self.account is not None else ""' in steps
    assert steps.index('if r["state"] == "SUCCESS":') < steps.index("self.write_account_inventory(dep, suite)")
    job = yaml.safe_load(open(os.path.join(REPO, "resources", "lab_audit.job.yml")))["resources"]["jobs"]["lab_audit"]
    assert {"name": "account_inventory", "default": ""} in job["parameters"]
    task = next(t for t in job["tasks"] if t["task_key"] == "inventory")
    assert task["notebook_task"]["notebook_path"].endswith("22_inventory.py")
    assert task["depends_on"] == [{"task_key": "settings"}]
    nb = open(os.path.join(REPO, "src", "notebooks", "22_inventory.py")).read()
    assert nb.index("verify_sealed_table_id(DETAIL, SEALED, w)") < nb.index("inv.WorkspaceInventory(")
    assert nb.rindex("verify_sealed_table_id(DETAIL, SEALED, w)") < nb.index('saveAsTable(DETAIL)')
    assert "inv.not_collected_records(tid)" in nb and "if not ACCOUNT_BY_SHELL:" in nb


def test_inv_insert_many_is_one_typed_statement():
    stmts = []
    t = R.Tables(NS(run=lambda s, args=None, **k: stmts.append((s, args)) or [], exists=lambda f: True))
    import datetime as dt
    t.insert_many("cat.s.test_results_detail", I.DETAIL_TABLE_COLS,
                  [{**{c: None for c in I.DETAIL_COLS}, "run_id": "s1", "seq": 0,
                    "ts": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)}])
    (sql, args), = stmts
    assert sql.startswith("INSERT INTO `cat`.`s`.`test_results_detail` (`run_id`, `test_id`, `seq`")
    assert "inline(from_json(:rows, 'ARRAY<STRUCT<run_id: STRING" in sql and "to_timestamp(`ts`) AS `ts`" in sql
    assert json.loads(args["rows"])[0]["ts"].startswith("2026-01-01T00:00:00")
    t.insert_many("cat.s.x", I.DETAIL_TABLE_COLS, [])
    assert len(stmts) == 1                                           # nothing to insert: no statement


def test_inv_export_includes_detail_rows():
    rows = R.export_rows([{"test_id": "P-09", "status": "INFO"}], [{"test_id": "P-09", "key": "k", "seq": 0}])
    text = R.rows_csv(rows)
    head, a, b = text.strip().splitlines()
    assert head == "row_kind,test_id,status,key,seq"
    assert a == "result,P-09,INFO,," and b == "inventory_detail,P-09,,k,0"


def test_inv_cli_account_profile_option():
    import lab_cli
    a = lab_cli.parse_args(["run", "--audit", "--account-profile", "acct-prof"])
    assert a.account_profile == "acct-prof"
    assert lab_cli.parse_args(["run"]).account_profile is None
    for bad in (["results", "--account-profile", "p"], ["uninstall", "--account-profile", "p"],
                ["run", "--account-profile", "bad name"]):
        try:
            lab_cli.parse_args(bad)
        except SystemExit:
            continue
        raise AssertionError(bad)
    assert lab_cli.account_client(None) is None


def test_inv_dashboard_page_uses_run_filters_and_detail_table():
    dash = json.load(open(os.path.join(REPO, "src", "dashboards", "results.lvdash.json")))
    ds = {d["name"]: "".join(d["queryLines"]) for d in dash["datasets"]}
    assert "FROM test_results_detail d JOIN sel s ON d.run_id = s.run_id" in ds["inventory_detail"]
    assert "(inventory)" in ds["inventory_summary"] and "JOIN sel s" in ds["inventory_summary"]
    page = next(p for p in dash["pages"] if p["name"] == "inventory")
    used = {q["query"]["datasetName"] for l in page["layout"] for q in l["widget"].get("queries", [])}
    assert {"inventory_summary", "inventory_detail", "selection"} <= used
    glob = next(p for p in dash["pages"] if p["name"] == "filters")
    bound = {q["query"]["datasetName"] for l in glob["layout"] for q in l["widget"]["queries"]
             if "parameters" in q["query"]}
    assert {"inventory_summary", "inventory_detail"} <= bound and len(glob["layout"]) == 2


def test_inv_teardown_lists_know_the_detail_table():
    import checks
    assert I.DETAIL_TABLE in checks.SEALED_TABLES and I.DETAIL_TABLE in R.AUDIT_RESULT_TABLES
    td = open(os.path.join(REPO, "src", "notebooks", "99_teardown.py")).read()
    assert f'"{I.DETAIL_TABLE}")' in td.split("RESULT_TABLES = ", 1)[1].split("\n", 1)[0]
    setup = open(os.path.join(REPO, "src", "notebooks", "00_setup_data.py")).read()
    assert f'"{I.DETAIL_TABLE}"' in setup


# ---------------------------------------------------------------------------------------------- review fixes
import checks as C  # noqa: E402


def test_inv_backstop_redacts_emails_paths_secrets_and_leaves_enums_alone():
    assert C.redact("ping jane.roe@example.org") == "ping <email>"
    assert C.redact("/Users/someone@example.org/x/nb") == "/Users/<user>/x/nb"
    assert C.redact("key dapi" + "0" * 32) == "key <redacted>"
    assert C.redact("password=hunter2 rest") == "password=<redacted> rest"
    assert C.redact({"client_secret": "s3", "level": "CAN_QUERY"}) == {"client_secret": "<redacted>", "level": "CAN_QUERY"}
    assert not hasattr(C, "load_person_names") and not hasattr(C, "name_tokens")     # no user-name list any more


def test_inv_enum_and_key_values_are_never_rewritten():
    """Reviewer reproduction: a user called 'Can Nguyen' turned CAN_QUERY into <name>_QUERY."""
    acl = {"access_control_list": [{"user_name": "can.nguyen@example.org", "display_name": "Can Nguyen",
                                    "all_permissions": [{"permission_level": "CAN_QUERY"}]}]}
    r = I.record("workspace", "serving_endpoint", "databricks-x", "serving-endpoints", "configuration",
                 attrs={"acl": I.acl_summary(acl)})
    assert json.loads(r["attributes"])["acl"] == [{"type": "user", "level": "CAN_QUERY", "inherited": None}]
    s = I.record("workspace", "setting", "", "workspace-settings-v2", "can_view_cluster_permission", effective=True)
    assert s["key"] == "can_view_cluster_permission"
    p = I.record("catalog", "privilege", "main", "information_schema.catalog_privileges", "USE_CATALOG")
    assert p["key"] == "USE_CATALOG" and "Nguyen" not in json.dumps([r, s, p])


def test_inv_custom_app_names_with_personal_names_are_never_stored():
    """Reviewer reproductions: short names (Li Wu) slipped past the name list; both names are now withheld."""
    for name in ("Li Wu personal app", "Jane Roe personal app"):
        it = {"integration_id": "c9", "name": name, "redirect_urls": ["https://liwu.example.org/cb",
                                                                     "http://localhost:9/cb"]}
        rec = I.integration_record(it, False, True)
        dumped = json.dumps(rec)
        assert name not in dumped and "Wu" not in dumped and "Roe" not in dumped and "liwu" not in dumped
        assert rec["key"] == I.name_hash(name) == I.name_hash(name)        # stable
        assert json.loads(rec["attributes"])["redirect_host_classes"] == ["loopback", "other"]
    hinted = I.integration_record({"integration_id": "c1", "name": "Li Wu claude mcp bridge"}, False, True)
    assert json.loads(hinted["attributes"])["ai_or_mcp_hints"] == ["claude", "mcp"]   # from the name, before hashing


def test_inv_names_users_choose_are_hashed_platform_names_kept():
    assert I.name_ref("system.ai.claude-x") == "system.ai.claude-x" and I.name_ref("databricks-gpt") == "databricks-gpt"
    assert I.name_ref("account users") == "account users" and I.name_ref("samples.bakehouse.t") == "samples.bakehouse.t"
    assert I.name_ref("jane_roe_catalog") == I.name_hash("jane_roe_catalog") and I.name_ref(None) is None
    assert I.principal_ref("jane-roe-team") == {"type": "group", "name": I.name_hash("jane-roe-team")}
    assert I.folder_class("/Users/someone@example.org/x") == "user" and I.folder_class("/Shared/a") == "shared"


def test_inv_email_recipient_setting_value_is_withheld():
    """Reviewer reproduction: a recipients setting held an e-mail address and was stored as is."""
    meta = [{"name": "operational_email_custom_recipient", "type": '{"string_val": {"value": ""}}'},
            {"name": "some_flag", "type": '{"boolean_val": {"value": true}}'}]
    vals = {"operational_email_custom_recipient": {"string_val": {"value": "ops@example.org"},
                                                    "effective_string_val": {"value": "ops@example.org"}},
            "some_flag": {"boolean_val": {"value": True}, "effective_boolean_val": {"value": True}}}
    recs = {r["key"]: r for r in I._settings_records("workspace", "workspace-settings-v2", meta, lambda n: vals[n])}
    rcp = recs["operational_email_custom_recipient"]
    assert "ops@" not in json.dumps(rcp) and "example.org" not in json.dumps(rcp)
    assert json.loads(rcp["effective_value"]) == {"set": True, "entries": 1, "value": "withheld"}
    assert recs["some_flag"]["effective_value"] == "true"                          # booleans are kept


def test_inv_genie_names_paths_and_error_messages_are_withheld():
    """Reviewer reproductions: Genie parent_path and raw error messages kept e-mail addresses; titles are free text."""
    err = HTTP(403, "User someone@example.org does not have permission to read /Users/someone@example.org/x")
    err.error_code = "PERMISSION_DENIED"
    api = FakeApi({"/api/2.0/genie/spaces/s1": {"space_id": "s1", "parent_path": "/Users/someone@example.org/genie"},
                   "/api/2.0/genie/spaces": {"spaces": [{"space_id": "s1", "title": "Jane Roe's sales",
                                                         "description": "for Li Wu"}]},
                   "/api/2.0/permissions/genie/s1": err})
    recs, _ = I.WorkspaceInventory(NS(api_client=api), lambda q: [], "42").a07()
    dumped = json.dumps(recs)
    assert "someone" not in dumped and "example.org" not in dumped and "Jane" not in dumped and "Wu" not in dumped
    a = json.loads(recs[0]["attributes"])
    assert a["parent_folder"] == "user" and "parent_path" not in a
    assert a["title_hash"] == I.name_hash("Jane Roe's sales") and a["description_hash"] == I.name_hash("for Li Wu")
    assert a["errors"] == [{"class": "HTTP", "code": "PERMISSION_DENIED"}]                    # no message text
    assert recs[0]["collection_state"] == "denied"


def test_inv_a_failed_read_is_never_empty():
    """Reviewer reproductions: a denied settings listing made A-06 / T-03 'empty'; T-06 dropped denied schemas."""
    w = NS(api_client=FakeApi({}), workspace_settings_v2=NS(
        list_workspace_settings_metadata=lambda: (_ for _ in ()).throw(HTTP(403))))
    inv = I.WorkspaceInventory(w, lambda q: [], "42")
    for tid in ("A-06", "T-03"):
        recs, _ = inv.collect(only=[tid])[tid]
        assert I.check_state(recs) == "denied", tid
        assert '"collection_state": "denied"' in json.dumps(I.summary(tid, recs)[1])
    schemas = [{"catalog_name": "c", "schema_name": s} for s in ("a", "b")]
    for routes, want in (({"/api/2.1/unity-catalog/skills": HTTP(403)}, "denied"),
                         ({"/api/2.1/unity-catalog/skills": lambda p, q: (_ for _ in ()).throw(HTTP(403))
                           if q["parent"].endswith(".a") else {"skills": []}}, "partial"),
                         ({"/api/2.1/unity-catalog/skills": {"skills": []}}, "empty")):
        recs, _ = I.WorkspaceInventory(NS(api_client=FakeApi(routes)), lambda q: schemas, "42").t06()
        assert I.check_state(recs) == want, (want, recs)
    assert I.check_state([I.record("w", "x", state="observed"), I.record("w", "x", state="empty")]) == "observed"
    assert I.check_state([I.record("w", "x", state="empty"), I.record("w", "x", state="not_exposed")]) == "partial"


def test_inv_inheritance_unknown_when_it_cant_be_queried():
    """Reviewer reproduction: without the inherited_from column every grant was labelled set_here."""
    def sql(q):
        if "inherited_from AS inherited_from" in q:
            raise Exception("[UNRESOLVED_COLUMN] inherited_from")
        return [{"level": "catalog", "object": "c", "grantee": "account users", "privilege_type": "USE_CATALOG",
                 "inherited_from": None}]
    recs, _ = I.WorkspaceInventory(NS(api_client=FakeApi({})), sql, "42")._privileges("TRUE", 10)
    assert recs and all(r["inheritance"] is None and json.loads(r["attributes"])["inherited_from"] is None
                        for r in recs)

    def sql2(q):
        return [{"object": "c.s", "grantee": "account users", "privilege_type": "USE_SCHEMA", "inherited_from": "CATALOG"},
                {"object": "c.t", "grantee": "account users", "privilege_type": "USE_SCHEMA", "inherited_from": "NONE"}]
    recs, _ = I.WorkspaceInventory(NS(api_client=FakeApi({})), sql2, "42")._privileges("TRUE", 10)
    assert [r["inheritance"] for r in recs[:2]] == ["inherited", "set_here"]


def test_inv_pagination_follows_tokens_then_stops_at_the_time_limit_as_partial():
    """Reviewer reproduction: pages() stopped silently after a page limit."""
    def page(p, q):
        n = int((q or {}).get("page_token") or 0)
        return {"items": [{"network_policy_id": f"np{n}"}], "next_page_token": str(n + 1) if n < 49 else None}
    r = I.ReadOnly(FakeApi({"/x": page}))
    assert len(r.pages("/x", "items")) == 50 and not r.incomplete                   # every page, no page limit
    ticks = iter(range(1000))
    r = I.ReadOnly(FakeApi({"/x": page}), seconds=3, clock=lambda: next(ticks))
    got = r.pages("/x", "items")
    assert len(got) < 50 and r.incomplete == [("/x", len(got))]
    a, _ = _account({"/api/2.0/accounts/acc-1/network-policies": page,
                     "/api/2.0/accounts/acc-1/workspaces/42": {"deployment_name": "x"}})
    acc = I.AccountInventory(a, "42", "https://x")
    ticks2 = iter(range(1000))
    acc.r = I.ReadOnly(a.api_client, seconds=3, clock=lambda: next(ticks2))
    recs, _ = I.run_check("P-15", acc.p15, acc.r, "account")
    count = next(r for r in recs if r["object_type"] == "network_policy" and r["key"] == "count")
    assert count["collection_state"] == "partial"
    listing = next(r for r in recs if r["object_type"] == "listing")
    assert listing["collection_state"] == "partial" and json.loads(listing["attributes"])["pages_read"] > 0
    text, ev = I.summary("P-15", recs)
    assert ev["truncated"] is True and ev["collection_state"] == "partial" and "lower bounds" in text


def test_inv_recorder_sanitizes_every_stored_string():
    rec = object.__new__(C.Recorder)
    rec.persona, rec.cat, rec.rows, rec.run_id, rec.job_run_id = "admin", CAT, [], "s1", ""
    rec.record("B-06", "FAIL", "grant to someone@example.org", {"grants": [{"grantee": "someone@example.org"}]})
    assert "someone" not in json.dumps(rec.rows, default=str)
