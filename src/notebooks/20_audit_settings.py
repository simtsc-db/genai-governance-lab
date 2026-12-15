# Databricks notebook source
# MAGIC %md
# MAGIC # 20 · Audit workspace settings (read-only; both targets)
# MAGIC Reads settings that the deck covers in Layers 1, 4 and 6 and records them in `test_results`.
# MAGIC It **changes nothing** outside the lab's results schema. Account-level settings (cross-Geo enforcement,
# MAGIC partner-powered AI enforcement, budgets, serverless egress) are read by `scripts/account_checks.py`
# MAGIC from your laptop with an account-admin profile, or checked by hand (docs/manual-steps.md).
# MAGIC
# MAGIC **Where it runs:** the first task (`settings`) of the `<prefix>_audit` job, on both targets, started by the
# MAGIC runner; 22_inventory and 25_platform_probe run after it. It runs as the job owner (the deploying user; the job
# MAGIC sets no `run_as`), so what it can read depends on that identity: a check whose API needs workspace admin and is
# MAGIC refused is recorded as MANUAL, never as FAIL.

# COMMAND ----------
# MAGIC %md Pinned dependencies (one place for every notebook: `src/constraints.txt`).
# MAGIC
# MAGIC **Bootstrap**, three cells: `%pip install` the pinned `databricks-sdk` and `pyyaml`; `restartPython()` so the
# MAGIC installed versions are the ones imported; then find `src/lib` (next to this notebook, in a Git folder or in the
# MAGIC bundle's deployed files), import the helpers and read the widgets.
# MAGIC
# MAGIC **Config cell:** widgets `catalog`, `schema`, `warehouse_id`, `expected_region`, `max_token_days` (job base
# MAGIC parameters) and `mode` (the job parameter: `audit`, or `lab`, which runs the full `demo` suite; on a lab install
# MAGIC an AUDIT run passes `audit`). It registers the suite run (`suite_runs`, `test_catalogue`) because this is the
# MAGIC audit job's first task, and opens a `Recorder` for persona `admin`: results are buffered and appended to
# MAGIC `test_results` at the end (`rec.flush()`), after a fresh sealed-ID check of that table. `safe()` turns any API
# MAGIC error into `{"error": ...}` so one unreadable setting doesn't stop the other checks.

# COMMAND ----------
# MAGIC %pip install -q -c ../constraints.txt databricks-sdk pyyaml

# COMMAND ----------
dbutils.library.restartPython()

# COMMAND ----------
import os, sys, json
def _lab_lib():  # src/lib next to this notebook, in a Git folder or in the bundle's deployed files
    here = [os.getcwd()]
    try:
        nb = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
        here.append(os.path.dirname(nb if nb.startswith("/Workspace") else "/Workspace" + nb))
    except Exception:
        pass
    for d in (os.path.normpath(os.path.join(h, "..", "lib")) for h in here):
        if os.path.isfile(os.path.join(d, "checks.py")):
            return d
    raise RuntimeError(f"src/lib/checks.py not found next to this notebook (looked in {here})")
sys.path.insert(0, _lab_lib())
from checks import Recorder, name, q, register_suite, suite_run_id, first_line, sealed_table_ids, ensure_table, \
    guarded_sql_write
from databricks.sdk import WorkspaceClient

for k, d in [("catalog", "main"), ("schema", "genie_governance_lab"), ("warehouse_id", ""),
             ("expected_region", "ap-southeast-1"), ("max_token_days", "90"), ("mode", "audit")]:
    dbutils.widgets.text(k, d)
C, S = name(dbutils.widgets.get("catalog")), name(dbutils.widgets.get("schema"))
WH, REGION = dbutils.widgets.get("warehouse_id"), dbutils.widgets.get("expected_region")
MAX_DAYS = int(dbutils.widgets.get("max_token_days") or 90)
# mode = the bundle target (audit | lab); the lab target runs the full ("demo") suite of expectations/controls.yml
MODE = {"audit": "audit", "lab": "demo", "demo": "demo"}.get(dbutils.widgets.get("mode"), "audit")
if WH:
    name(WH, "warehouse_id")
T = f"{q(C)}.{q(S)}"
RUN = suite_run_id(dbutils)
w = WorkspaceClient()
SEALED = sealed_table_ids(dbutils)
register_suite(spark, C, S, RUN, MODE, SEALED, w)
rec = Recorder(spark, C, S, persona="admin", run_id=RUN, ids=SEALED, workspace=w)

def safe(fn, default=None):
    try:
        return fn()
    except Exception as e:
        return {"error": first_line(e)} if default is None else default

def failed(v):
    return isinstance(v, dict) and "error" in v

# COMMAND ----------
# MAGIC %md
# MAGIC ## Workspace settings checks — P-01, P-02, P-03, P-04, P-05, P-06, P-08, C-01, C-02
# MAGIC **Purpose:** read the workspace-level settings behind Layers 1 and 6 and judge those that have a target value.
# MAGIC **Runs as:** the job owner; P-02, P-03 and the C-01 warehouse read usually need workspace admin.
# MAGIC
# MAGIC **Outcomes, as this cell records them** (expected values: `expectations/controls.yml`):
# MAGIC
# MAGIC | test | PASS | FAIL | other |
# MAGIC |---|---|---|---|
# MAGIC | P-01 region | metastore region = `expected_region` | a different region | INFO when `expected_region` is empty; MANUAL when the summary can't be read |
# MAGIC | P-02 IP access lists | enabled and at least one enabled ALLOW list | otherwise | MANUAL when the setting or the lists can't be read |
# MAGIC | P-03 tokens | PATs disabled, or a maximum lifetime of 1 … `max_token_days` days | PATs enabled with no maximum, or a longer one | MANUAL when unreadable |
# MAGIC | P-04 serverless egress | – | – | always MANUAL (account level: account console or `scripts/account_checks.py`) |
# MAGIC | P-05 partner-powered AI | – | – | INFO with the workspace value; MANUAL when unreadable |
# MAGIC | P-06 in-Geo enforcement | – | – | INFO with every workspace setting whose metadata mentions geo; MANUAL when there is none (account level) |
# MAGIC | P-08 Compliance Security Profile | – | – | always INFO (enabled true / false / None if unreadable) |
# MAGIC | C-01 warehouse statement timeout | `statement_timeout` > 0 on `warehouse_id` | the field is 0 or empty | MANUAL when the warehouse can't be read or the response has no `statement_timeout` field; SKIP without `warehouse_id` |
# MAGIC | C-02 budgets | – | – | always MANUAL (account level) |
# MAGIC
# MAGIC P-07 is not here: 25_platform_probe tests it.
# MAGIC
# MAGIC **Creates / changes:** only lab results: the rows above in `test_results`, and the key `csp_enabled` in
# MAGIC `lab_setup_status` (delete + insert, each after the sealed-ID check), which 25_platform_probe reads to decide
# MAGIC what D-07 expects. The C-01 `SET STATEMENT_TIMEOUT` statement runs on the warehouse only to show the effective
# MAGIC value in the evidence; it changes no setting.

# COMMAND ----------
# P-01 region
region = safe(lambda: w.metastores.summary().region)
if failed(region):
    rec.record("P-01", "MANUAL", "Couldn't read metastore summary", region)
elif REGION:
    rec.record("P-01", "PASS" if region == REGION else "FAIL", f"region={region}, expected {REGION}")
else:
    rec.record("P-01", "INFO", f"region={region}")

# P-02 IP access lists: unreadable -> MANUAL (not FAIL)
conf = safe(lambda: w.workspace_conf.get_status(keys="enableIpAccessLists,enableTokensConfig,maxTokenLifetimeDays"))
lists = safe(lambda: [l.as_dict() for l in w.ip_access_lists.list()])
if failed(conf) or failed(lists):
    rec.record("P-02", "MANUAL", "Couldn't read the IP access list settings (needs workspace admin); check Settings > Security",
               {"conf": conf if failed(conf) else "ok", "lists": lists if failed(lists) else "ok"})
else:
    allow = [l for l in lists if l.get("list_type") == "ALLOW" and l.get("enabled")]
    ip_on = str(conf.get("enableIpAccessLists", "")).lower() == "true"
    rec.record("P-02", "PASS" if ip_on and allow else "FAIL",
               f"enabled={ip_on}, enabled allow lists={len(allow)}", {"labels": [l.get("label") for l in lists]})

# P-03 tokens: check the actual maximum lifetime value
if failed(conf):
    rec.record("P-03", "MANUAL", "Couldn't read token settings (needs workspace admin)", conf)
else:
    tokens_on = str(conf.get("enableTokensConfig", "true")).lower() == "true"
    raw = conf.get("maxTokenLifetimeDays")
    try:
        days = int(str(raw)) if raw not in (None, "", "null") else None
    except ValueError:
        days = None
    if not tokens_on:
        rec.record("P-03", "PASS", "PATs disabled")
    elif days is None or days <= 0:
        rec.record("P-03", "FAIL", f"PATs enabled with no maximum lifetime (maxTokenLifetimeDays={raw!r})")
    else:
        rec.record("P-03", "PASS" if days <= MAX_DAYS else "FAIL",
                   f"PATs enabled, maximum lifetime {days} days (limit for this check: {MAX_DAYS})", {"max_token_days": days})

# P-04 serverless egress (account level)
rec.record("P-04", "MANUAL", "Account console > Security > Network policies; or scripts/account_checks.py")

# P-05 partner-powered AI (workspace value)
ppai = safe(lambda: w.settings.llm_proxy_partner_powered_workspace.get().as_dict())
rec.record("P-05", "INFO" if not failed(ppai) else "MANUAL",
           f"workspace value={ppai.get('boolean_val', {}).get('value') if not failed(ppai) else 'unreadable'}", ppai)

# P-06 cross-Geo enforcement: look for a geo-related workspace setting; account value via account_checks.py
meta = safe(lambda: [m.as_dict() for m in w.workspace_settings_v2.list_workspace_settings_metadata()], [])
geo = [m for m in meta if "geo" in json.dumps(m).lower()]
snapshot = {"readable_workspace_settings": [m.get("name") for m in meta]}
if geo:
    vals = {m.get("name"): safe(lambda n=m.get("name"): w.workspace_settings_v2.get_public_workspace_setting(n).as_dict()) for m in geo}
    rec.record("P-06", "INFO", f"geo-related settings: {list(vals)}", {**vals, **snapshot})
else:
    rec.record("P-06", "MANUAL", "Account-level setting. Run scripts/account_checks.py or check Account console > Settings", snapshot)

# P-08 Compliance Security Profile (INFO only: whether CSP fits patient data is a decision to document, not a value)
csp = safe(lambda: w.settings.compliance_security_profile.get().as_dict())
csp_on = bool(csp.get("compliance_security_profile_workspace", {}).get("is_enabled")) if not failed(csp) else None
rec.record("P-08", "INFO", f"CSP enabled={csp_on}", csp)
# Share the CSP state with the platform probe (it switches D-07's expectation).
# why a table and not a task value: the probe runs as its own task and reads every setup key from lab_setup_status
setup_status = f"{T}.lab_setup_status"
ensure_table(setup_status, SEALED, w)
guarded_sql_write(spark, setup_status, f"DELETE FROM {setup_status} WHERE key = 'csp_enabled'", SEALED, w)
guarded_sql_write(spark, setup_status, f"INSERT INTO {setup_status} VALUES ('csp_enabled', :v)",
                  SEALED, w, {"v": str(csp_on)})

# C-01 statement timeout on the Genie warehouse. Documented field: statement_timeout (seconds, 0-172800; 0 = none)
# on the warehouse (Create/Update warehouse API). Precedence: session > warehouse > workspace.
if WH:
    whd = safe(lambda: w.api_client.do("GET", f"/api/2.0/sql/warehouses/{WH}"))
    wcfg = safe(lambda: w.warehouses.get_workspace_warehouse_config().as_dict(), {})
    params = {p.get("key", ""): p.get("value") for p in (wcfg.get("sql_configuration_parameters", {}) or {}).get("configuration_pairs", [])}
    ws_default = params.get("STATEMENT_TIMEOUT")
    effective = safe(lambda: w.statement_execution.execute_statement(
        warehouse_id=WH, statement="SET STATEMENT_TIMEOUT", wait_timeout="30s").result.data_array)
    # why the field decides, not the SET result: the control is the warehouse's own setting; the session value can come
    # from the workspace default or the session (precedence above) and is evidence only
    if failed(whd):
        rec.record("C-01", "MANUAL", "Couldn't read the warehouse", whd)
    else:
        ev = {"warehouse": whd.get("name"), "statement_timeout_field": whd.get("statement_timeout", "absent"),
              "workspace_STATEMENT_TIMEOUT": ws_default, "SET STATEMENT_TIMEOUT (effective, informational)": effective}
        if "statement_timeout" not in whd:
            rec.record("C-01", "MANUAL", f"warehouse {whd.get('name')}: the API response has no statement_timeout field, so "
                       "the warehouse setting can't be verified; check it in the warehouse settings", ev)
        elif int(whd.get("statement_timeout") or 0) > 0:
            rec.record("C-01", "PASS", f"warehouse {whd.get('name')}: statement_timeout={whd['statement_timeout']} s", ev)
        else:
            rec.record("C-01", "FAIL", f"warehouse {whd.get('name')}: statement_timeout=0 (no warehouse-level timeout)", ev)
else:
    rec.record("C-01", "SKIP", "warehouse_id not given")
rec.record("C-02", "MANUAL", "Budgets are account-level: scripts/account_checks.py lists them (inventory only) or Account console > Usage > Budgets")
rec.flush()
